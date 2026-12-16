"""Case-dive attribution uses saved artifacts only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))
import case_dive


class CaseDiveTests(unittest.TestCase):
    phrase = {"document_id": "expected", "phrase": "应暂停报销并核查", "filename": "test"}

    def candidate(self):
        return {"document_id": "expected", "chunk_id": "chunk", "excerpt": "规定：应暂停报销并核查。"}

    def state(self, choices=None):
        return {"candidates": {1: {**self.candidate(), "choices":
            choices if choices is not None else {2: {"text": "应暂停报销并核查。"}}}}}

    def classify(self, candidates, state, segments=None, saved=True):
        return case_dive.phrase_diagnosis(self.phrase, candidates, state, segments or [], saved)

    def test_retrieval_missing_is_A_and_unknown_excerpt_is_not_A(self):
        self.assertEqual(self.classify([], self.state())["modes"], ["A"])
        unknown = {**self.candidate(), "excerpt": None}
        result = self.classify([unknown], {})
        self.assertIsNone(result["physically_recalled"])
        self.assertEqual(result["modes"], [])

    def test_selection_B_checks_visible_span_instead_of_full_chunk(self):
        result = self.classify([self.candidate()], self.state(choices={2: {"text": "无关条款"}}))
        self.assertTrue(result["physically_recalled"])
        self.assertFalse(result["model_visible"])
        self.assertEqual(result["modes"], ["B"])

    def test_rejection_is_C_only_for_submitted_expected_text(self):
        segment = {"document_ids": ["expected"], "submitted_quote": self.phrase["phrase"],
                   "valid": False, "segment": 1}
        result = self.classify([self.candidate()], self.state(), [segment])
        self.assertEqual(result["modes"], ["C"])
        self.assertTrue(result["discarded"])

    def test_model_omission_is_explicitly_outside_ABC(self):
        result = self.classify([self.candidate()], self.state())
        self.assertEqual(result["modes"], [])
        self.assertEqual(result["conclusion"], "三类之外：模型未选择期望句")
        self.assertTrue(result["model_visible"])
        self.assertFalse(result["generated"])

    def test_missing_model_artifacts_cannot_be_called_omission(self):
        result = self.classify([self.candidate()], {}, saved=False)
        self.assertIsNone(result["generated"])
        self.assertIsNone(result["model_visible"])
        self.assertEqual(result["conclusion"], "证据不足，无法归类")

    def test_validated_phrase_is_preserved_even_when_coverage_failed_elsewhere(self):
        segment = {"document_ids": ["expected"], "submitted_quote": self.phrase["phrase"],
                   "valid": True, "segment": 1}
        result = self.classify([self.candidate()], self.state(), [segment])
        self.assertTrue(result["valid"])
        self.assertFalse(result["discarded"])
        self.assertEqual(result["modes"], [])

    def test_readonly_connection_refuses_writes_and_missing_db_is_not_created(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "test.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE test(value TEXT)")
            with case_dive.readonly_db(path) as connection:
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute("INSERT INTO test VALUES('write')")
            missing = Path(root) / "missing.sqlite3"
            with self.assertRaises(sqlite3.OperationalError):
                with case_dive.readonly_db(missing):
                    pass
            self.assertFalse(missing.exists())

    def test_saved_reports_and_database_reasons_remain_separate(self):
        state = self.state()
        state.update(raw=json.dumps({"segments": [{"citations": [1], "span": 2}]}),
                     reports=[{"valid": False, "quote": "", "chunk_ids": []}])
        checks = [{"id": 1, "number": 1, "chunk_id": "chunk", "result": "rejected", "reason": "content_mismatch"}]
        segments, error = case_dive.validation_segments(state, checks)
        self.assertIsNone(error)
        self.assertEqual(segments[0]["status"], "discarded")
        self.assertEqual(segments[0]["reasons"], ["content_mismatch"])
        self.assertEqual(segments[0]["submitted_quote"], "应暂停报销并核查。")

    def test_absent_retrieval_artifacts_do_not_imply_A(self):
        result = case_dive.phrase_diagnosis(self.phrase, [], {}, [], False, recall_complete=False)
        self.assertIsNone(result["physically_recalled"])
        self.assertEqual(result["modes"], [])

    def test_missing_segment_report_keeps_C_unknown(self):
        segment = {"document_ids": ["expected"], "submitted_quote": self.phrase["phrase"],
                   "valid": None, "segment": 1}
        result = self.classify([self.candidate()], self.state(), [segment])
        self.assertTrue(result["generated"])
        self.assertIsNone(result["discarded"])
        self.assertIsNone(result["valid"])
