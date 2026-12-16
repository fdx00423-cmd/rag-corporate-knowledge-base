"""Regression coverage for checkpoint recovery through the parallel SSE API."""

import json
import os
import unittest
from unittest.mock import patch

import db
import graph_pipeline
import main
import test_cache


class GraphPipelineTests(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call

    def new_graph(self):
        room = self.call("POST", "/api/conversations", status=201, json={"kb_id": "kb"}).json()["id"]
        return f"/api/conversations/{room}/graph"

    def events(self, path, **kwargs):
        response = self.call("POST", path, **kwargs)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = {}
        for item in response.text.strip().split("\n\n"):
            name, data = item.split("\ndata: ", 1)
            events[name.removeprefix("event: ")] = json.loads(data)
        return events

    def replay(self, answer_id):
        return self.call("GET", f"/api/admin/trace/{answer_id}/graph", user=3).json()

    def test_resume_after_generate_error_reuses_the_selection_checkpoint(self):
        path = self.new_graph()
        with patch.object(main, "stream_evidence_model", side_effect=TimeoutError("private diagnosis")):
            failed = self.events(path + "/stream", json={"content": self.question})
        answer_id = failed["start"]["id"]
        self.assertIn("error", failed)
        partial = self.replay(answer_id)
        self.assertIsNotNone(partial["initial_checkpoint"])
        self.assertEqual([node["node"] for node in partial["nodes"]], ["retrieve", "rerank", "select"])
        self.assertEqual((partial["failed_node"], partial["next"]), ("generate", ["generate"]))
        self.assertEqual((partial["status"], partial["confidence_event_state"]), ("failed", "failed"))
        self.assertNotIn("private diagnosis", json.dumps(partial))
        self.call("GET", f"/api/admin/trace/{answer_id}/graph", status=403)
        self.call("POST", path + f"/{answer_id}/resume", user=2, status=404)

        with patch.object(main, "retrieve", side_effect=AssertionError("retrieve repeated")):
            recovered = self.events(path + f"/{answer_id}/resume")["done"]
        self.assertEqual(recovered["id"], answer_id)
        self.assertEqual(recovered["citation_status"], "verified")
        self.assertEqual(self.embed_query.call_count, 1)
        self.assertEqual(self.model_calls, 1)
        with db.connect() as connection:
            status = connection.execute(
                "SELECT status FROM answer_freshness WHERE answer_message_id=?", (answer_id,)
            ).fetchone()[0]
            self.assertEqual(status, "fresh")

        full = self.replay(answer_id)
        self.assertEqual(full["nodes"][:3], partial["nodes"])
        self.assertEqual([node["node"] for node in full["nodes"]], list(graph_pipeline.NODES))
        self.assertEqual(full["confidence_event_id"], partial["confidence_event_id"])
        self.assertEqual(full["confidence_event_state"], "scored")
        self.assertEqual(full["retrieval_trace_answer_id"], answer_id)
        self.assertEqual(full["nodes"][4]["summary"]["accepted_segments"][0]["segment"], 1)
        self.assertEqual(full["nodes"][5]["summary"]["confidence"]["level"], "high")
        self.assertEqual(full["next"], [])
        self.assertIsNone(full["failed_node"])

    def test_resume_reconciles_publish_commit_when_checkpoint_is_missing(self):
        path = self.new_graph()
        publish = main.publish_turn

        def stop_after_commit(*args, **kwargs):
            publish(*args, **kwargs)
            raise RuntimeError("simulated failure before publish checkpoint")

        with patch.object(main, "publish_turn", side_effect=stop_after_commit) as called:
            events = self.events(path + "/stream", json={"content": self.question})
        answer_id = events["start"]["id"]
        self.assertIn("error", events)
        called.assert_called_once()
        partial = self.replay(answer_id)
        self.assertEqual((partial["status"], partial["failed_node"]), ("done", "publish"))
        self.assertEqual(partial["nodes"][-1]["node"], "assess")

        with patch.object(main, "publish_turn", side_effect=AssertionError("duplicate SQL commit")):
            recovered = self.events(path + f"/{answer_id}/resume")["done"]
            self.assertEqual(self.events(path + f"/{answer_id}/resume")["done"], recovered)
        self.assertEqual(recovered["id"], answer_id)
        self.assertEqual(self.replay(answer_id)["nodes"][-1]["node"], "publish")
        self.assertEqual(self.model_calls, 1)
        with db.connect() as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM retrieval_traces WHERE answer_message_id=?", (answer_id,)
            ).fetchone()[0], 1)

    def test_resume_refuses_to_send_revoked_evidence_to_the_model(self):
        path = self.new_graph()
        with patch.object(main, "stream_evidence_model", side_effect=TimeoutError):
            failed = self.events(path + "/stream", json={"content": self.question})
        answer_id = failed["start"]["id"]
        with db.connect() as connection:
            connection.execute("UPDATE documents SET classification='restricted' WHERE id='doc'")
        self.assertIn("error", self.events(path + f"/{answer_id}/resume"))
        self.assertEqual(self.model_calls, 0)
        self.assertEqual(self.replay(answer_id)["failed_node"], "generate")


