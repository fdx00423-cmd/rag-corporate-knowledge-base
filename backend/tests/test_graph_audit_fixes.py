"""Regression cases for the LangGraph audit findings."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import db
import graph_pipeline
import main
import test_graph_pipeline


class BudgetTests(unittest.TestCase):
    def test_environment_budget_rejects_values_outside_zero_and_one(self):
        for name, options in (("KB_REWRITE_MAX_ROUNDS", graph_pipeline.rewrite_options),
                              ("KB_COVERAGE_REPAIR_MAX_ROUNDS", graph_pipeline.repair_options)):
            for value in ("-1", "2", "99"):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaises(ValueError):
                        options()

    def test_old_checkpoint_cannot_execute_a_second_round(self):
        state = {"round": 1, "rewrite_options": {"enabled": True, "max_rounds": 99},
                 "repair_round": 1, "repair_options": {"enabled": True, "max_rounds": 99}}
        self.assertFalse(graph_pipeline.should_rewrite(state, {"reason_codes": ["missing_evidence"]}))
        self.assertEqual(graph_pipeline.coverage_repair_targets(state, {}, {}), [])
        runtime = SimpleNamespace(context=SimpleNamespace(repair=AsyncMock()))
        asyncio.run(graph_pipeline.repair_node({"repair_round": 2}, runtime))
        runtime.context.repair.assert_not_called()
        result = asyncio.run(graph_pipeline.rewrite_node({"round": 2, "rewrite_queries": ["q"]}, None))
        self.assertEqual(result["rewrite_index"], 1)


class RecoveryTests(unittest.TestCase):
    quote = test_graph_pipeline.GraphPipelineTests.quote
    question = test_graph_pipeline.GraphPipelineTests.question
    setUp = test_graph_pipeline.GraphPipelineTests.setUp
    call = test_graph_pipeline.GraphPipelineTests.call
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events

    def test_initial_checkpoint_failure_recovers_frozen_sql_input(self):
        prior_calls = self.model_calls
        path = self.new_graph()
        with patch.object(graph_pipeline, "write_initial_checkpoint", side_effect=OSError("disk full")):
            self.events(path + "/stream", json={"content": self.question})
        with db.connect() as c:
            row = c.execute("SELECT id,graph_initial_state FROM messages WHERE role='assistant' ORDER BY id DESC").fetchone()
            self.assertEqual(json.loads(row["graph_initial_state"])["question"], self.question)
            answer_id = row["id"]
        self.call("POST", path + f"/{answer_id}/resume", user=2, status=404)
        with patch.dict(os.environ, {"KB_REWRITE_ENABLED": "true"}):
            result = self.events(path + f"/{answer_id}/resume")
        self.assertEqual(result["done"]["id"], answer_id)
        self.assertEqual(result["done"]["citation_status"], "verified")
        self.assertEqual(self.model_calls, prior_calls + 1)

    def test_missing_thread_with_existing_checkpoint_database_recovers(self):
        self.events(self.new_graph() + "/stream", json={"content": self.question})
        self.test_initial_checkpoint_failure_recovers_frozen_sql_input()

    def test_sql_input_serialization_failure_rolls_back_answer_reservation(self):
        path = self.new_graph()
        room = path.split("/")[3]
        state = {"invalid": object()}
        with self.assertRaises(TypeError):
            main.start_turn(room, 1, self.question, main.confidence.Settings(),
                            checkpointed=True, graph_initial=state)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM messages").fetchone()[0], 0)


class ClarificationTests(RecoveryTests):
    def test_clarification_finishes_then_accepts_a_new_turn(self):
        path = self.new_graph()
        self.raw = '{"segments":[]}'
        with patch.dict(os.environ, {"RAG_LOW_CONFIDENCE_ACTION": "clarify"}):
            first = self.events(path + "/stream", json={"content": "那这个呢？"})
            self.assertNotIn("interrupted", first)
            answer = first["done"]
            self.assertEqual(answer["disposition"]["type"], "clarify")
            self.raw = '{"segments":[{"citations":[1],"span":1}]}'
            second = self.events(path + "/stream", json={"content": "我问的是备份保留期限，保留多少天？"})
        self.assertNotEqual(answer["id"], second["done"]["id"])
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM messages WHERE id=?", (answer["id"],)).fetchone()[0], "done")
            self.assertEqual(c.execute("SELECT state FROM confidence_events WHERE message_id=?", (answer["id"],)).fetchone()[0], "scored")


class CommittedTests(unittest.TestCase):
    quote = test_graph_pipeline.GraphPipelineTests.quote
    question = test_graph_pipeline.GraphPipelineTests.question
    setUp = test_graph_pipeline.GraphPipelineTests.setUp
    call = test_graph_pipeline.GraphPipelineTests.call
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events

    def test_owner_receives_committed_handoff_without_executing_graph(self):
        path, answer, ticket = test_graph_pipeline.GraphHandoffTests.pending(self)
        revision = test_graph_pipeline.GraphHandoffTests.accept(self, ticket)
        payload = {"ticket_id": ticket, "revision": revision, "result": "负责人已确认"}
        publish = main.graph_handoff.publish
        def fail_after_commit(*args):
            publish(*args)
            raise RuntimeError("checkpoint gap")
        with patch.object(main.graph_handoff, "publish", side_effect=fail_after_commit):
            test_graph_pipeline.GraphHandoffTests.events_as_lead(self, ticket, payload)
        with patch.object(main, "publish_graph_turn", side_effect=AssertionError("must not republish")):
            result = self.events(path + f"/{answer}/resume")
        self.assertEqual(result["done"]["content"], payload["result"])
        with patch.object(graph_pipeline, "open_graph", side_effect=OSError("snapshot offline")):
            self.assertEqual(self.events(path + f"/{answer}/resume")["done"], result["done"])


class HandoffGapTests(unittest.TestCase):
    quote = test_graph_pipeline.GraphPipelineTests.quote
    question = test_graph_pipeline.GraphPipelineTests.question
    setUp = test_graph_pipeline.GraphPipelineTests.setUp
    call = test_graph_pipeline.GraphPipelineTests.call
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events

    def test_assignee_recovers_ticket_before_interrupt_checkpoint(self):
        test_graph_pipeline.seed_department_lead()
        path = self.new_graph()
        self.raw = '{"segments":[]}'
        prepare = main.prepare_graph_handoff
        def fail_after_ticket(*args):
            prepare(*args)
            raise RuntimeError("ticket committed before interrupt")
        with patch.dict(os.environ, {"RAG_LOW_CONFIDENCE_ACTION": "handoff"}), patch.object(main, "prepare_graph_handoff", side_effect=fail_after_ticket):
            self.events(path + "/stream", json={"content": self.question})
        with db.connect() as c:
            ticket = dict(c.execute("SELECT * FROM review_tickets").fetchone())
        decision = self.call("GET", f"/api/admin/review-tickets/{ticket['id']}/decision", user=6).json()
        self.assertIsNone(decision["decision"])
        revision = test_graph_pipeline.GraphHandoffTests.accept(self, ticket["id"])
        payload = {"ticket_id": ticket["id"], "revision": revision, "result": "负责人独立恢复"}
        self.call("POST", f"/api/admin/review-tickets/{ticket['id']}/graph/resume", json=payload, status=403)
        result = test_graph_pipeline.GraphHandoffTests.events_as_lead(self, ticket["id"], payload)
        self.assertEqual(result["done"]["content"], payload["result"])
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM review_tickets").fetchone()[0], 1)


class RepairFailureTests(unittest.TestCase):
    def test_bad_repair_retains_previous_without_gold_or_withdrawals(self):
        previous = [{"citations": [1], "span": 1}]
        state = {"raw": json.dumps({"segments": previous}), "reports": [{"valid": True}],
                 "repair_round": 1, "repair_targets": [], "repair_trace": [], "trace": None,
                 "assessment": {"signals": {"coverage": {"subquestion_checks": []}}}}
        for raw in ("{", "{}", '{"segments":null}', "[]", '{"segments":[null]}'):
            with self.subTest(raw=raw):
                runtime = SimpleNamespace(context=SimpleNamespace(user={}, repair=AsyncMock(return_value={"raw": raw})))
                with patch.object(graph_pipeline, "get_stream_writer", return_value=lambda _: None):
                    result = asyncio.run(graph_pipeline.repair_node(state, runtime))
                self.assertEqual(json.loads(result["raw"])["segments"], previous)
                self.assertEqual(json.loads(result["repair_kept_all_raw"])["segments"], previous)
                self.assertEqual(result["repair_trace"][0]["repair_failure"], "invalid_segments")

    def test_addition_regression_restores_previous_without_looping(self):
        slot = {"question": "old", "covered": True, "scope_match": True}
        state = {"repair_pending": True, "repair_withdrawals_active": False,
                 "repair_previous_raw": '{"segments":[]}', "trace": None,
                 "repair_trace": [{"coverage_before": {"subquestion_checks": [slot]}}]}
        assessment = {"signals": {"coverage": {"subquestion_checks": []}}}
        self.assertTrue(graph_pipeline.coverage_regressed(state, assessment))
        result = asyncio.run(graph_pipeline.repair_rollback_node(state, None))
        self.assertEqual(result["raw"], state["repair_previous_raw"])
        self.assertFalse(graph_pipeline.coverage_regressed({**state, **result}, assessment))


class GoldFailureTests(unittest.TestCase):
    def test_gold_failures_disable_withdrawal_but_core_errors_propagate(self):
        import tempfile
        from pathlib import Path
        import coverage_repair
        state = {"question": "q", "raw": '{"segments":[{"citations":[1],"span":1}]}',
                 "reports": [{"valid": True, "quote": "old", "chunk_ids": ["c"]}],
                 "candidates": {1: {"chunk_id": "c", "document_id": "d"}},
                 "assessment": {"signals": {"coverage": {"subquestion_checks": [{"question": "q"}]}}}}
        case = {"id": "test", "question": "q", "expected_doc_ids": ["d"],
                "gold_evidence": [{"document_id": "d", "supporting_quotes": ["correct"]}]}
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            dataset = directory / "eval_cases.json"
            judgement = directory / "judgement.py"
            judgement.write_text("def citation_match(*args): return False, []", encoding="utf-8")
            for raw in ("{", "{}", '{"cases":null}', '{"cases":[null]}'):
                dataset.write_text(raw, encoding="utf-8")
                eligible, protection = coverage_repair.withdrawal_candidates(state, directory)
                self.assertEqual(eligible, [])
                self.assertEqual(protection["reason"], "frozen_gold_invalid")
            dataset.write_text(json.dumps({"cases": [case]}), encoding="utf-8")
            with patch.object(Path, "read_bytes", side_effect=PermissionError("gold unreadable")):
                eligible, protection = coverage_repair.withdrawal_candidates(state, directory)
                self.assertEqual(eligible, [])
                self.assertFalse(protection["available"])
            judgement.write_text("raise RuntimeError('bad module')", encoding="utf-8")
            self.assertEqual(coverage_repair.withdrawal_candidates(state, directory)[1]["reason"], "frozen_judgement_unavailable")
            judgement.write_text("def citation_match(*args): raise RuntimeError('bad predicate')", encoding="utf-8")
            with patch.object(coverage_repair.confidence, "coverage_match", return_value=None):
                self.assertEqual(coverage_repair.withdrawal_candidates(state, directory)[1]["reason"], "frozen_gold_evaluation_failed")
            with patch.object(coverage_repair.confidence, "coverage_match", side_effect=RuntimeError("core error")):
                with self.assertRaisesRegex(RuntimeError, "core error"):
                    coverage_repair.withdrawal_candidates(state, directory)


class CacheContractTests(unittest.TestCase):
    quote = test_graph_pipeline.GraphPipelineTests.quote
    question = test_graph_pipeline.GraphPipelineTests.question
    setUp = test_graph_pipeline.GraphPipelineTests.setUp
    call = test_graph_pipeline.GraphPipelineTests.call
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events

    def test_disabled_loops_and_disabled_cache_have_identical_business_result(self):
        with patch.dict(os.environ, {"KB_REWRITE_ENABLED": "false", "KB_COVERAGE_REPAIR_ENABLED": "false", "KB_CACHE_ENABLED": "false"}):
            path = self.new_graph()
            legacy = self.events(path.removesuffix("/graph") + "/stream", json={"content": self.question})["done"]
            graph = self.events(self.new_graph() + "/stream", json={"content": self.question})["done"]
        legacy.pop("id")
        graph.pop("id")
        self.assertEqual(graph, legacy)

    def test_enabled_cache_retains_documented_entrypoint_difference(self):
        with patch.dict(os.environ, {"KB_REWRITE_ENABLED": "false", "KB_COVERAGE_REPAIR_ENABLED": "false", "KB_CACHE_ENABLED": "true"}):
            for _ in range(2):
                legacy = self.events(self.new_graph().removesuffix("/graph") + "/stream", json={"content": self.question})["done"]
            self.assertTrue(legacy["cache"]["hit"])
            before = self.model_calls
            graph = self.events(self.new_graph() + "/stream", json={"content": self.question})["done"]
        self.assertNotIn("cache", graph)
        self.assertEqual(self.model_calls, before + 1)
