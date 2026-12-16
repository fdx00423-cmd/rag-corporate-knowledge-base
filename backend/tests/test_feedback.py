import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

import access
import citations
import db
import rag
from vector_test_support import FixtureStore
import feedback
import main
import sources


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        self.secret = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {
            "KB_CONFIDENCE_V2_ENABLED": "false", "KB_TEMPORAL_PUBLICATION_GUARD_ENABLED": "false",
            "JWT_SECRET": self.secret, "KB_FEEDBACK_ENABLED": "true", "KB_GAPS_ENABLED": "true",
        }))
        db.init()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.quote = "设备借用期限为 14 天。"
        with db.connect() as conn:
            conn.executemany("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
                             [(1, "owner", "unused", "user"), (2, "other", "unused", "user"),
                              (3, "reviewer", "unused", "admin")])
            conn.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','测试','','public')")
            conn.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
            conn.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(1,'room','user','设备借用期限是多久？')")
            conn.execute("""
                INSERT INTO messages(id,conversation_id,role,content,citation_status)
                VALUES(2,'room','assistant','资料不足','withheld')
            """)
            for name, classification in [("public", "shared"), ("private", "restricted")]:
                conn.execute("""
                    INSERT INTO documents(id,kb_id,filename,content,status,classification,source_indexed)
                    VALUES(?,'kb',?,?,'ready',?,1)
                """, (name, name + ".txt", self.quote.encode(), classification))
                locator = {"kind": "paragraph", "paragraph_no": 1, "start": 0, "end": len(self.quote)}
                conn.execute("""
                    INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest,indexed_at)
                    VALUES(?,?,1,?,?,?,'2026-01-01T00:00:00.000Z')
                """, (name, name, json.dumps(locator), self.quote, sources.digest(self.quote)))
        self.path = "/api/conversations/room/messages/2"

    def call(self, method, path, user=1, status=200, **kwargs):
        token = jwt.encode({"sub": str(user), "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                           self.secret, algorithm="HS256")
        result = self.client.request(method, path, headers={"Authorization": "Bearer " + token}, **kwargs)
        self.assertEqual(result.status_code, status, result.text)
        return result

    def ref(self, name="public"):
        return {"document_id": name, "chunk_id": name, "version": 1}

    def correction(self, text=None):
        return self.call("PUT", self.path + "/correction",
                         json={"answer": text or self.quote, "citations": [self.ref()]}).json()

    def test_feedback_metrics_count_unique_users_and_current_reactions(self):
        self.call("GET", "/api/admin/feedback/metrics", status=403)
        self.call("PUT", self.path + "/feedback", status=200, json={"reaction": "up"})
        summary = self.call("GET", "/api/admin/feedback/metrics", user=3).json()
        self.assertEqual(summary, {"answers": 1, "users": 1, "voting_users": 1, "helped_users": 1,
                                   "up": 1, "down": 0, "positive_rate": 1.0})
        self.call("PUT", self.path + "/feedback", status=200, json={"reaction": "down"})
        summary = self.call("GET", "/api/admin/feedback/metrics", user=3).json()
        self.assertEqual((summary["helped_users"], summary["up"], summary["down"], summary["positive_rate"]), (1, 0, 1, 0.0))
        self.call("PUT", self.path + "/feedback", json={"reaction": "none"})
        summary = self.call("GET", "/api/admin/feedback/metrics", user=3).json()
        self.assertEqual(summary, {"answers": 1, "users": 1, "voting_users": 0, "helped_users": 1,
                                   "up": 0, "down": 0, "positive_rate": None})

    def test_question_history_scope_and_explicit_continuation(self):
        import confidence
        import question_memory

        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
            conn.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('other-kb','Other','','public')")
            conn.executemany("INSERT INTO conversations(id,user_id,kb_id) VALUES(?,?,?)", [
                ("fresh", 1, "kb"), ("other-user", 2, "kb"), ("other-scope", 1, "other-kb"),
            ])
            conn.executemany("INSERT INTO messages(conversation_id,role,content,question_department) VALUES(?,'user',?,?)", [
                ("room", "报销需要哪些材料？", "财务部"), ("room", "同事离职权限如何回收？", "运维部"),
                ("other-user", "其它员工的问题", None), ("other-scope", "其它知识库的问题", "财务部"),
            ])
        items = self.call("GET", "/api/kbs/kb/question-history").json()
        self.assertEqual([item["content"] for item in items], ["报销需要哪些材料？"])
        self.assertEqual(self.call("GET", "/api/kbs/kb/question-history", params={"q": "%"}).json(), [])
        self.assertEqual(self.call("GET", "/api/kbs/kb/question-history", user=2).json()[0]["content"], "其它员工的问题")
        _, _, recent = main.start_turn("fresh", 1, "接着上次，多久能办完？", confidence.Settings())
        self.assertEqual(question_memory.expand("接着上次，多久能办完？", recent),
                         ("报销需要哪些材料？\n继续追问：多久能办完？", True))
        with db.connect() as conn:
            conn.execute("UPDATE messages SET status='done' WHERE conversation_id='fresh' AND role='assistant'")
            conn.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('newer',1,'kb')")
            conn.execute("""
                INSERT INTO messages(conversation_id,role,content,question_department)
                VALUES('newer','user','访客预约在哪里办理？','财务部')
            """)
        _, _, recent = main.start_turn("fresh", 1, "那它呢？", confidence.Settings())
        self.assertEqual([item["content"] for item in recent], ["报销需要哪些材料？"])

    def test_identifier_recall_rechecks_current_permissions(self):
        with db.connect() as conn:
            conn.execute("UPDATE documents SET filename='FIN-2048.txt' WHERE id='public'")
            conn.execute("UPDATE documents SET filename='FIN-2048 private.txt' WHERE id='private'")
            trace = {}
            with patch.object(rag, "search", return_value=[]):
                hits, errors = citations.retrieve(conn, "kb", access.Scope("user"), [1.0, 0.0], trace, query="FIN-2048")
            self.assertEqual([item["chunk_id"] for item in hits.values()], ["public"])
            self.assertEqual(trace["recalled"][0]["retrieval_kind"], "exact_identifier")
            self.assertEqual(errors, [])

    def test_reaction_history_and_legacy_gap_compatibility(self):
        with db.connect() as conn:
            conn.execute("UPDATE messages SET citation_status='verified' WHERE id=2")
        self.call("PUT", self.path + "/feedback", user=2, status=404, json={"reaction": "down"})
        for action in ("up", "down", "down", "none"):
            self.call("PUT", self.path + "/feedback", status=200, json={"reaction": action})
        revisions = self.call("GET", "/api/admin/feedback", user=3).json()["items"]
        self.assertEqual([item["payload"]["reaction"] for item in revisions], ["none", "down", "up"])
        self.assertEqual([item["version"] for item in revisions], [3, 2, 1])
        self.assertEqual(self.call("POST", "/api/admin/knowledge-gaps/refresh", user=3).json()["occurrences"], 0)
        self.call("PUT", self.path + "/feedback", status=200, json={"downvoted": True})
        self.assertEqual(self.call("POST", "/api/admin/knowledge-gaps/refresh", user=3).json()["occurrences"], 1)
        self.assertEqual(len(self.call("GET", "/api/admin/badcases", user=3).json()["items"]), 1)

    def test_correction_revisions_and_acl(self):
        result = self.call("GET", self.path + "/correction-sources").json()
        self.assertEqual([row["chunk_id"] for row in result], ["public"])
        self.call("PUT", self.path + "/correction", status=422,
                  json={"answer": self.quote, "citations": [self.ref("private")]})
        self.assertEqual(self.correction()["version"], 1)
        self.assertEqual(self.correction()["version"], 1)
        self.assertEqual(self.correction("请以 14 天为准。")["version"], 2)
        self.assertEqual(self.call("GET", self.path + "/correction").json()["version"], 2)
        self.call("GET", "/api/admin/feedback", status=403)

    def test_correction_replacement_preserves_text_and_valid_refs_after_version_change(self):
        with db.connect() as conn:
            conn.execute("INSERT INTO documents(id,kb_id,filename,content,status,source_indexed) "
                         "SELECT 'unchanged',kb_id,'附录.txt',content,status,source_indexed FROM documents WHERE id='public'")
            conn.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) "
                         "SELECT 'other-ref','unchanged',version,locator,excerpt,digest FROM document_chunks WHERE chunk_id='public'")
        path = self.path + "/correction"
        answer = "我补充的说明，等待核对。"
        second = dict(document_id="unchanged", chunk_id="other-ref", version=1)
        self.call("PUT", path, json=dict(answer=answer, citations=[self.ref(), second]))
        new = "设备借用期限为 21 天。"
        with db.connect() as conn:
            conn.execute("UPDATE documents SET content=?, version=2 WHERE id='public'", (new.encode(),))
            conn.execute("UPDATE document_chunks SET chunk_id='new',version=2,excerpt=?,digest=? WHERE chunk_id='public'",
                         (new, sources.digest(new)))
        proposal = self.call("GET", path).json()
        self.assertEqual((proposal["answer"], proposal["version"], proposal["unavailable"]), (answer, 1, True))
        self.assertEqual([r["chunk_id"] for r in proposal["citations"]], ["other-ref"])
        replacement, = proposal["replacements"]
        self.assertEqual((replacement["chunk_id"], replacement["version"], replacement["excerpt"]), ("new", 2, new))
        self.call("GET", path, user=2, status=404)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='public'")
        denied = self.call("GET", path).json()
        self.assertEqual((denied["answer"], denied["replacements"]), ("", []))
        self.call("PUT", path, status=422, json=dict(answer=answer, citations=[dict(document_id="public",chunk_id="new",version=2)]))
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='shared' WHERE id='public'")
        self.call("PUT", path, json=dict(answer=answer, citations=[second,dict(document_id="public",chunk_id="new",version=2)]))
        self.assertFalse(self.call("GET", path).json()["unavailable"])

    def test_original_answer_with_stale_or_legacy_citation_can_open_correction(self):
        path = self.path + "/correction"
        with db.connect() as conn:
            ref = sources.public_citation(citations.chunk(conn, "public"), 1)
            legacy = {key: ref[key] for key in ("document_id", "number", "location", "excerpt")}
            conn.execute("UPDATE messages SET citations=?,citation_status='verified' WHERE id=2",
                         (json.dumps([legacy]),))
        self.assertIsNone(self.call("GET", path).json())
        with db.connect() as conn:
            conn.execute("UPDATE messages SET citations=? WHERE id=2", (json.dumps([ref]),))
            new = "设备借用期限为 21 天。"
            conn.execute("UPDATE documents SET content=?,version=2 WHERE id='public'", (new.encode(),))
            conn.execute("UPDATE document_chunks SET chunk_id='edition2',version=2,excerpt=?,digest=? WHERE chunk_id='public'",
                         (new, sources.digest(new)))
        opened = self.call("GET", path).json()
        self.assertIsNone(opened["answer"])
        self.assertIsNone(opened["version"])
        self.assertEqual([(r["chunk_id"], r["excerpt"]) for r in opened["replacements"]], [("edition2", new)])
        self.assertFalse(opened["citations"])
        self.call("PUT", path, json={"answer": new, "citations": [{"document_id": "public", "chunk_id": "edition2", "version": 2}]})
        self.assertEqual(self.call("GET", path).json()["answer"], new)

    def test_review_queue_counts_and_filters_before_pagination(self):
        base = "/api/admin/badcases"
        with db.connect() as conn:
            for message, state, cause in [(2, "pending", None), (3, "ignored", "citation_error"),
                                          (4, "attributed", "knowledge_missing"), (5, "in_evaluation", "generation_error")]:
                if message != 2:
                    conn.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(?,'room','assistant','答')", (message,))
                conn.execute("INSERT INTO badcases(id,conversation_id,answer_message_id,status,cause) VALUES(?,'room',?,?,?)",
                             (str(message), message, state, cause))
                if message in (2, 3, 4):
                    conn.execute("""
                        INSERT INTO citation_checks(conversation_id,message_id,number,result,reason)
                        VALUES('room',?,1,'rejected','unknown_reference')
                    """, (message,))

        def listing(**params):
            return self.call("GET", base, user=3, params=params).json()

        full = listing()
        self.assertEqual(full["total"], 4)
        self.assertEqual(full["status_counts"], {"pending": 1, "ignored": 1, "attributed": 1, "in_evaluation": 1})
        self.assertEqual((full["suggested"]["citation_error"], full["suggested"]["unconfirmed"]), (3, 1))
        self.assertEqual((full["confirmed"]["unconfirmed"], full["confirmed"]["citation_error"],
                          full["confirmed"]["knowledge_missing"], full["confirmed"]["generation_error"]), (1, 0, 1, 1))
        pages = [listing(suggested_cause="citation_error", offset=i, limit=1) for i in range(3)]
        self.assertTrue(all(page["total"] == 3 for page in pages))
        self.assertEqual({page["items"][0]["id"] for page in pages}, {"2", "3", "4"})
        self.assertEqual(listing(status="pending", cause="unconfirmed", suggested_cause="citation_error")["total"], 1)
        self.assertEqual(listing(cause="citation_error")["total"], 0)
        self.assertEqual(listing(status="ignored", cause="unconfirmed")["total"], 0)
        self.assertEqual(listing(suggested_cause="unconfirmed")["items"][0]["id"], "5")
        self.call("GET", base, user=3, params={"suggested_cause": "invalid"}, status=422)
        self.assertIsNone(self.call("GET", base + "/3", user=3).json()["cause"])
        self.call("PATCH", base + "/2", user=3, status=204, json={"status": "ignored", "cause": "citation_error"})
        with db.connect() as conn:
            self.assertIsNone(conn.execute("SELECT cause FROM badcases WHERE id='2'").fetchone()[0])
        self.assertEqual(listing()["status_counts"]["pending"], 0)

    def test_attribution_requires_evidence(self):
        ref = self.ref()
        self.assertIsNone(feedback.suggestion(None, [ref], [], ["missing_evidence"], False)["cause"])
        trace = {"retrieved": True, "recalled": []}
        self.assertEqual(feedback.suggestion(trace, [ref], [], [], True)["cause"], "retrieval_miss")
        entry = {"chunk_id": "public", "filter": None, "rerank_rank": 8, "in_model": False}
        trace["recalled"] = [entry]
        self.assertEqual(feedback.suggestion(trace, [ref], [], [], True)["cause"], "rerank_miss")
        entry["in_model"] = True
        self.assertEqual(feedback.suggestion(trace, [ref], [], [], True)["cause"], "generation_error")
        self.assertEqual(feedback.suggestion(trace, [ref], [{"number": 1, "reason": "forbidden"}], [], True)["cause"],
                         "citation_error")

    def test_repromote_cannot_activate_a_superseded_sample(self):
        self.correction()
        case_id = self.call("GET", "/api/admin/badcases", user=3).json()["items"][0]["id"]
        base = "/api/admin/badcases/" + case_id
        review = {"status": "attributed", "cause": "question_unclear"}
        sample = {"expected_action": "clarify", "correction_version": 1, "question": "设备借用"}
        for question in ("设备借用", "设备借用的期限"):
            self.call("PATCH", base, user=3, status=204, json=review)
            self.call("POST", base + "/evaluation", user=3, json={**sample, "question": question})
        self.call("PATCH", base, user=3, status=204, json=review)
        self.call("POST", base + "/evaluation", user=3, status=409, json=sample)
        self.assertEqual(self.call("GET", base, user=3).json()["status"], "attributed")

    def test_evaluation_versions_and_stale_source(self):
        self.correction()
        case = self.call("GET", "/api/admin/badcases", user=3).json()["items"][0]
        base = "/api/admin/badcases/" + case["id"]
        self.call("PATCH", base, user=3, status=204, json={
            "status": "attributed", "cause": "generation_error", "tags": ["设备"], "note": "人工确认",
        })
        distribution = self.call("GET", "/api/admin/badcases?cause=generation_error", user=3).json()["confirmed"]
        self.assertEqual(distribution["generation_error"], 1)
        params = {"question": "设备可以借多久？", "expected_action": "answer",
                  "expected_answer": self.quote, "correction_version": 1}
        first = self.call("POST", base + "/evaluation", user=3, json=params).json()
        self.assertEqual(self.call("POST", base + "/evaluation", user=3, json=params).json(), first)
        self.call("PATCH", base, user=3, status=204, json={
            "status": "attributed", "cause": "generation_error", "note": "更新复核备注",
        })
        self.assertEqual(self.call("POST", base + "/evaluation", user=3, json=params).json(), first)
        self.assertEqual(self.call("GET", base, user=3).json()["status"], "in_evaluation")
        self.assertEqual(len(self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"]), 1)
        self.correction("14 天。")
        self.call("POST", base + "/evaluation", user=3, status=409, json=params)
        listing = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"]
        self.assertEqual(listing[0]["expected_answer"], self.quote)
        self.assertEqual(listing[0]["status"], "needs_review")
        self.call("POST", f"/api/admin/evaluation-set/{first['id']}/run", user=3, status=409)
        case = self.call("GET", base, user=3).json()
        self.assertEqual(case["correction_change"]["previous_answer"], self.quote)
        current = self.call("POST", base + "/evaluation", user=3, json={
            **params, "correction_version": 2, "review": {"status": "attributed", "cause": "generation_error",
            "expected_updated_at": case["updated_at"], "citations": [self.ref()]},
        }).json()
        self.assertEqual(current["version"], 2)
        with db.connect() as conn:
            public = citations.chunk(conn, "public")
            candidate = {**sources.public_citation(public, 1), "distance": 0.04,
                         "choices": {1: {"text": self.quote, "start": 0, "end": len(self.quote)}}}
        run = f"/api/admin/evaluation-set/{current['id']}/run"
        self.call("POST", run, status=403)
        with (patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "false"}),
              patch.object(rag, "embeddings", return_value=SimpleNamespace(embed_query=lambda _: [1.0])),
              patch.object(main, "retrieve", return_value=({1: candidate}, [])),
              patch.object(rag, "vector_store", return_value=FixtureStore(SimpleNamespace(
                  get=lambda **_: {"ids": ["public"], "documents": [self.quote]}))),
              patch.object(rag, "chat_model") as model):
            model.return_value.bind.return_value.invoke.return_value = SimpleNamespace(text='{"segments":[{"citations":[1],"span":1}]}')
            evaluated = self.call("POST", run, user=3).json()
        self.assertEqual(evaluated["model_input"], [{"role": "user" if role == "human" else role, "content": content} for role, content in model.return_value.bind.return_value.invoke.call_args.args[0]])
        self.assertEqual(evaluated["input_sources"][0]["chunk_id"], "public")
        self.assertEqual((evaluated["actual_action"], evaluated["cited_count"], evaluated["text_match"]), ("answer", 1, True))
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='public'")
        listing = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"]
        self.assertEqual(listing[0]["status"], "needs_review")
        self.assertEqual(listing[0]["citations"], [])
        self.call("POST", run, user=3, status=409)

    def test_confirmed_knowledge_missing_can_be_a_refusal_sample(self):
        self.call("PUT", self.path + "/feedback", status=200, json={"reaction": "down"})
        case = self.call("GET", "/api/admin/badcases", user=3).json()["items"][0]
        base = "/api/admin/badcases/" + case["id"]
        data = {"status": "attributed", "cause": "knowledge_missing"}
        self.call("PATCH", base, user=3, status=422, json=data)
        self.call("PATCH", base, user=3, status=204, json={**data, "note": "已检查可用资料"})
        self.call("PUT", self.path + "/feedback", status=200, json={"reaction": "none"})
        self.call("POST", "/api/admin/knowledge-gaps/refresh", user=3)
        with db.connect() as conn:
            conn.execute("INSERT INTO users(id,username,password_hash,role,department,department_admin) "
                         "VALUES(4,'office','unused','user','行政部',1)")
        gap, = self.call("GET", "/api/admin/knowledge-gaps", user=4).json()["items"]
        self.assertEqual(gap["sources"], {"reviewed_gap": 1, "refused": 1})
        self.call("POST", base + "/evaluation", user=3, json={
            "question": "设备借用期限？", "expected_action": "refuse",
        })
        sample = self.call("GET", "/api/admin/evaluation-set", user=3).json()["items"][0]
        self.assertEqual((sample["expected_action"], sample["cause"], sample["citations"]),
                         ("refuse", "knowledge_missing", []))

    def test_handoff_can_be_saved_and_matched_by_evaluation(self):
        kb = self.call("POST", "/api/kbs", user=3, status=201, json={"name": "没有资料的知识库", "visibility": "public"}).json()["id"]
        room = self.call("POST", "/api/conversations", status=201, json={"kb_id": kb}).json()["id"]
        question = "设备借用期限？"
        with patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "handoff"}):
            self.call("POST", f"/api/conversations/{room}/stream", json={"content": question})
            cases = self.call("GET", "/api/admin/badcases", user=3).json()["items"]
            case = next(item for item in cases if item["conversation_id"] == room)
            base = "/api/admin/badcases/" + case["id"]
            self.call("PATCH", base, user=3, status=204, json={"status": "attributed", "cause": "question_unclear"})
            sample = self.call("POST", base + "/evaluation", user=3, json={
                "question": question, "expected_action": "handoff",
            }).json()
            result = self.call("POST", f'/api/admin/evaluation-set/{sample["id"]}/run', user=3).json()
        self.assertEqual((result["expected_action"], result["actual_action"], result["action_match"]),
                         ("handoff", "handoff", True))
