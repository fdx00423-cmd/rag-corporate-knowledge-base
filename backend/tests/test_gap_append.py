import io
import os
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook
from reportlab.pdfgen.canvas import Canvas

import gap_append
import rag
import sources


class GapAppendTests(unittest.TestCase):
    def test_native_append_preserves_source_and_earlier_answer_binding(self):
        word, sheet, pdf = io.BytesIO(), io.BytesIO(), io.BytesIO()
        doc = Document()
        doc.add_paragraph("ORIGINAL")
        doc.save(word)
        book = Workbook()
        book.active["D2"] = "ORIGINAL"
        book.save(sheet)
        page = Canvas(pdf)
        page.drawString(40, 700, "ORIGINAL")
        page.save()
        for ext, data in [("txt", "ORIGINAL 原文".encode("gb18030")), ("md", b"# ORIGINAL\r\n"),
                          ("docx", word.getvalue()), ("xlsx", sheet.getvalue()), ("pdf", pdf.getvalue())]:
            with self.subTest(ext=ext), patch.dict(os.environ, {"CUTOVER_MODE": "legacy"}):
                name = "制度." + ext
                body = "先办蓝卡。\n\n复核使用蓝章，凭证存入蓝夹。"
                updated, region = gap_append.append(name, data, "原问题一", body)
                first = dict(id="doc", filename=name, content=updated, version=2)
                evidence = [p for p in rag.document_parts(first) if gap_append.contains(region, p[4])]
                self.assertTrue(evidence)
                later, other = gap_append.append(name, updated, "原问题二", "新答复")
                second = dict(first, content=later, version=3)
                parts = rag.document_parts(second)
                self.assertIn("ORIGINAL", sources.preview_text(name, later))
                self.assertEqual(gap_append.approved_text(second, region), body)
                self.assertEqual(gap_append.approved_text(second, other), "新答复")
                self.assertEqual(gap_append.proof(evidence),
                                 gap_append.proof([p for p in parts if gap_append.contains(region, p[4])]))
