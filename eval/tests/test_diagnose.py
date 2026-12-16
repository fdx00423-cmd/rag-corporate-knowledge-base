"""Offline attribution checks with synthetic saved-result fixtures."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("diagnose", Path(__file__).parents[1] / "diagnose.py")
diagnose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnose)


def case(ident, expected="answer", action="answer", citations=None):
    return {"id": ident, "question": "测试问题", "expected_action": expected, "action": action,
            "answer": {"id": 2}, "citation_checks": citations or [],
            "confidence_event": {"level": "low", "score": 49,
                "reason_codes": ["incomplete_coverage", "weak_rerank"],
                "signals": {"coverage": {"valid": 0, "expected": 1, "subquestion_checks": [
                    {"question": "未覆盖问题", "covered": False, "scope_match": False}]}}}}


def run(cases):
    return {"path": "fixture", "sha256": "fixture", "data": {"dataset_sha256": "dataset"},
            "cases": {row["id"]: row for row in cases}}


class DiagnosisTests(unittest.TestCase):
    def test_correct_external_refusals_excluded_and_absent_gates_not_invented(self):
        report = diagnose.unanswered_report(run([case("X05", action="refuse"),
                                                 case("R01", expected="refuse", action="refuse")]))
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["cases"][0]["coverage"]["covered"], 0)
        self.assertEqual(report["cases"][0]["coverage"]["uncovered_questions"], ["未覆盖问题"])
        self.assertIsNone(report["cases"][0]["gates"])
        self.assertEqual(report["by_gate_reason_code"], {"incomplete_coverage": 1})
        self.assertNotIn("scope_mismatch", report["by_gate_reason_code"])

    def test_verified_gold_categories_and_known_phrase_require_exact_identity(self):
        citations = [
            {"document_id": "doc", "excerpt": "源不匹配", "correct": False, "verified": False, "gold_match": True},
            {"document_id": "doc", "excerpt": "额外句子", "correct": False, "verified": True, "gold_match": False},
            {"document_id": "doc", "excerpt": "旧结果", "correct": False},
        ]
        report = diagnose.citations_report(run([case("X03", citations=citations)]), {})
        self.assertEqual(report["by_category"], {"gold_miss": 1, "inconsistent_or_missing_flags": 1,
                                                 "source_verification_failure": 1})
        self.assertEqual(report["known_exact_count"], 0)
        ident, doc, excerpt, label = diagnose.KNOWN_MISSES[0]
        self.assertEqual(diagnose.known_miss(ident, {"document_id": doc, "excerpt": excerpt}), label)
        self.assertIsNone(diagnose.known_miss(ident, {"document_id": "different", "excerpt": excerpt}))

    def test_reference_comparison_keeps_lost_correct_citations_and_multiplicity(self):
        correct = {"document_id": "doc", "excerpt": "已命中", "correct": True, "verified": True, "gold_match": True}
        incorrect = {**correct, "excerpt": "未命中", "gold_match": False, "correct": False}
        old = run([case("X05", citations=[correct, correct]), case("S08", citations=[correct])])
        new = run([case("X05", action="refuse"), case("S08", citations=[correct, incorrect])])
        report = diagnose.regression_report(old, new)
        self.assertEqual(report["formerly_answered_now_unanswered"], ["X05"])
        self.assertEqual(report["reference"]["citation_count"], 3)
        self.assertEqual(report["current"]["citation_count"], 2)
        self.assertEqual(report["new_incorrect"][0]["case_id"], "S08")
        removed = next(row for row in report["changed_cases"] if row["id"] == "X05")["removed"]
        self.assertEqual(removed[0]["count"], 2)

    def test_retention_unknown_until_matching_offline_audit_supplied(self):
        row = case("X02")
        row["trace"] = {"rewrite_trace": [{"round": 1, "query": "补检", "new_chunk_count": 2}]}
        self.assertIsNone(diagnose.retained_status(row)["value"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.json"
            path.write_text(json.dumps({"dataset_sha256": "dataset", "rewrite_audits": [
                {"case": "X02", "answer_id": 2, "queries": row["trace"]["rewrite_trace"],
                 "assessments": [{"retained_prior_answer": True}]}]}), encoding="utf-8")
            before = path.read_bytes()
            audit = diagnose.load_audit(path, run([row]))
            self.assertTrue(diagnose.retained_status(row, audit)["value"])
            self.assertEqual(path.read_bytes(), before)
            row["answer"]["id"] = 3
            with self.assertRaises(ValueError):
                diagnose.load_audit(path, run([row]))

    def test_changed_case_sets_and_gates_serialized_as_json_are_supported(self):
        row = case("D01", action="refuse")
        row["confidence_event"]["gates"] = '["incomplete_coverage"]'
        report = diagnose.build_report(run([row]), run([case("X05")]))
        self.assertTrue(report["warnings"])
        self.assertEqual(report["unanswered"]["a"]["by_stored_gate"], {"incomplete_coverage": 1})
        self.assertEqual({r["presence"] for r in report["a_b_comparison"]}, {"only_a", "only_b"})
        self.assertIn("未记录", diagnose.markdown(report))

    def test_duplicate_case_ids_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.json"
            path.write_text(json.dumps({"cases": [case("S01"), case("S01")]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                diagnose.load_run(Path(tmp))

    def test_percentage_uses_conventional_half_up_rounding(self):
        self.assertEqual(diagnose.rate(.90625), "90.63%")
        self.assertEqual(diagnose.rate(None), "无引用")
