"""Coverage repair is model-mediated, bounded, and independently checkpointed."""
import json
import os
import unittest
from unittest.mock import patch

import db
import graph_pipeline
import main
import test_graph_pipeline


class CoverageRepairTests(unittest.TestCase):
    quote = test_graph_pipeline.GraphPipelineTests.quote
    question = test_graph_pipeline.GraphPipelineTests.question
    setUp = test_graph_pipeline.GraphPipelineTests.setUp
    call = test_graph_pipeline.GraphPipelineTests.call
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events
    replay = test_graph_pipeline.GraphPipelineTests.replay

    def enable(self, **extra):
        self.enterContext(patch.dict(os.environ, {"KB_COVERAGE_REPAIR_ENABLED": "true",
                                                  "KB_COVERAGE_REPAIR_MAX_ROUNDS": "1", **extra}))

    def test_repairs_through_model_then_validates_without_retrieval_rewrite(self):
        self.enable(KB_REWRITE_ENABLED="true")
        self.raw = '{"segments":[]}'
        original = main.generate_graph_repair
        captured = []
        async def supplement(state, user):
            captured.append(state["repair_targets"])
            self.raw = '{"segments":[{"citations":[1],"span":1}]}'
            return await original(state, user)
        path = self.new_graph()
        with patch.object(main, "generate_graph_repair", supplement):
            result = self.events(path + "/stream", json={"content": self.question})
        answer = result["done"]["id"]
        self.assertEqual(result["done"]["disposition"]["type"], "answer")
        self.assertIn(self.quote, result["done"]["content"])
        self.assertEqual(self.model_calls, 2)
        self.assertEqual(self.embed_query.call_count, 1)
        self.assertEqual((captured[0][0]["evidence_number"], captured[0][0]["span"]), (1, 1))
        trace = self.replay(answer)
        self.assertEqual(trace["repair_rounds"], 1)
        self.assertNotIn("rewrite_trace", trace)
        record = trace["repair_trace"][0]
        self.assertEqual(record["completed_slots"], [self.question])
        self.assertEqual(record["coverage_before"]["valid"], 0)
        self.assertEqual(record["coverage_after"]["valid"], 1)
        self.assertEqual(record["added_segments"], [{"citations": [1], "span": 1}])
        with db.connect() as c:
            saved = json.loads(c.execute("SELECT trace FROM retrieval_traces WHERE answer_message_id=?", (answer,)).fetchone()[0])
            self.assertEqual(saved["repair_trace"], trace["repair_trace"])

    def test_model_can_decline_and_limit_then_reaches_existing_handoff(self):
        self.enable(RAG_LOW_CONFIDENCE_ACTION="handoff")
        self.raw = '{"segments":[]}'
        path = self.new_graph()
        result = self.events(path + "/stream", json={"content": self.question})
        self.assertIn("interrupted", result)
        self.assertEqual(self.model_calls, 2)
        trace = self.replay(result["start"]["id"])
        self.assertEqual(trace["repair_rounds"], 1)
        self.assertEqual(trace["repair_trace"][0]["added_segments"], [])
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM review_tickets").fetchone()[0], 1)

    def test_every_missing_slot_must_have_a_deterministic_match(self):
        self.enable()
        self.raw = '{"segments":[]}'
        path = self.new_graph()
        result = self.events(path + "/stream", json={"content": "备份保留多少天，以及恢复如何申请？"})
        self.assertEqual(result["done"]["disposition"]["type"], "refuse")
        self.assertEqual(self.model_calls, 1)
        self.assertNotIn("repair_trace", self.replay(result["done"]["id"]))

    def test_completed_repair_is_not_generated_again_after_validation_failure(self):
        self.enable()
        self.raw = '{"segments":[]}'
        original_repair = main.generate_graph_repair
        original_validate = main.validate_graph_turn
        async def supplement(state, user):
            self.raw = '{"segments":[{"citations":[1],"span":1}]}'
            return await original_repair(state, user)
        def fail_after_repair(state, user):
            if state.get("repair_pending"):
                raise TimeoutError("failure after repair checkpoint")
            return original_validate(state, user)
        path = self.new_graph()
        with patch.object(main, "generate_graph_repair", supplement), patch.object(main, "validate_graph_turn", fail_after_repair):
            failed = self.events(path + "/stream", json={"content": self.question})
        answer = failed["start"]["id"]
        trace = self.replay(answer)
        self.assertEqual(trace["failed_node"], "validate")
        self.assertEqual(len(trace["repair_trace"]), 1)
        with patch.object(main, "generate_graph_repair", side_effect=AssertionError("repair repeated")):
            result = self.events(path + f"/{answer}/resume")
        self.assertEqual(result["done"]["disposition"]["type"], "answer")
        self.assertEqual(self.model_calls, 2)
        self.assertEqual(len(self.replay(answer)["repair_trace"]), 1)

    def test_only_model_selected_segments_are_merged_and_deduplicated(self):
        previous = [{"citations": [1], "span": 2}]
        response = '{"segments":[{"span":2,"citations":[1]},{"citations":[1],"span":4}]}'
        merged, additions = graph_pipeline.merge_repair_segments(previous, response)
        self.assertEqual(json.loads(merged)["segments"], [*previous, {"citations": [1], "span": 4}])
        self.assertEqual(additions, [{"citations": [1], "span": 4}])
        merged, additions = graph_pipeline.merge_repair_segments(previous, '{"segments":[]}')
        self.assertEqual(json.loads(merged)["segments"], previous)
        self.assertEqual(additions, [])

    def test_zero_budget_skips_repair(self):
        self.enable(KB_COVERAGE_REPAIR_MAX_ROUNDS="0")
        self.raw = '{"segments":[]}'
        path = self.new_graph()
        result = self.events(path + "/stream", json={"content": self.question})
        self.assertEqual(self.model_calls, 1)
        self.assertEqual(result["done"]["disposition"]["type"], "refuse")