def seed_department_lead():
    with db.connect() as conn:
        conn.execute("UPDATE users SET department='运维部' WHERE id=1")
        conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                        VALUES(6,'ops_lead','unused','user','运维部',1) ON CONFLICT(id) DO NOTHING""")


class GraphHandoffTests(unittest.TestCase):
    quote = GraphPipelineTests.quote
    question = GraphPipelineTests.question
    setUp = GraphPipelineTests.setUp
    call = GraphPipelineTests.call
    new_graph = GraphPipelineTests.new_graph
    events = GraphPipelineTests.events
    replay = GraphPipelineTests.replay
    def pending(self):
        seed_department_lead()
        path = self.new_graph()
        self.raw = '{"segments":[]}'
        with patch.dict(os.environ, {"RAG_LOW_CONFIDENCE_ACTION": "handoff"}):
            response = self.events(path + "/stream", json={"content": self.question})
        decision = response["interrupted"]
        self.assertEqual(decision["kind"], "handoff")
        self.assertEqual(decision["assignee_id"], 6)
        self.assertTrue(decision["reason_codes"])
        self.assertNotIn("done", response)
        return path, decision["id"], decision["ticket_id"]

    def accept(self, ticket):
        decision = self.call("GET", f"/api/admin/review-tickets/{ticket}/decision", user=6).json()
        self.call("PATCH", f"/api/admin/review-tickets/{ticket}", user=6, status=204,
                  json={"action": "accept", "revision": decision["revision"]})
        return decision["revision"] + 1

    def test_handoff_answer_same_id_and_employee_return_close(self):
        path, answer, ticket = self.pending()
        with db.connect() as c:
            event = dict(c.execute("SELECT * FROM confidence_events WHERE message_id=?", (answer,)).fetchone())
            self.assertEqual(event["state"], "scored")
            self.assertEqual(c.execute("SELECT status FROM messages WHERE id=?", (answer,)).fetchone()[0], "interrupted")
            # Startup recovery preserves this deliberate interruption and scored event.
            c.execute("UPDATE messages SET status='failed' WHERE status='streaming'")
            main.confidence_store.interrupt_pending(c)
        self.call("GET", f"/api/admin/review-tickets/{ticket}/decision", user=2, status=403)
        self.call("POST", path + f"/{answer}/resume", status=409)
        revision = self.accept(ticket)
        payload = {"ticket_id": ticket, "result": "负责人确认，按现行备份流程执行。", "revision": revision}
        self.call("POST", f"/api/admin/review-tickets/{ticket}/graph/resume", user=1, status=403, json=payload)
        queue = self.call("GET", "/api/admin/review-tickets", user=6).json()["items"]
        self.assertTrue(next(row for row in queue if row["id"] == ticket)["graph_pending"])
        self.call("PATCH", f"/api/admin/review-tickets/{ticket}", user=6, status=409,
                  json={"action": "resolve", "revision": revision, "result": payload["result"]})
        result = self.events_as_lead(ticket, payload)
        self.assertEqual(result["done"]["id"], answer)
        self.assertEqual(result["done"]["content"], payload["result"])
        self.assertEqual(result["done"]["citation_status"], "handoff_answered")
        self.assertEqual(self.events_as_lead(ticket, payload)["done"], result["done"])
        room = path.split("/")[3]
        history = self.call("GET", f"/api/conversations/{room}/messages").json()
        self.assertEqual(history[-1]["content"], payload["result"])
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM review_tickets WHERE answer_message_id=?", (answer,)).fetchone()[0], 1)
            after = dict(c.execute("SELECT * FROM confidence_events WHERE message_id=?", (answer,)).fetchone())
            self.assertEqual(event, after)
        returned = self.call("PATCH", f"/api/review-tickets/{ticket}",
                             json={"action": "return", "revision": revision + 1, "note": "请补充说明"}).json()
        self.assertEqual(returned["status"], "in_progress")
        self.call("PATCH", f"/api/admin/review-tickets/{ticket}", user=6, status=204,
                  json={"action": "resolve", "revision": returned["revision"], "result": "补充说明"})
        closed = self.call("PATCH", f"/api/review-tickets/{ticket}",
                           json={"action": "close", "revision": returned["revision"] + 1}).json()
        self.assertEqual(closed["status"], "closed")

    def events_as_lead(self, ticket, payload):
        response = self.call("POST", f"/api/admin/review-tickets/{ticket}/graph/resume", user=6, json=payload)
        return {item.splitlines()[0][7:]: json.loads(item.split("\ndata: ", 1)[1])
                for item in response.text.strip().split("\n\n")}

    def test_handoff_commit_gap_and_validation_rollback(self):
        _, answer, ticket = self.pending()
        revision = self.accept(ticket)
        payload = {"ticket_id": ticket, "result": "已核实", "revision": revision,
                   "segments": [{"citations": [999], "span": 1}]}
        self.assertIn("error", self.events_as_lead(ticket, payload))
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM review_tickets WHERE id=?", (ticket,)).fetchone()[0], "in_progress")
        payload.pop("segments")
        self.assertEqual(self.events_as_lead(ticket, payload)["done"]["id"], answer)
        self.call("PATCH", f"/api/review-tickets/{ticket}", json={"action":"close","revision":revision+1})
        # A second turn exercises the SQL-commit/checkpoint gap.
        _, answer, ticket = self.pending()
        revision = self.accept(ticket)
        payload = {"ticket_id": ticket, "result": "处理完成", "revision": revision}
        publish = main.graph_handoff.publish
        def fail_after_commit(*args, **kwargs):
            publish(*args, **kwargs)
            raise RuntimeError("checkpoint gap")
        with patch.object(main.graph_handoff, "publish", side_effect=fail_after_commit):
            self.assertIn("error", self.events_as_lead(ticket, payload))
        self.assertEqual(self.events_as_lead(ticket, payload)["done"]["id"], answer)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM audit_events WHERE target=? AND action='提交人工工单处理结果'",
                                      (ticket,)).fetchone()[0], 1)


    def test_handoff_evidence_and_live_assignee(self):
        _, answer, ticket = self.pending()
        revision = self.accept(ticket)
        payload = {"ticket_id": ticket, "result": "参考已核验原文", "revision": revision,
                   "segments": [{"citations": [1], "span": 1}]}
        with db.connect() as c:
            c.execute("INSERT INTO users(id,username,password_hash,role) VALUES(4,'other-admin','unused','admin')")
        self.call("POST", f"/api/admin/review-tickets/{ticket}/graph/resume", user=4, status=404, json=payload)
        with db.connect() as c:
            c.execute("UPDATE users SET active=0 WHERE id=6")
        self.call("POST", f"/api/admin/review-tickets/{ticket}/graph/resume", user=6, status=401, json=payload)
        with db.connect() as c:
            c.execute("UPDATE users SET active=1 WHERE id=6")
        result = self.events_as_lead(ticket, payload)["done"]
        self.assertTrue(result["citations"])
        self.assertIn(self.quote, result["content"])
        self.assertEqual(result["citation_status"], "handoff_answered")
