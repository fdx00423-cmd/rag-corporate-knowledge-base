import hashlib
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pypdf import PdfReader

from pdf_ocr import MAX_PAGES, OCR_MARKER


UNVERIFIED = "找到相关资料，但无法核验回答中的引用，暂不能回答。"
UNAVAILABLE = "这条历史回答的原文已不可用，或当前账号无权访问。"
REFERENCE = re.compile(r"\[\d{1,8}\]")
BOUNDARY = re.compile(r"[。！？!?；;]+[”’」』）)]*|\.(?=\s|$)|\n+")
log = logging.getLogger(__name__)


class DocumentContentError(ValueError):
    """An uploaded file needs to be corrected before it can be indexed."""


@dataclass
class Section:
    locator: dict
    text: str
    cells: tuple = ()


def check_zip(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if sum(item.file_size for item in archive.infolist()) > 40 * 1024 * 1024:
            raise DocumentContentError("文件解压体积超过 40 MB")


def decode_text(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            raise DocumentContentError("文本编码无效，请将文件保存为 UTF-8 后重新上传") from None


def sections(filename, raw, *, legacy_text=False):
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted or len(reader.pages) > MAX_PAGES:
            raise DocumentContentError(f"PDF 已加密或超过 {MAX_PAGES} 页")
        for number, page in enumerate(reader.pages, 1):
            locator = {"kind": "page", "page_no": number}
            if page.get(OCR_MARKER):
                locator["ocr"] = True
            yield Section(locator, page.extract_text() or "")
    elif ext == ".docx":
        check_zip(raw)
        document = Document(io.BytesIO(raw))
        if document.tables:
            log.warning("DOCX 仅索引正文，已忽略 %s 个表格；请将表格转为 XLSX 后上传 (reason=docx_tables_skipped)",
                        len(document.tables))
        for number, paragraph in enumerate(document.paragraphs, 1):
            yield Section({"kind": "paragraph", "paragraph_no": number}, paragraph.text)
    elif ext == ".xlsx":
        yield from sheet_sections(raw)
    else:
        text = decode_text(raw)
        separator = r"\n[ \t]*\n+" if legacy_text else r"\r?\n[ \t]*(?:\r?\n)+|\r[ \t]*\r+"
        for number, paragraph in enumerate(re.split(separator, text), 1):
            yield Section({"kind": "paragraph", "paragraph_no": number}, paragraph)


def sheet_sections(raw):
    check_zip(raw)
    workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    try:
        if len(workbook.worksheets) > 20:
            raise DocumentContentError("XLSX 最多支持 20 张工作表")
        for sheet in workbook.worksheets:
            if sheet.sheet_state != "visible":
                continue
            if (sheet.max_row or 0) > 10000 or (sheet.max_column or 0) > 128:
                raise DocumentContentError("XLSX 单表最多支持 10000 行、128 列")
            sheet.reset_dimensions()
            for row_number, row in enumerate(sheet.iter_rows(), 1):
                if row_number > 10000 or len(row) > 128:
                    raise DocumentContentError("XLSX 单表最多支持 10000 行、128 列")
                for offset in range(0, len(row), 8):
                    group = []
                    for column, cell in enumerate(row[offset:offset + 8], offset + 1):
                        if cell.value is None or not str(cell.value).strip():
                            continue
                        coord = f"{get_column_letter(column)}{row_number}"
                        value = str(cell.value).strip()
                        if len(value) > 4000:
                            raise DocumentContentError("XLSX 单元格文本超过 4000 字符")
                        group.append((coord, value))
                    if not group:
                        continue
                    lines = []
                    cells = []
                    end = 0
                    for coord, value in group:
                        line = f"{coord}: {value}"
                        cells.append((coord, value, end, end + len(line)))
                        lines.append(line)
                        end += len(line) + 1
                    yield Section({
                        "kind": "cells", "sheet_name": sheet.title,
                        "cell_range": cell_range(cells),
                    }, "\n".join(lines), tuple(cells))
    finally:
        workbook.close()


def preview_text(filename, raw):
    ext = Path(filename).suffix.lower()
    if ext in {".md", ".markdown", ".txt"}:
        return decode_text(raw)
    if ext == ".docx":
        from docx.table import Table

        check_zip(raw)
        blocks = []
        for block in Document(io.BytesIO(raw)).iter_inner_content():
            if isinstance(block, Table):
                blocks.append("\n".join("\t".join(cell.text for cell in row.cells) for row in block.rows))
            else:
                blocks.append(block.text)
        return "\n\n".join(blocks)
    blocks = []
    for section in sections(filename, raw):
        if section.text.strip():
            prefix = "" if section.locator["kind"] == "paragraph" else label(section.locator) + "\n"
            blocks.append(prefix + section.text)
    return "\n\n".join(blocks)


def cell_range(cells):
    first, last = cells[0][0], cells[-1][0]
    return first if first == last else f"{first}:{last}"


def label(locator):
    if locator["kind"] == "page":
        return f'第 {locator["page_no"]} 页' + (' · OCR' if locator.get("ocr") else '')
    if locator["kind"] == "paragraph":
        return f'第 {locator["paragraph_no"]} 段'
    return f'{locator["sheet_name"]}!{locator["cell_range"]}'


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def matching_cells(section, start, end):
    return [cell for cell in section.cells if cell[2] < end and cell[3] > start]


def chunk_location(section, start, end):
    location = {**section.locator, "start": start, "end": end}
    if section.cells:
        location["section_range"] = section.locator["cell_range"]
        location["cell_range"] = cell_range(matching_cells(section, start, end))
    return location


def source_context(filename, raw, locator, expected):
    result = _section_context(sections(filename, raw), locator, expected)
    # Existing CRLF text may have been indexed as one large paragraph. Preserve
    # its exact stored offsets until the administrator rebuilds that document.
    # Both paths compare the actual bytes-decoded text, never guessed offsets.
    if (result is None and Path(filename).suffix.lower() in {".txt", ".md", ".markdown"}
            and b"\r" in raw):
        result = _section_context(sections(filename, raw, legacy_text=True), locator, expected)
    return result


def _section_context(entries, locator, expected):
    unit = {key: value for key, value in locator.items() if key not in {"start", "end", "section_range"}}
    if "section_range" in locator:
        unit["cell_range"] = locator["section_range"]
    previous = None
    for section in entries:
        if section.locator != unit:
            if section.text.strip():
                previous = {"location": label(section.locator), "text": section.text.strip()[-420:]}
            continue
        start, end = locator["start"], locator["end"]
        if not (0 <= start < end <= len(section.text)) or section.text[start:end] != expected:
            return None
        following = next((
            {"location": label(item.locator), "text": item.text.strip()[:420]}
            for item in entries if item.text.strip()
        ), None)
        return {
            "locator": locator, "before": section.text[max(0, start - 420):start],
            "match": section.text[start:end], "after": section.text[end:end + 420],
            "clipped_before": start > 420, "clipped_after": end + 420 < len(section.text),
            "previous": previous, "following": following,
            "cells": [
                {"address": coord, "text": text, "start": begin, "end": stop, "highlight": begin < end and stop > start}
                for coord, text, begin, stop in section.cells
            ],
        }
    return None


class Segment(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    span: int | None = Field(default=None, ge=1)
    text: str | None = Field(default=None, min_length=1, max_length=700)
    citations: list[int] = Field(min_length=1, max_length=5)

    @model_validator(mode="before")
    @classmethod
    def normalize_nested_citation(cls, value):
        citations = value.get("citations") if isinstance(value, dict) else None
        if isinstance(citations, list) and len(citations) == 1:
            citation = citations[0]
            if isinstance(citation, dict) and citation.keys() == {"number", "span"}:
                span = citation["span"]
                if "span" in value and (type(value["span"]) is not int or value["span"] != span):
                    raise ValueError("Conflicting source spans")
                return {**value, "citations": [citation["number"]], "span": span}
        return value

    @model_validator(mode="after")
    def require_source(self):
        if self.span is None and self.text is None:
            raise ValueError("A source span is required")
        return self


class GeneratedAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    segments: list[Segment] = Field(max_length=8)


def heading_only(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and all(re.match(r"^#{1,6}\s+\S", line) for line in lines)


def reference_only(text):
    return re.fullmatch(r"[^\n，,；;。]*?(?:参见|详见|见|参考)《[^》]+》[。.\s]*", text.strip()) is not None


def parse_answer(raw):
    raw = raw.strip()
    fenced = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", raw, re.DOTALL | re.IGNORECASE)
    try:
        return GeneratedAnswer.model_validate_json(fenced.group(1) if fenced else raw)
    except ValidationError as exc:
        missing = any(item["loc"][-1:] == ("citations",) and item["type"] in {"missing", "too_short"}
                      for item in exc.errors())
        raise ValueError("missing_citation" if missing else "invalid_format") from None


def quote_span(excerpt, quote):
    # The model can copy one or more whole sentences, or the complete indexed excerpt.
    if not quote or REFERENCE.search(quote):
        return None
    if quote == excerpt:
        return 0, len(excerpt)
    starts = {0}
    ends = {len(excerpt)}
    for boundary in BOUNDARY.finditer(excerpt):
        ends.add(boundary.start() if boundary.group().startswith("\n") else boundary.end())
        starts.add(boundary.end())
    matches = set()
    for start in starts:
        while start < len(excerpt) and excerpt[start].isspace():
            start += 1
        end = start + len(quote)
        if excerpt[start:end] == quote and (
            end in ends or any(excerpt[end:stop].isspace() for stop in ends if end < stop)
        ):
            matches.add((start, end))
    return matches.pop() if len(matches) == 1 else None


def quote_choices(excerpt, original):
    ranges = []
    if original["cells"]:
        offset = original["locator"]["start"]
        for cell in original["cells"]:
            start = cell["start"] + len(cell["address"]) + 2 - offset
            end = cell["end"] - offset
            if 0 <= start < end <= len(excerpt) and excerpt[start:end] == cell["text"]:
                ranges.append((start, end))
    else:
        start = 0
        for boundary in BOUNDARY.finditer(excerpt):
            end = boundary.start() if boundary.group().startswith("\\n") else boundary.end()
            ranges.append((start, end))
            start = boundary.end()
        ranges.append((start, len(excerpt)))

    ranges.append((0, len(excerpt)))
    choices = {}
    seen = set()
    for start, end in ranges:
        chunk = excerpt[start:end]
        start += len(chunk) - len(chunk.lstrip())
        end -= len(chunk) - len(chunk.rstrip())
        text = excerpt[start:end]
        if start < end and not REFERENCE.search(text) and (start, end) not in seen:
            seen.add((start, end))
            choices[len(choices) + 1] = {"text": text, "start": start, "end": end}
    return choices


def procedure_context(item, question):
    """Map an eligible selected clause to its exact, same-paragraph condition."""
    process = re.search(r'如何|怎么|怎样|流程|步骤|由谁申请', question)
    timing = re.search(r'什么时间|什么时候|何时|哪天|多久', question)
    choices = item["choices"]
    if (not (process or timing) or item.get("locator", {}).get("kind") == "cells"
            or item.get("_field_comparable") or item.get("_workflow")):
        return {}
    excerpt = item.get("excerpt", "")
    atoms = [(key, c) for key, c in choices.items()
             if "start" in c and "end" in c and c["text"] != excerpt]
    atoms.sort(key=lambda pair: pair[1]["start"])
    result = {}
    for (key, first), (next_key, second) in zip(atoms, atoms[1:]):
        gap = excerpt[first["end"]:second["start"]]
        if second["start"] < first["end"] or gap.strip(" \t") or reference_only(second["text"]):
            continue
        lead, tail = first["text"], second["text"]
        # Keep the actor and approval attached to the application they govern.
        approval = (process and re.search(r'(提交|发起|填写).*(申请|工单)', lead)
                    and (re.match(r'(直属|部门|业务|分管|项目)(负责人|主管).{0,8}(确认|同意|批准|审核|审批).{0,40}后(才|由|方可)', tail)
                         or ('账号' in lead and re.match(r'[^，。；]{1,10}开通账号后', tail))))
        if approval and any(topic not in lead for topic in re.findall(r'([\u4e00-\u9fff]{2})(?:申请|工单)', tail)):
            continue
        # A semicolon can split a schedule from an explicit exception to that schedule.
        change = re.match(r'(?:若遇|如遇|遇|若|如)([\u4e00-\u9fff]{2,12}?)(?:调整|顺延|变更|延期)', tail)
        exception = timing and lead.endswith(('；', ';')) and change and change[1][:2] in lead
        if not (approval or exception):
            continue
        bindings = item.get("_subject_bindings", {})
        if bindings:
            first_slots = {b["slot"] for b in bindings.get(key, []) if b["state"] != "unbound"}
            if not any(b["slot"] in first_slots and b["state"] != "unbound" for b in bindings.get(next_key, [])):
                continue
        start, end = first["start"], second["end"]
        text = excerpt[start:end]
        if quote_span(excerpt, text) != (start, end):
            continue
        if key not in result and next_key not in result:
            result[key] = next_key
            result[next_key] = key
    return result


def selected_spans(segments):
    return {(s.citations[0], s.span) for s in segments
            if len(s.citations) == 1 and s.span is not None and s.text is None}


def selected_choice(item, segment, selections):
    choices = item.get("choices", {})
    first = choices.get(segment.span)
    # Legacy explicit quotations and multi-source selections keep their exact text.
    if first is None or segment.text is not None or len(segment.citations) != 1:
        return first
    pairs = item.get("_procedure_context", {})
    next_key = pairs.get(segment.span, pairs.get(str(segment.span)))
    second = choices.get(next_key)
    if second is None or (segment.citations[0], next_key) in selections:
        return first
    start, end = min(first["start"], second["start"]), max(first["end"], second["end"])
    return {"text": item["excerpt"][start:end], "start": start, "end": end}


def public_citation(row, number, excerpt=None, locator=None):
    locator = locator or json.loads(row["locator"])
    preview = (f'/api/kbs/{row["kb_id"]}/documents/{row["document_id"]}'
               f'/versions/{row["version"]}/chunks/{row["chunk_id"]}/source')
    return {
        "number": number, "document_id": row["document_id"], "chunk_id": row["chunk_id"],
        "filename": row["filename"], "location": label(locator), "locator": locator,
        "excerpt": row["excerpt"] if excerpt is None else excerpt,
        "source_url": row["source_url"] or preview, "preview_url": preview,
        "version": row["version"], "classification": row["classification"],
        "department": row["department"] if "department" in row.keys() else None,
    }