class WithdrawalGuardTests(unittest.TestCase):
    def test_model_request_is_checked_against_all_eligibility_guards(self):
        previous = [{"citations": [1], "span": 2}, {"citations": [2], "span": 3}]
        raw = json.dumps({"segments": [], "withdrawals": previous})
        eligible = [{"segment": segment, "validation_passed": True, "gold_match": False, "coverage_matches": [None]}
                    for segment in previous]
        eligible[1]["gold_match"] = True
        remaining, withdrawn, rejected = graph_pipeline.apply_withdrawals(previous, raw, eligible)
        self.assertEqual(remaining, [previous[1]])
        self.assertEqual([record["segment"] for record in withdrawn], [previous[0]])
        self.assertEqual(rejected, [previous[1]])
        eligible[0]["coverage_matches"] = ["quote_terms"]
        self.assertEqual(graph_pipeline.apply_withdrawals(previous, raw, eligible)[1], [])

    def test_previously_covered_slot_regression_is_detected(self):
        before = [{"question": "旧槽", "covered": True, "scope_match": True},
                  {"question": "缺失槽", "covered": False, "scope_match": False}]
        state = {"repair_pending": True, "repair_withdrawals_active": True,
                 "repair_trace": [{"coverage_before": {"subquestion_checks": before}}]}
        assessment = {"signals": {"coverage": {"subquestion_checks": [
            {"question": "旧槽", "covered": False, "scope_match": False},
            {"question": "缺失槽", "covered": True, "scope_match": True}]}}}
        self.assertTrue(graph_pipeline.coverage_regressed(state, assessment))
        state["repair_withdrawals_active"] = False
        self.assertTrue(graph_pipeline.coverage_regressed(state, assessment))
        state["repair_rollback_attempted"] = True
        self.assertFalse(graph_pipeline.coverage_regressed(state, assessment))

    def test_gold_phrase_and_semantic_point_are_both_protected(self):
        from pathlib import Path
        import shutil
        import tempfile
        import coverage_repair
        quote = "备用材料已归档。"
        state = {
            "question": "备份保留多少天？", "raw": '{"segments":[{"citations":[1],"span":1}]}',
            "assessment": {"signals": {"coverage": {"subquestion_checks": [
                {"question": "备份保留多少天？", "covered": False, "scope_match": False}]}}},
            "candidates": {1: {"chunk_id": "old", "document_id": "doc", "excerpt": quote, "retrieval": 0}},
            "reports": [{"valid": True, "quote": quote, "chunk_ids": ["old"]}],
        }
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            shutil.copyfile(Path(__file__).parents[2] / "eval/judgement.py", directory / "judgement.py")
            dataset = {"cases": [{"id": "test", "question": state["question"], "expected_doc_ids": ["doc"],
                                  "gold_evidence": [{"document_id": "doc", "supporting_quotes": ["备用材料"]}]}]}
            path = directory / "eval_cases.json"
            path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(coverage_repair.withdrawal_candidates(state, directory)[0], [])
            dataset["cases"][0]["gold_evidence"][0]["supporting_quotes"] = ["另一条正确答案"]
            path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
            eligible, _ = coverage_repair.withdrawal_candidates(state, directory)
            self.assertEqual(len(eligible), 1)
            dataset["cases"][0]["citation_judgement"] = {"mode": "semantic_points", "points": [
                {"id": "protected", "concepts": [["备用材料"], ["归档"]]}]}
            path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(coverage_repair.withdrawal_candidates(state, directory)[0], [])

    def test_no_gold_means_keep_every_old_segment(self):
        from pathlib import Path
        import tempfile
        import coverage_repair
        with tempfile.TemporaryDirectory() as root:
            eligible, protection = coverage_repair.withdrawal_candidates({}, Path(root))
        self.assertEqual(eligible, [])
        self.assertFalse(protection["available"])

    def test_explicit_withdrawal_wins_over_contradictory_addition(self):
        import asyncio
        from types import SimpleNamespace
        old = {"citations": [1], "span": 3}
        new = {"citations": [1], "span": 2}
        eligible = {"segment": old, "quote": "旧句", "validation_passed": True,
                    "gold_match": False, "coverage_matches": [None]}
        state = {"raw": json.dumps({"segments": [old]}), "reports": [{"valid": True}],
                 "repair_round": 1, "repair_targets": [], "repair_trace": [], "trace": None,
                 "assessment": {"signals": {"coverage": {"valid": 0}}}}
        async def generate(state, user):
            return {"raw": json.dumps({"segments": [new, old], "withdrawals": [old]}),
                    "withdrawal_candidates": [eligible]}
        runtime = SimpleNamespace(context=SimpleNamespace(repair=generate, user={}))
        with patch.object(graph_pipeline, "get_stream_writer", return_value=lambda value: None):
            result = asyncio.run(graph_pipeline.repair_node(state, runtime))
        self.assertEqual(json.loads(result["raw"])["segments"], [new])
        self.assertEqual(result["repair_trace"][0]["withdrawal_addition_conflicts"], [old])
        self.assertEqual(json.loads(result["repair_kept_all_raw"])["segments"], [old, new])

    def test_rollback_restores_kept_all_version_and_clears_active_withdrawal(self):
        import asyncio
        raw = '{"segments":[{"citations":[1],"span":2},{"citations":[1],"span":3}]}'
        state = {"repair_kept_all_raw": raw, "repair_trace": [{"withdrawn_segments": [{"gold_match": False}]}],
                 "trace": {"repair_trace": []}}
        result = asyncio.run(graph_pipeline.repair_rollback_node(state, None))
        self.assertEqual(result["raw"], raw)
        self.assertFalse(result["repair_withdrawals_active"])
        self.assertTrue(result["repair_trace"][0]["withdrawals_rolled_back"])
        self.assertEqual(result["repair_trace"][0]["effective_withdrawn_segments"], [])
