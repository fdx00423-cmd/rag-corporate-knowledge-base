"""Append a reviewed answer in the target's native format and locate its evidence after reindexing."""
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path

from docx import Document
from lxml import etree
from openpyxl import load_workbook
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject

import rag
import sources
import freshness
import index_publish


def replace_xml(raw, name, xml):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(output, "w") as dest:
        if any(item.lower().startswith("_xmlsignatures/") for item in src.namelist()):
            raise sources.DocumentContentError("带数字签名的文档不能追加正文")
        for item in src.infolist():
            dest.writestr(item, xml if item.filename == name else src.read(item))
    return output.getvalue()


def append_text(filename, raw, heading, answer):
    original = sources.decode_text(raw)
    prefix = "\n\n" + heading + "\n\n"
    try:
        raw.decode("utf-8-sig")
        encoding = "utf-8"
    except UnicodeDecodeError:
        encoding = "gb18030"
    start = len(original + prefix)
    first = sum(1 for _ in sources.sections(filename, raw + (prefix + "x").encode(encoding)))
    last = first + sum(1 for _ in sources.sections("answer.txt", answer.encode())) - 1
    return raw + (prefix + answer).encode(encoding), dict(first=first, last=last, offset=start, length=len(answer))


def append_word(raw, heading, answer):
    sources.check_zip(raw)
    doc = Document(io.BytesIO(raw))
    if any(element.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}enforcement") in {"1", "true", "on"}
           for element in doc.settings.element.xpath("./w:documentProtection")):
        raise sources.DocumentContentError("目标 Word 文档受编辑保护，不能追加正文")
    doc.add_paragraph(heading)
    number = len(doc.paragraphs) + 1
    doc.add_paragraph(answer)
    return replace_xml(raw, str(doc.part.partname).lstrip("/"), doc.part.blob), dict(first=number, last=number)


def append_sheet(raw, heading, answer):
    sources.check_zip(raw)
    workbook = load_workbook(io.BytesIO(raw), read_only=True)
    try:
        sheet = next(s for s in reversed(workbook.worksheets) if s.sheet_state == "visible")
        name, path = sheet.title, sheet._worksheet_path.lstrip("/")
    finally:
        workbook.close()
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        root = etree.fromstring(package.read(path), parser=etree.XMLParser(resolve_entities=False))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    if root.find(ns + "sheetProtection") is not None:
        raise sources.DocumentContentError("目标工作表受保护，不能追加正文")
    data = root.find(ns + "sheetData")
    end = max((int(row.get("r")) for row in data.findall(ns + "row")), default=0)
    texts = [heading] + [answer[n:n+3500] for n in range(0, len(answer), 3500)]
    if end + len(texts) > 10000:
        raise sources.DocumentContentError("追加后工作表超过 10000 行")
    for row_no, text in enumerate(texts, end + 1):
        row = etree.SubElement(data, ns + "row", r=str(row_no))
        cell = etree.SubElement(row, ns + "c", r="A" + str(row_no), t="inlineStr")
        value = etree.SubElement(etree.SubElement(cell, ns + "is"), ns + "t")
        value.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        value.text = text
    dim = root.find(ns + "dimension")
    if dim is not None:
        from openpyxl.utils.cell import range_boundaries, get_column_letter
        _, top, right, bottom = range_boundaries(dim.get("ref"))
        dim.set("ref", f"A{min(top,end+1)}:{get_column_letter(right)}{max(bottom,end+len(texts))}")
    return replace_xml(raw, path, etree.tostring(root, encoding="UTF-8")), dict(sheet=name, first=end+2, last=end+len(texts))


def append_pdf(raw, heading, answer):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen.canvas import Canvas
    source = PdfReader(io.BytesIO(raw))
    if source.is_encrypted or any(field.get("/FT") == "/Sig" for field in (source.get_fields() or {}).values()):
        raise sources.DocumentContentError("加密或带数字签名的 PDF 不能追加正文")
    first = len(source.pages) + 1
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    appendix = io.BytesIO()
    canvas = Canvas(appendix, pagesize=(595, 842))
    lines = [line[n:n+42] for line in (heading + "\n" + answer).splitlines()
             for n in range(0, max(1, len(line)), 42)]
    for pos in range(0, len(lines), 44):
        canvas.setFont("STSong-Light", 11)
        for n, line in enumerate(lines[pos:pos+44]):
            canvas.drawString(40, 791 - 17*n, line)
        canvas.showPage()
    canvas.save()
    extra = PdfReader(appendix)
    last = first + len(extra.pages) - 1
    if last > sources.MAX_PAGES:
        raise sources.DocumentContentError("追加后 PDF 页数超过索引上限")
    extracted = "".join(page.extract_text() for page in extra.pages)
    if "".join(extracted.split()) != "".join((heading + answer).split()):
        raise sources.DocumentContentError("PDF 无法完整显示所填字符，请选择其他目标文档")
    writer = PdfWriter(clone_from=source)
    for page in extra.pages:
        writer.add_page(page)
    writer.pages[first-1][NameObject("/KBReviewedAnswer")] = TextStringObject(answer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), dict(first=first, last=last)


