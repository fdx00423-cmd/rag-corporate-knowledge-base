"""Restricted query rewriting, coverage recovery, and durable subquery progress."""
import json
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

import citations
import confidence
import db
import graph_pipeline
import main
import rag
import sources
import test_graph_pipeline


class RewriteTests(unittest.TestCase):
    quote = test_graph_pipeline.GraphPipelineTests.quote
    question = test_graph_pipeline.GraphPipelineTests.question
    setUp = test_graph_pipeline.GraphPipelineTests.setUp
    call = test_graph_pipeline.GraphPipelineTests.call
    new_graph = test_graph_pipeline.GraphPipelineTests.new_graph
    events = test_graph_pipeline.GraphPipelineTests.events
    replay = test_graph_pipeline.GraphPipelineTests.replay

    def test_trigger_blockers_override_all_whitelisted_reasons(self):
        state = {"rewrite_options": {"enabled": True, "max_rounds": 1}, "round": 0}
        for trigger in graph_pipeline.REWRITE_TRIGGERS:
            assessment = {"level": "low", "gates": [], "reason_codes": [trigger]}
            self.assertTrue(graph_pipeline.should_rewrite(state, assessment))
            self.assertTrue(graph_pipeline.should_rewrite(state, {**assessment, "level": "medium"}))
            for blocker in graph_pipeline.REWRITE_BLOCKERS:
                with self.subTest(trigger=trigger, blocker=blocker):
                    self.assertFalse(graph_pipeline.should_rewrite(
                        state, {**assessment, "gates": [blocker]},
                    ))
            self.assertFalse(graph_pipeline.should_rewrite({**state, "round": 1}, assessment))
            self.assertFalse(graph_pipeline.should_rewrite({}, assessment))

    def test_round_limit_reaches_existing_handoff_without_duplicate_trace(self):
        self.enterContext(patch.dict(os.environ, {"KB_REWRITE_ENABLED": "true", "KB_REWRITE_MAX_ROUNDS": "1",
                                                  "RAG_LOW_CONFIDENCE_ACTION": "handoff"}))
        self.raw = '{"segments":[]}'
        path = self.new_graph()
        result = self.events(path + "/stream", json={"content": self.question})
        self.assertIn("interrupted", result)
        trace = self.replay(result["start"]["id"])
        self.assertEqual(trace["rewrite_rounds"], 1)
        self.assertEqual(len(trace["rewrite_trace"]), 1)  # slot == resolved query
        self.assertEqual(self.model_calls, 2)
        self.assertEqual([node["node"] for node in trace["nodes"]].count("rewrite"), 1)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM review_tickets").fetchone()[0], 1)

    def test_subquery_failure_resumes_without_repeating_completed_search(self):
        self.enterContext(patch.dict(os.environ, {"KB_REWRITE_ENABLED": "true", "KB_REWRITE_MAX_ROUNDS": "1"}))
        question = "备份保留多少天，以及恢复如何申请？"
        self.raw = '{"segments":[]}'
        retrieve = main.retrieve
        calls = []
        failing = True
        def search(*args):
            nonlocal failing
            query = args[-1]
            calls.append(query)
            if len(calls) == 3 and failing:
                raise TimeoutError("second rewritten query failed")
            return retrieve(*args)
        with patch.object(main, "retrieve", search):
            path = self.new_graph()
            failed = self.events(path + "/stream", json={"content": question})
            answer = failed["start"]["id"]
            first = self.replay(answer)
            self.assertEqual(first["failed_node"], "rewrite")
            self.assertEqual(len(first["rewrite_trace"]), 1)
            completed = calls[1]
            failing = False
            # A fresh checkpointer connection is opened by each HTTP request.
            resumed = self.events(path + f"/{answer}/resume")
        self.assertIn("done", resumed)
        self.assertEqual(calls.count(completed), 1)
        trace = self.replay(answer)
        self.assertEqual(trace["rewrite_rounds"], 1)
        self.assertEqual(len(trace["rewrite_trace"]), 3)
        self.assertEqual([node["node"] for node in trace["nodes"]].count("rewrite"), 3)
        self.assertEqual(self.model_calls, 2)
        with db.connect() as c:
            saved = json.loads(c.execute("SELECT trace FROM retrieval_traces WHERE answer_message_id=?", (answer,)).fetchone()[0])
            self.assertEqual(saved["rewrite_trace"], trace["rewrite_trace"])

    def test_compound_coverage_improves_with_authorized_second_source(self):
        self.enterContext(patch.dict(os.environ, {"KB_REWRITE_ENABLED": "true", "KB_REWRITE_MAX_ROUNDS": "1"}))
        second = "恢复申请需要提交恢复工单。"
        with db.connect() as c:
            c.execute("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,index_generation)
                         VALUES('restore','kb','恢复申请.txt',?,'ready',1,'rev-two')""", (second.encode(),))
            locator = {"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(second)}
            c.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                         VALUES('restore-chunk','restore',1,?,?,?)""", (json.dumps(locator), second, sources.digest(second)))
        store = rag.vector_store()
        store.fixture.get.return_value = {"ids": ["chunk", "restore-chunk"], "documents": [self.quote, second]}
        first_hit = {"chunk_id": "chunk", "excerpt": self.quote, "distance": .04,
                     "metadata": {"document_id": "doc", "kb_id": "kb", "version": 1}}
        second_hit = {"chunk_id": "restore-chunk", "excerpt": second, "distance": .02,
                      "metadata": {"document_id": "restore", "kb_id": "kb", "version": 1}}
        hit_calls = 0
        def hits(*args, **kwargs):
            nonlocal hit_calls
            hit_calls += 1
            return [first_hit] if hit_calls == 1 else [first_hit, second_hit]
        generate = main.generate_graph_content
        async def choose(state, user):
            # Select one exact original span from every currently available source.
            self.raw = json.dumps({"segments": [{"citations": [number], "span": 1}
                                                for number in state["candidates"]]})
            return await generate(state, user)
        path = self.new_graph()
        with patch.object(rag, "search", hits), patch.object(main, "generate_graph_content", choose):
            response = self.events(path + "/stream", json={"content": "备份保留多少天，以及恢复如何申请？"})
        self.assertIn("done", response)
        trace = self.replay(response["start"]["id"])
        assessments = [node["summary"]["confidence"] for node in trace["nodes"] if node["node"] == "assess"]
        self.assertIn("incomplete_coverage", assessments[0]["reason_codes"])
        self.assertNotIn("incomplete_coverage", assessments[1]["reason_codes"])
        self.assertEqual(response["done"]["disposition"]["type"], "answer")
        self.assertEqual(len(response["done"]["citations"]), 2)
        self.assertGreater(sum(row["new_chunk_count"] for row in trace["rewrite_trace"]), 0)

    def test_merge_keeps_nearest_chunk_and_reassigns_unique_numbers(self):
        first = {3: {"chunk_id": "a", "number": 3, "distance": .4}}
        other = {1: {"chunk_id": "a", "number": 1, "distance": .1},
                 2: {"chunk_id": "b", "number": 2, "distance": .2}}
        merged = graph_pipeline.merge_candidates(first, other)
        self.assertEqual(list(merged), [1, 2])
        self.assertEqual(merged[1]["distance"], .1)
        self.assertEqual(first[3]["number"], 3)

    def test_speculative_retrieval_preserves_a_valid_publishable_answer(self):
        self.enterContext(patch.dict(os.environ, {"KB_REWRITE_ENABLED": "true", "KB_REWRITE_MAX_ROUNDS": "1"}))
        hit = {"chunk_id": "chunk", "excerpt": self.quote, "distance": .35,
               "metadata": {"document_id": "doc", "kb_id": "kb", "version": 1}}
        original = main.generate_graph_content
        async def generation(state, user):
            self.raw = '{"segments":[]}' if state.get("round", 0) else '{"segments":[{"citations":[1],"span":1}]}'
            return await original(state, user)
        path = self.new_graph()
        with patch.object(rag, "search", return_value=[hit]), patch.object(main, "generate_graph_content", generation):
            result = self.events(path + "/stream", json={"content": self.question})
        self.assertEqual(result["done"]["disposition"]["type"], "answer")
        self.assertIn(self.quote, result["done"]["content"])
        trace = self.replay(result["start"]["id"])
        final = [node for node in trace["nodes"] if node["node"] == "assess"][-1]
        self.assertTrue(final["summary"]["retained_prior_answer"])
        self.assertEqual(self.model_calls, 2)
