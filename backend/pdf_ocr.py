"""Turn image-only PDF pages into persistent, page-addressable text sources."""

import io
import threading
from contextlib import closing
from functools import lru_cache

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError
from pypdf.generic import BooleanObject, NameObject


MAX_PAGES = 300
MAX_SCANNED_PAGES = 35
MAX_OCR_SIDE = 2800
OCR_MARKER = "/KBRecognizedText"
_inference = threading.Lock()


@lru_cache(maxsize=1)
def engine():
    from rapidocr import RapidOCR

    return RapidOCR(params={"EngineConfig.onnxruntime.intra_op_num_threads": 2,
                            "EngineConfig.onnxruntime.inter_op_num_threads": 1})


def recognize(document, number):
    with closing(document.get_page(number)) as page:
        width, height = page.get_size()
        if width <= 0 or height <= 0:
            raise ValueError("PDF 页面尺寸无效")
        scale = min(220 / 72, MAX_OCR_SIDE / max(width, height))
        with closing(page.render(scale=scale)) as bitmap:
            encoded = io.BytesIO()
            bitmap.to_pil().save(encoded, format="PNG")
            result = engine()(encoded.getvalue())
    return [line.strip() for line in (result.txts or ()) if line.strip()]


def text_layer(lines, width, height):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen.canvas import Canvas

    if "STSong-Light" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    layer = io.BytesIO()
    pdf = Canvas(layer, pagesize=(width, height), pageCompression=1)
    font_size = max(0.5, min(10, height / (2 * (len(lines) + 1)), width / (max(map(len, lines)) + 2)))
    text = pdf.beginText(font_size, height - font_size)
    text.setFont("STSong-Light", font_size)
    text.setTextRenderMode(3)
    for line in lines:
        text.textLine(line)
    pdf.drawText(text)
    pdf.save()
    return PdfReader(layer).pages[0]


def normalize(raw):
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted or len(reader.pages) > MAX_PAGES:
            raise ValueError(f"PDF 已加密或超过 {MAX_PAGES} 页")
        scanned = [index for index, page in enumerate(reader.pages) if not (page.extract_text() or "").strip()]
        if not scanned:
            return raw
        if len(scanned) > MAX_SCANNED_PAGES:
            raise ValueError(f"单份 PDF 最多识别 {MAX_SCANNED_PAGES} 个无文字页，可按章节拆分")

        import pypdfium2

        with _inference, closing(pypdfium2.PdfDocument(raw)) as document:
            writer = PdfWriter(clone_from=reader)
            recognized = {}
            for index in scanned:
                lines = recognize(document, index)
                if not lines:
                    continue
                page = writer.pages[index]
                width, height = float(page.mediabox.width), float(page.mediabox.height)
                page.merge_translated_page(text_layer(lines, width, height), float(page.mediabox.left), float(page.mediabox.bottom))
                page[NameObject(OCR_MARKER)] = BooleanObject(True)
                recognized[index] = lines
        if not recognized:
            if len(scanned) == len(reader.pages):
                raise ValueError("扫描 PDF 未识别出文字，请检查清晰度和页面方向")
            return raw
        result = io.BytesIO()
        writer.write(result)
        searchable = result.getvalue()
        reopened = PdfReader(io.BytesIO(searchable))
        for index, lines in recognized.items():
            actual = "".join((reopened.pages[index].extract_text() or "").split())
            if any("".join(line.split()) not in actual for line in lines):
                raise ValueError(f"第 {index + 1} 页未能生成可核验的 OCR 文字层")
        return searchable
    except ImportError as error:
        raise ValueError("扫描 PDF 需要安装项目的 OCR 依赖") from error
    except PyPdfError as error:
        raise ValueError("无法读取 PDF，请检查文件是否损坏") from error
