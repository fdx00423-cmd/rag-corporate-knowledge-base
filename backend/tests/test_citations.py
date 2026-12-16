import io
import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
from fastapi.testclient import TestClient
from openpyxl import Workbook

import citations
import db
import main
import rag
from vector_test_support import FixtureStore
import sources


class CitationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        self.secret = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET": self.secret, "RAG_CONFIDENCE_ENABLED": "false",
                                                "KB_CONFIDENCE_V2_ENABLED": "false", "KB_TEMPORAL_PUBLICATION_GUARD_ENABLED": "false"}))
        db.init()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.index = {}
        self.storage = Mock()
        self.enterContext(patch.object(rag, "vector_store", return_value=FixtureStore(self.storage)))
        self.storage.get.side_effect = self.get_vectors
        with db.connect() as connection:
            connection.executemany("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
                                   [(1, "member", "unused", "user"), (2, "admin", "unused", "admin")])
            connection.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','Test','','public')")
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',1,'kb')")
        self.quote = "备份保留 30 天。"
        self.source = self.add_document("manual.txt", self.quote.encode())

    def auth(self, user_id=1):
        token = jwt.encode({
            "sub": str(user_id), "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        }, self.secret, algorithm="HS256")
        return {"Authorization": f"Bearer {token}"}

    def get_vectors(self, ids, include):
        found = [item for item in ids if item in self.index]
        return {"ids": found, "documents": [self.index[item] for item in found]}

    def add_document(self, filename, content, classification="shared", section=None, excerpt=None, start=0):
        section = section or next(sources.sections(filename, content))
        excerpt = section.text if excerpt is None else excerpt
        locator = sources.chunk_location(section, start, start + len(excerpt))
        doc_id, chunk_id = secrets.token_hex(8), secrets.token_hex(8)
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,content,status,classification,source_indexed)
                VALUES(?,'kb',?,?,'ready',?,1)
            """, (doc_id, filename, content, classification))
            connection.execute("""
                INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                VALUES(?,?,1,?,?,?)
            """, (chunk_id, doc_id, json.dumps(locator), excerpt, sources.digest(excerpt)))
            self.index[chunk_id] = excerpt
            row = citations.chunk(connection, chunk_id)
            original = sources.source_context(filename, content, locator, excerpt)
            return {**sources.public_citation(row, 1), "choices": sources.quote_choices(excerpt, original), "distance": 0.05}

    def run_stream(self, payload, candidate=None, role_changed=False, question=None):
        candidate = candidate or self.source

        async def generate(*args, **kwargs):
            if role_changed:
                with db.connect() as connection:
                    connection.execute("UPDATE documents SET classification='restricted' WHERE id=?",
                                       (candidate["document_id"],))
            yield SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))

        with (patch.object(main, "has_ready_docs", return_value=True),
              patch.object(main, "retrieve", return_value=({1: candidate}, [])),
              patch.object(rag, "embeddings") as embeddings,
              patch.object(rag, "chat_model") as chat):
            async def embed(_query):
                return [1.0]
            embeddings.return_value.aembed_query.side_effect = embed
            chat.return_value.bind.return_value.astream.side_effect = generate
            response = self.client.post("/api/conversations/room/stream", headers=self.auth(), json={"content": question or "保留几天？"})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("event: delta", response.text)
        parts = response.text.split("\n\n")
        final = next(item for item in parts if item.startswith("event: done\n"))
        answer = json.loads(final.split("\ndata: ", 1)[1])
        with db.connect() as connection:
            checks = db.rows(connection.execute("SELECT result,reason,chunk_id FROM citation_checks ORDER BY id"))
        return answer, checks, response.text

    def test_existing_citation_and_history(self):
        answer, checks, _ = self.run_stream({"segments": [{"text": self.quote, "citations": [1]}]})
        self.assertEqual(answer["content"], self.quote + " [1]")
        self.assertEqual(answer["citation_status"], "verified")
        self.assertEqual(answer["citations"][0]["chunk_id"], self.source["chunk_id"])
        self.assertEqual(checks, [{"result": "passed", "reason": None, "chunk_id": self.source["chunk_id"]}])
        base = "/api/conversations/room/messages"
        response = self.client.get(f'{base}/{answer["id"]}/citations/1', headers=self.auth())
        self.assertEqual(response.json()["match"], self.quote)
        self.assertEqual(self.client.get(base, headers=self.auth()).json()[-1]["citations"], answer["citations"])
        with db.connect() as connection:
            connection.execute("UPDATE documents SET classification='restricted' WHERE id=?",
                               (self.source["document_id"],))
        hidden = self.client.get(base, headers=self.auth()).json()[-1]
        self.assertEqual(hidden["citation_status"], "unavailable")
        self.assertNotIn(self.quote, hidden["content"])
        self.assertEqual(self.client.get(f'{base}/{answer["id"]}/citations/1', headers=self.auth()).status_code, 404)

    def test_missing_reference(self):
        answer, checks, _ = self.run_stream({"segments": [{"text": self.quote}]})
        self.assertEqual(answer["citations"], [])
        self.assertEqual(checks[0]["reason"], "missing_citation")

    def test_partial_valid_segment_survives_with_rejection_audit(self):
        with patch.dict(os.environ, RAG_CONFIDENCE_ENABLED="true", KB_CACHE_ENABLED="false"):
            answer, checks, _ = self.run_stream({"segments": [
                {"citations": [1], "span": 999},
                {"citations": [1], "span": 1},
            ]})
        self.assertEqual(answer["disposition"]["type"], "answer")
        self.assertEqual(answer["content"], self.quote + " [1]")
        self.assertEqual([c["number"] for c in answer["citations"]], [1])
        self.assertEqual([(x["result"],x["reason"]) for x in checks],
                         [("rejected","content_mismatch"),("passed",None)])

    def test_all_invalid_segments_still_refuse(self):
        with patch.dict(os.environ, RAG_CONFIDENCE_ENABLED="true", KB_CACHE_ENABLED="false"):
            answer, checks, body = self.run_stream({"segments": [
                {"citations": [1], "span": 999},
                {"citations": [99], "span": 1},
            ]})
        self.assertEqual(answer["disposition"]["type"], "refuse")
        self.assertEqual(answer["citations"], [])
        self.assertNotIn(self.quote, body)
        self.assertTrue(all(x["result"]=="rejected" for x in checks))

    def test_invalid_multi_reference_segment_commits_no_orphan_citations(self):
        answer, checks, _ = self.run_stream({"segments": [
            {"text": self.quote, "citations": [1,99]},
            {"text": self.quote, "citations": [1]},
        ]})
        self.assertEqual(answer["content"], self.quote + " [1]")
        self.assertEqual(len(answer["citations"]), 1)
        self.assertIn("unknown_reference", [x["reason"] for x in checks])

    def test_deleted_chunk(self):
        self.index.clear()
        answer, checks, _ = self.run_stream({"segments": [{"text": self.quote, "citations": [1]}]})
        self.assertEqual(answer["citations"], [])
        self.assertEqual(checks[0]["reason"], "chunk_missing")

    def test_unknown_reference(self):
        answer, checks, body = self.run_stream({"segments": [{"text": self.quote, "citations": [99]}]})
        self.assertEqual(answer["citations"], [])
        self.assertEqual(checks[0]["reason"], "unknown_reference")
        self.assertNotIn(self.quote, body)

    def test_mismatched_text_does_not_reach_sse(self):
        false_quote = "备份保留 90 天。"
        answer, checks, body = self.run_stream({"segments": [{"text": false_quote, "citations": [1]}]})
        self.assertEqual(answer["citation_status"], "unverified")
        self.assertEqual(answer["citations"], [])
        self.assertEqual(checks[0]["reason"], "content_mismatch")
        self.assertNotIn(false_quote, body)

    def test_forbidden_is_filtered_and_cannot_be_published(self):
        with patch.object(rag, "search", return_value=[]) as search:
            with db.connect() as connection:
                connection.execute("UPDATE documents SET classification='restricted' WHERE id=?",
                                   (self.source["document_id"],))
                citations.retrieve(connection, "kb", "user", [1])
                self.assertEqual(search.call_args.args[1], [])
        self.assertEqual(self.client.get(self.source["preview_url"], headers=self.auth()).status_code, 404)
        self.assertEqual(self.client.get(self.source["preview_url"], headers=self.auth(2)).status_code, 200)
        with db.connect() as connection:
            connection.execute("UPDATE documents SET classification='shared' WHERE id=?",
                               (self.source["document_id"],))
        answer, checks, body = self.run_stream({"segments": [{"text": self.quote, "citations": [1]}]},
                                                role_changed=True)
        self.assertEqual(answer["citations"], [])
        self.assertEqual(checks[0]["reason"], "forbidden")
        self.assertNotIn(self.quote, body)

    def test_sheet_highlights_exact_cell(self):
        workbook = Workbook()
        workbook.active.title = "故障记录"
        workbook.active.append(["恢复时间目标", "2 小时"])
        file = io.BytesIO()
        workbook.save(file)
        candidate = self.add_document("recovery.xlsx", file.getvalue())
        answer, _, _ = self.run_stream({"segments": [{"span": 2, "citations": [1]}]}, candidate)
        self.assertEqual(answer["citations"][0]["locator"]["cell_range"], "B1")
        response = self.client.get(f'/api/conversations/room/messages/{answer["id"]}/citations/1',
                                   headers=self.auth())
        self.assertEqual([(cell["address"], cell["highlight"]) for cell in response.json()["cells"]],
                         [("A1", False), ("B1", True)])

    def test_duplicate_text_uses_stored_position(self):
        paragraph = self.quote + self.quote
        candidate = self.add_document("repeat.txt", paragraph.encode(), excerpt=self.quote, start=len(self.quote))
        answer, _, _ = self.run_stream({"segments": [{"text": self.quote, "citations": [1]}]}, candidate)
        self.assertEqual(answer["citations"][0]["locator"]["start"], len(self.quote))
        response = self.client.get(f'/api/conversations/room/messages/{answer["id"]}/citations/1',
                                   headers=self.auth())
        self.assertEqual(response.json()["before"], self.quote)
        self.assertEqual(response.json()["after"], "")


    def test_confidence_refusal_never_sends_candidate_text(self):
        fake = "备份保留 90 天。"
        with patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "refuse"}):
            answer, _, body = self.run_stream({"segments": [{"text": fake, "citations": [1]}]})
        self.assertEqual(answer["confidence"]["level"], "low")
        self.assertEqual(answer["disposition"]["type"], "refuse")
        self.assertTrue(answer["disposition"]["ticket"]["department_only"])
        self.assertEqual(answer["citations"], [])
        self.assertNotIn(fake, body)
        history = self.client.get("/api/conversations/room/messages", headers=self.auth()).json()[-1]
        self.assertNotIn(fake, history["content"])
        self.assertEqual(history["confidence"], answer["confidence"])

    def test_confidence_clarification(self):
        with patch.dict(os.environ, {"RAG_CONFIDENCE_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "clarify"}):
            answer, _, body = self.run_stream({"segments": []}, question="那这个呢？")
        self.assertEqual(answer["confidence"]["level"], "low")
        self.assertEqual(answer["disposition"]["type"], "clarify")
        self.assertEqual(answer["content"], answer["disposition"]["clarification"])
        self.assertEqual(answer["citations"], [])
        self.assertNotIn(self.quote, body)

    def test_manual_finance_handoff_is_scoped_and_returns_to_named_handler(self):
        with db.connect() as connection:
            connection.executemany("""
                INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(?,?,'unused','user',?,1)
            """, [(3, "finance_admin", "财务部"), (4, "ops_admin", "运维部"), (5, "finance_backup", "财务部")])
            connection.execute("UPDATE users SET department='财务部' WHERE id=1")
            connection.execute("INSERT INTO messages(conversation_id,role,content) VALUES('room','user','服务器网络故障找谁？')")
            answer_id = connection.execute("""
                INSERT INTO messages(conversation_id,role,content,citation_status)
                VALUES('room','assistant','暂无资料','no_evidence')
            """).lastrowid
        base = "/api/admin/review-tickets"
        request = f"/api/conversations/room/messages/{answer_id}/review-ticket"
        response = self.client.post(request, headers=self.auth())
        self.assertEqual(response.status_code, 201, response.text)
        ticket = response.json()
        self.assertEqual((ticket["department"], ticket["assignee"], ticket["handler"], ticket["status"]),
                         ("财务部", "finance_admin", None, "pending"))
        self.assertEqual(self.client.post(request, headers=self.auth()).json()["id"], ticket["id"])
        self.assertEqual(self.client.post(request, headers=self.auth(3)).status_code, 404)
        self.assertEqual(self.client.get(base, headers=self.auth(4), params={"department": "财务部"}).json()["items"], [])
        finance = self.client.get(base, headers=self.auth(3), params={"department": "运维部"}).json()["items"]
        self.assertEqual([(item["id"], item["can_work"]) for item in finance], [(ticket["id"], 1)])
        staff_path = f"{base}/{ticket['id']}"
        own_path = f"/api/review-tickets/{ticket['id']}"

        def staff(user, action, revision, **values):
            return self.client.patch(staff_path, headers=self.auth(user), json={"action": action, "revision": revision, **values})

        def owner(action, revision, **values):
            return self.client.patch(own_path, headers=self.auth(), json={"action": action, "revision": revision, **values})

        self.assertEqual(staff(4, "accept", 0).status_code, 404)
        self.assertEqual(staff(5, "accept", 0).status_code, 403)
        self.assertEqual(staff(2, "accept", 0).status_code, 404)
        self.assertEqual(staff(3, "resolve", 0, result=" ").status_code, 422)
        self.assertEqual(staff(3, "accept", 0).status_code, 204)
        self.assertEqual(staff(2, "assign", 1, department="财务部").status_code, 404)
        accepted = self.client.get(own_path, headers=self.auth()).json()
        self.assertEqual((accepted["status"], accepted["handler"], accepted["revision"]), ("in_progress", "finance_admin", 1))
        self.assertEqual(staff(3, "resolve", 0, result="过期提交").status_code, 409)
        self.assertEqual(staff(3, "resolve", 1, result=" ").status_code, 422)
        self.assertEqual(staff(3, "resolve", 1, result="请在财务系统提交服务单").status_code, 204)
        self.assertEqual(owner("return", 2, note="没有找到提交入口").json()["status"], "in_progress")
        self.assertEqual(staff(3, "resolve", 3, result="入口在财务服务 → 发票对账").status_code, 204)
        self.assertEqual(owner("close", 4).json()["status"], "closed")
        history = self.client.get("/api/conversations/room/messages", headers=self.auth()).json()[-1]
        self.assertIsNone(history.get("confidence"))
        actual = history["disposition"]["ticket"]
        self.assertEqual((actual["handler"], actual["result"], actual["status"]),
                         ("finance_admin", "入口在财务服务 → 发票对账", "closed"))
        self.assertEqual(self.client.get(own_path, headers=self.auth(3)).status_code, 404)
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM review_tickets").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM confidence_events").fetchone()[0], 0)
            actors = [row[0] for row in connection.execute("SELECT actor FROM audit_events WHERE target=? ORDER BY id", (ticket["id"],))]
            self.assertEqual(actors, ["member", "finance_admin", "finance_admin", "member", "finance_admin", "member"])

    def test_ticket_reassigned_if_handler_loses_access_before_or_after_reply(self):
        with db.connect() as connection:
            connection.executemany("""
                INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(?,?,'unused','user','财务部',1)
            """, [(3, "finance_admin"), (4, "finance_backup")])
            connection.execute("INSERT INTO messages(conversation_id,role,content) VALUES('room','user','发票对账找谁？')")
            answer_id = connection.execute("INSERT INTO messages(conversation_id,role,content) VALUES('room','assistant','暂无资料')").lastrowid

        request = f"/api/conversations/room/messages/{answer_id}/review-ticket"
        ticket = self.client.post(request, headers=self.auth()).json()
        staff_path = f"/api/admin/review-tickets/{ticket['id']}"
        own_path = f"/api/review-tickets/{ticket['id']}"
        self.assertEqual(ticket["assignee"], "finance_admin")
        self.assertEqual(self.client.patch(staff_path, headers=self.auth(3), json={"action": "accept", "revision": 0}).status_code, 204)
        moved = self.client.patch("/api/admin/users/3/department", headers=self.auth(2), json={"department": "研发部"})
        self.assertEqual(moved.status_code, 204, moved.text)
        ticket = self.client.get(own_path, headers=self.auth()).json()
        self.assertEqual((ticket["status"], ticket["department"], ticket["assignee"], ticket["handler"]),
                         ("pending", "财务部", "finance_backup", None))
        self.assertEqual(self.client.patch(staff_path, headers=self.auth(4), json={"action": "accept", "revision": ticket["revision"]}).status_code, 204)
        ticket = self.client.get(own_path, headers=self.auth()).json()
        resolved = self.client.patch(staff_path, headers=self.auth(4), json={"action": "resolve", "revision": ticket["revision"], "result": "初步处理结果"})
        self.assertEqual(resolved.status_code, 204, resolved.text)
        disabled = self.client.patch("/api/admin/users/4", headers=self.auth(2), json={"role": "department_admin", "active": False})
        self.assertEqual(disabled.status_code, 204, disabled.text)
        ticket = self.client.get(own_path, headers=self.auth()).json()
        self.assertEqual((ticket["status"], ticket["handler"], ticket["result"]), ("resolved", "finance_backup", "初步处理结果"))
        returned = self.client.patch(own_path, headers=self.auth(), json={"action": "return", "revision": ticket["revision"], "note": "还有问题"})
        self.assertEqual(returned.status_code, 200, returned.text)
        ticket = returned.json()
        self.assertEqual((ticket["status"], ticket["department"], ticket["assignee"], ticket["return_note"]),
                         ("pending", "财务部", "admin", "还有问题"))
        self.assertEqual(self.client.patch(staff_path, headers=self.auth(2), json={"action": "accept", "revision": ticket["revision"]}).status_code, 204)

    def test_unclassified_ticket_can_be_dispatched_by_global_admin(self):
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(3,'sales_admin','unused','user','销售部',1)
            """)
            connection.execute("INSERT INTO messages(conversation_id,role,content) VALUES('room','user','能帮我看一下吗？')")
            answer_id = connection.execute("INSERT INTO messages(conversation_id,role,content) VALUES('room','assistant','请补充信息')").lastrowid
        request = f"/api/conversations/room/messages/{answer_id}/review-ticket"
        ticket = self.client.post(request, headers=self.auth()).json()
        self.assertEqual((ticket["department"], ticket["assignee"]), (None, "admin"))
        admin_path = f"/api/admin/review-tickets/{ticket['id']}"
        assigned = self.client.patch(admin_path, headers=self.auth(2), json={"action": "assign", "revision": 0, "department": "销售部"})
        self.assertEqual(assigned.status_code, 204, assigned.text)
        updated = self.client.get(f"/api/review-tickets/{ticket['id']}", headers=self.auth()).json()
        self.assertEqual((updated["department"], updated["assignee"], updated["status"]), ("销售部", "sales_admin", "pending"))

    def test_handoff_creates_private_ticket_and_auditable_scores(self):
        with db.connect() as conn:
            conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                            VALUES(3,'ops_lead','unused','user','运维部',1)""")
            conn.execute("UPDATE users SET department='运维部' WHERE id=1")
        with patch.dict(os.environ, {"KB_SUBJECT_BINDING_ENABLED": "false", "KB_TEMPORAL_APPLICABILITY_ENABLED": "false",
                                     "KB_FIELD_BINDING_ENABLED": "false",
                                     "RAG_CONFIDENCE_ENABLED": "true", "RAG_LOW_CONFIDENCE_ACTION": "handoff"}):
            answer, _, _ = self.run_stream({"segments": []})
        self.assertEqual(answer["disposition"]["type"], "handoff")
        self.assertEqual(answer["citations"], [])
        ticket_id = answer["disposition"]["ticket_id"]
        own_url = f"/api/review-tickets/{ticket_id}"
        admin_url = f"/api/admin/review-tickets/{ticket_id}"
        self.assertEqual(self.client.get(own_url, headers=self.auth()).json()["status"], "pending")
        self.assertEqual(self.client.get(own_url, headers=self.auth(2)).status_code, 404)
        self.assertEqual(self.client.get("/api/admin/confidence", headers=self.auth()).status_code, 403)
        self.assertEqual(answer["disposition"]["ticket"]["assignee"], "ops_lead")
        self.assertEqual(self.client.patch(admin_url, headers=self.auth(), json={"action": "accept", "revision": 0}).status_code, 403)
        for revision, action in enumerate(("accept", "resolve")):
            response = self.client.patch(admin_url, headers=self.auth(3),
                                         json={"action": action, "revision": revision, "result": "已核实保留期限"})
            self.assertEqual(response.status_code, 204, response.text)
        result = self.client.get(own_url, headers=self.auth()).json()
        self.assertEqual((result["status"], result["handler"], result["result"]), ("resolved", "ops_lead", "已核实保留期限"))
        confirmation = self.client.patch(own_url, headers=self.auth(), json={"action": "close", "revision": result["revision"]})
        self.assertEqual(confirmation.json()["status"], "closed")
        events = self.client.get("/api/admin/confidence?level=low&disposition=handoff", headers=self.auth(2)).json()["items"]
        self.assertEqual(len(events), 1)
        self.assertEqual(set(events[0]["signals"]), {"retrieval", "rerank", "coverage", "consistency", "clarity"})
        self.assertEqual(events[0]["thresholds"]["strategy"], "handoff")
        pending = self.client.get("/api/admin/confidence?disposition=pending", headers=self.auth(2))
        self.assertEqual(pending.status_code, 200)
        self.assertEqual(pending.json()["items"], [])
        self.assertNotIn("保留几天", json.dumps(events, ensure_ascii=False))