def append(filename, raw, heading, answer):
    ext = Path(filename).suffix.lower()
    if ext in {".md", ".markdown", ".txt"}:
        content, region = append_text(filename, raw, heading, answer)
    elif ext == ".docx":
        content, region = append_word(raw, heading, answer)
    elif ext == ".xlsx":
        content, region = append_sheet(raw, heading, answer)
    elif ext == ".pdf":
        content, region = append_pdf(raw, heading, answer)
    else:
        raise sources.DocumentContentError("不支持向此文件格式追加正文")
    region["hash"] = sources.digest(answer)
    return content, region


def contains(region, locator):
    if locator["kind"] == "cells":
        if locator["sheet_name"] != region.get("sheet"):
            return False
        match = re.fullmatch(r"A(\d+)(?::A\d+)?", locator["cell_range"])
        if not match:
            return False
        number = int(match[1])
    else:
        number = locator.get("paragraph_no", locator.get("page_no"))
    return region["first"] <= number <= region["last"]


def approved_text(doc, region):
    raw, ext = doc["content"], Path(doc["filename"]).suffix.lower()
    if "offset" in region:
        start = region["offset"]
        answer = sources.decode_text(raw)[start:start + region["length"]]
    elif ext == ".docx":
        paragraphs = Document(io.BytesIO(raw)).paragraphs
        answer = paragraphs[region["first"]-1].text if len(paragraphs) >= region["first"] else ""
    elif ext == ".xlsx":
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            if region["sheet"] not in workbook.sheetnames:
                return None
            sheet = workbook[region["sheet"]]
            answer = "".join(str(row[0] or "") for row in sheet.iter_rows(min_row=region["first"], max_row=region["last"],
                                                                            max_col=1, values_only=True))
        finally:
            workbook.close()
    elif ext == ".pdf":
        pages = PdfReader(io.BytesIO(raw)).pages
        answer = pages[region["first"]-1].get("/KBReviewedAnswer", "") if len(pages) >= region["last"] else ""
    else:
        return None
    return answer if sources.digest(answer) == region["hash"] else None



def proof(parts):
    # New versions receive new chunk IDs. Pin the approved excerpts and their
    # positions so later independent appends cannot change an earlier answer.
    return sources.digest(json.dumps([(part[1], part[3]) for part in parts], ensure_ascii=False))


def queue_revision(connection, doc, content, *, managed):
    # Older reviewed answers pin a whole text document. Before extending it,
    # convert those bindings to the original span, keeping their answers intact.
    old_digest = hashlib.sha256(doc["content"]).hexdigest()
    legacy_filter = """kind='gap_answer' AND outcome='answered' AND document_id=?
                       AND COALESCE(suggestion,'')<>'append' AND archive_note=?"""
    if connection.execute("SELECT 1 FROM closure_reviews WHERE " + legacy_filter, (doc["id"], old_digest)).fetchone():
        original = sources.decode_text(doc["content"])
        answer = original.strip()
        anchor = dict(first=1, last=sum(1 for _ in sources.sections(doc["filename"], doc["content"])),
                      offset=len(original)-len(original.lstrip()), length=len(answer),
                      hash=sources.digest(answer), proof=proof(rag.document_parts(doc)))
        connection.execute("UPDATE closure_reviews SET suggestion='append',archive_note=? WHERE " + legacy_filter,
                           (json.dumps(anchor), doc["id"], old_digest))
    digest = hashlib.sha256(content).hexdigest()
    before = freshness.version_hash(doc["version"], old_digest,
                                    doc["classification"], doc["change_revision"], hash_rule_version=2,
                                    index_generation=doc["index_generation"])
    connection.execute("""UPDATE documents SET content=?,content_digest=?,version=version+1,status='queued',
                          error=NULL,source_indexed=0,chunk_count=0 WHERE id=?""", (content, digest, doc["id"]))
    if managed:
        index_publish.enqueue(connection, kb_id=doc["kb_id"], document_id=doc["id"], purpose="rebuild")
    else:
        connection.execute("UPDATE documents SET change_revision=change_revision+1 WHERE id=?", (doc["id"],))
    after = freshness.version_hash(doc["version"]+1, digest, doc["classification"], doc["change_revision"]+1,
                                   hash_rule_version=2, index_generation=doc["index_generation"])
    freshness.record_change(connection, kb_id=doc["kb_id"], document_id=doc["id"], change_type="content_updated",
                            prev_version_hash=before, new_version_hash=after, prev_version=doc["version"],
                            new_version=doc["version"]+1)
    connection.execute("DELETE FROM semantic_cache_entries WHERE kb_id=?", (doc["kb_id"],))
