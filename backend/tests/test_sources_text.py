import io
import unittest
from unittest.mock import patch

from docx import Document
from reportlab.pdfgen.canvas import Canvas

import pdf_ocr
import rag

import sources


class TextParagraphTests(unittest.TestCase):
    def test_mixed_pdf_persists_an_ocr_page_without_changing_the_text_page(self):
        buffer = io.BytesIO()
        writer = Canvas(buffer)
        writer.drawString(30, 600, "Original text layer")
        writer.showPage()
        writer.rect(30, 30, 50, 60)
        writer.save()
        original = list(sources.sections("mixed.pdf", buffer.getvalue()))
        self.assertEqual(original[1].text, "")
        with patch.object(pdf_ocr, "recognize", return_value=["扫描制度编号 FIN-2048"]):
            processed = pdf_ocr.normalize(buffer.getvalue())
        pages = list(sources.sections("mixed.pdf", processed))
        self.assertEqual(pages[0].text, original[0].text)
        self.assertEqual(pages[1].locator, {"kind": "page", "page_no": 2, "ocr": True})
        chunk = next(part for part in rag.document_parts({"id": "mixed", "version": 1, "filename": "mixed.pdf", "content": processed})
                     if part[4]["page_no"] == 2)
        self.assertIn("FIN-2048", sources.source_context("mixed.pdf", processed, chunk[4], chunk[2])["match"])

    def test_long_sections_keep_source_offsets_after_adaptive_splitting(self):
        raw = "".join(f"第{number}条制度在财务服务步骤中说明材料准备和办理时限。" for number in range(1, 70)).encode()
        parts = rag.document_parts({"id": "long", "version": 1, "filename": "manual.txt", "content": raw})
        self.assertGreater(len(parts), 2)
        for _, _, excerpt, _, locator in parts:
            self.assertLessEqual(len(excerpt), 560)
            self.assertEqual(sources.source_context("manual.txt", raw, locator, excerpt)["match"], excerpt)

    def test_blank_lines_support_lf_crlf_cr_and_mixed_newlines(self):
        for newline in ("\n", "\r\n", "\r"):
            for extension in (".txt", ".md", ".markdown"):
                with self.subTest(newline=repr(newline), extension=extension):
                    text = (newline + "\t " + newline).join(("第一段。", "第二段。", "第三段。"))
                    parts = list(sources.sections("manual" + extension, text.encode()))
                    self.assertEqual([part.text for part in parts], ["第一段。", "第二段。", "第三段。"])
                    self.assertEqual([part.locator["paragraph_no"] for part in parts], [1, 2, 3])
        mixed = list(sources.sections("mixed.txt", "第一段。\r\n\n第二段。\n\r\n第三段。".encode()))
        self.assertEqual([part.text for part in mixed], ["第一段。", "第二段。", "第三段。"])

    def test_single_crlf_line_break_is_not_a_blank_paragraph(self):
        text = "## 标题\r\n正文第一行。\r\n正文第二行。"
        parts = list(sources.sections("manual.md", text.encode()))
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].text, text)

    def test_new_crlf_source_locator_highlights_correct_paragraph_and_neighbors(self):
        raw = "第一段。\r\n\r\n第二段。\r\n\r\n第三段。".encode()
        locator = {"kind": "paragraph", "paragraph_no": 2, "start": 0, "end": 4}
        context = sources.source_context("manual.txt", raw, locator, "第二段。")
        self.assertEqual(context["match"], "第二段。")
        self.assertEqual(context["previous"]["text"], "第一段。")
        self.assertEqual(context["following"]["text"], "第三段。")

    def test_legacy_crlf_single_paragraph_offsets_still_verify(self):
        text = "第一段。\r\n\r\n第二段。\r\n\r\n第三段。"
        start = text.index("第二段。")
        locator = {"kind": "paragraph", "paragraph_no": 1, "start": start, "end": start + 4}
        context = sources.source_context("manual.txt", text.encode(), locator, "第二段。")
        self.assertEqual(context["match"], "第二段。")
        self.assertEqual(context["before"], text[:start])
        self.assertIsNone(sources.source_context("manual.txt", text.encode(), locator, "伪造原文"))

    def test_legacy_full_chunk_context_remains_verifiable(self):
        text = "第一段。\r\n\r\n第二段。"
        locator = {"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(text)}
        self.assertEqual(sources.source_context("manual.md", text.encode(), locator, text)["match"], text)


class GeneratedAnswerShapeTests(unittest.TestCase):
    def test_nested_reference_has_to_name_the_same_source_span(self):
        parsed = sources.parse_answer('{"segments":[{"citations":[{"number":1,"span":2}],"span":2}]}')
        self.assertEqual((parsed.segments[0].citations, parsed.segments[0].span), ([1], 2))
        with self.assertRaisesRegex(ValueError, "invalid_format"):
            sources.parse_answer('{"segments":[{"citations":[{"number":1,"span":2}],"span":3}]}')


class DocxBoundaryTests(unittest.TestCase):
    @staticmethod
    def document(*, body=True, table=True):
        document = Document()
        if body:
            document.add_paragraph("请假须提前 2 个工作日提交。")
            document.add_paragraph("请假由直属主管审批。")
        if table:
            document.add_table(rows=1, cols=1).cell(0, 0).text = "虚构表格事实：连续请假须附交接清单。"
        raw = io.BytesIO()
        document.save(raw)
        return raw.getvalue()

    def test_tables_warn_without_indexing_cells_or_changing_body_locators(self):
        raw = self.document()
        with self.assertLogs("sources", level="WARNING") as logged:
            parts = rag.document_parts({"id": "docx", "version": 1, "filename": "synthetic-leave.docx", "content": raw})
        self.assertEqual([part[4]["paragraph_no"] for part in parts], [1, 2])
        self.assertNotIn("交接清单", "".join(part[2] for part in parts))
        self.assertIn("docx_tables_skipped", logged.output[0])
        self.assertIn("XLSX", logged.output[0])
        self.assertNotIn("虚构表格事实", logged.output[0])
        with self.assertLogs("sources", level="WARNING"):
            for _, _, text, _, locator in parts:
                self.assertEqual(sources.source_context("synthetic-leave.docx", raw, locator, text)["match"], text)

    def test_body_only_does_not_emit_table_warning(self):
        with self.assertNoLogs("sources", level="WARNING"):
            sections = list(sources.sections("synthetic-body.docx", self.document(table=False)))
        self.assertEqual(len(sections), 2)

    def test_table_only_is_not_reported_as_searchable_body(self):
        with self.assertLogs("sources", level="WARNING") as logged:
            with self.assertRaisesRegex(sources.DocumentContentError, "未提取到文字"):
                rag.document_parts({"id": "table", "version": 1, "filename": "synthetic-table.docx",
                                    "content": self.document(body=False)})
        self.assertIn("docx_tables_skipped", logged.output[0])


if __name__ == "__main__":
    unittest.main()
