import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
from fastapi.testclient import TestClient

import access
import citations
import confidence
import db
import example_documents
import feedback
import main
import rag
from vector_test_support import FixtureStore
import semantic_cache
import sources


class DepartmentAccessTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET": "d" * 48, "KB_GAPS_ENABLED": "false",
                                                "KB_CACHE_ENABLED": "false", "RAG_CONFIDENCE_ENABLED": "false"}))
        db.init()
        main.app.state.cutover_mode = "legacy"
        self.addCleanup(setattr, main.app.state, "cutover_mode", "legacy")
        with db.connect() as connection:
            connection.executemany("INSERT INTO users(id,username,password_hash,role,department) VALUES(?,?,?, ?,?)", [
                (1, "admin", "unused", "admin", None), (2, "finance", "unused", "user", "财务部"),
                (3, "developer", "unused", "user", "研发部"), (4, "onboarding", "unused", "user", None),
                (5, "similar-name", "unused", "user", "财务"),
            ])
            connection.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','企业资料','','public')")
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.index = {}
        self.vectors = MagicMock()
        self.enterContext(patch.object(rag, "vector_store",
            side_effect=lambda references=(): FixtureStore(self.vectors, references)))
        self.vectors.get.side_effect = lambda ids, **_: {
            "ids": ids, "documents": [self.index[key][0] for key in ids],
            "metadatas": [self.index[key][1] for key in ids],
        }

        def query(ids, **_):
            return {"ids": [ids], "documents": [[self.index[key][0] for key in ids]],
                    "metadatas": [[self.index[key][1] for key in ids]], "distances": [[0.05] * len(ids)]}
        self.vectors.query.side_effect = query
        self.public = self.document("公共报销", None)
        self.finance = self.document("财务审核", "财务部")
        self.development = self.document("研发交付", "研发部")
        self.restricted = self.document("敏感汇总", "财务部", "restricted")

    def headers(self, user=2, version=0):
        token = jwt.encode({"sub": str(user), "ver": version,
                            "exp": datetime.now(timezone.utc) + timedelta(minutes=10)},
                           os.environ["JWT_SECRET"], algorithm="HS256")
        return {"Authorization": "Bearer " + token}

    def request(self, method, path, user=2, version=0, **kwargs):
        return self.client.request(method, path, headers=self.headers(user, version), **kwargs)

    def document(self, title, department, classification="shared"):
        filename = title + ".txt"
        content = f"{title}：报销材料需要审批记录与支付凭证。".encode()
        section = list(sources.sections(filename, content))[0]
        locator = sources.chunk_location(section, 0, len(section.text))
        doc, chunk = secrets.token_hex(8), secrets.token_hex(8)
        with db.connect() as connection:
            connection.execute("""INSERT INTO documents(id,kb_id,filename,content,status,classification,department,source_indexed)
                VALUES(?,'kb',?,?,'ready',?,?,1)""", (doc, filename, content, classification, department))
            connection.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                VALUES(?,?,1,?,?,?)""", (chunk, doc, json.dumps(locator), section.text, sources.digest(section.text)))
            row = citations.chunk(connection, chunk)
            self.index[chunk] = (section.text, {"document_id": doc, "kb_id": "kb", "version": 1})
            return sources.public_citation(row, 1)

    def test_document_lists_and_identity_obey_exact_live_department(self):
        for user, expected in ((2, {self.public["document_id"], self.finance["document_id"]}),
                               (3, {self.public["document_id"], self.development["document_id"]}),
                               (4, {self.public["document_id"]}), (5, {self.public["document_id"]})):
            response = self.request("GET", "/api/kbs/kb/documents", user)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({item["id"] for item in response.json()}, expected)
        self.assertEqual(len(self.request("GET", "/api/kbs/kb/documents", 1).json()), 4)
        self.assertEqual(self.request("GET", "/api/auth/me").json()["department"], "财务部")

    def test_document_preview_obeys_live_scope_and_reads_the_original(self):
        path = f"/api/kbs/kb/documents/{self.finance['document_id']}/preview"
        text = "财务审核\r\n\r\n正文新增的一段，尚未索引。"
        with db.connect() as connection:
            connection.execute("UPDATE documents SET content=? WHERE id=?", (text.encode("gb18030"), self.finance["document_id"]))
            connection.execute("UPDATE users SET department_admin=1 WHERE id=3")
        self.assertEqual(self.client.get(path).status_code, 401)
        for user in (1, 2):
            self.assertEqual(self.request("GET", path, user).json()["text"], text)
        for user in (3, 4):
            self.assertEqual(self.request("GET", path, user).status_code, 404)
        with db.connect() as connection:
            connection.execute("UPDATE documents SET classification='restricted' WHERE id=?", (self.finance["document_id"],))
        self.assertEqual(self.request("GET", path, 2).status_code, 404)
        self.assertEqual(self.request("GET", path, 1).status_code, 200)
        self.assertEqual(self.request("GET", path.replace("/kb/", "/other/"), 1).status_code, 404)

    def test_search_and_direct_source_cannot_reveal_other_department(self):
        results = self.request("GET", "/api/kbs/kb/search?q=报销").json()
        self.assertEqual({item["document_id"] for item in results}, {self.public["document_id"], self.finance["document_id"]})
        self.assertEqual(self.request("GET", "/api/kbs/kb/search?q=研发").json(), [])
        for citation in (self.development, self.restricted):
            self.assertEqual(self.request("GET", citation["preview_url"]).status_code, 404)
        for citation in (self.public, self.finance):
            self.assertEqual(self.request("GET", citation["preview_url"]).status_code, 200)
        self.assertEqual(self.client.get("/api/kbs/kb/search?q=报销").status_code, 401)

    def test_authorize_before_vector_query_and_reject_forged_hit(self):
        with db.connect() as connection:
            candidates, checks = citations.retrieve(connection, "kb", access.Scope("user", "财务部"), [1.0])
        ids = set(self.vectors.query.call_args.kwargs["ids"])
        self.assertEqual(ids, {self.public["chunk_id"], self.finance["chunk_id"]})
        self.assertEqual(len(candidates), 2)
        forbidden = self.development
        hit = {"chunk_id": forbidden["chunk_id"], "metadata": {"version": 1}, "distance": .01, "excerpt": forbidden["excerpt"]}
        with db.connect() as connection, patch.object(rag, "search", return_value=[hit]):
            candidates, checks = citations.retrieve(connection, "kb", access.Scope("user", "财务部"), [1.0])
        self.assertEqual(candidates, {})
        self.assertEqual(checks[0][2], "forbidden")

    def test_ordinary_user_cannot_choose_department_or_change_access(self):
        for method, path, payload in (
            ("PATCH", "/api/admin/users/2/department", {"department": "研发部"}),
            ("PATCH", f"/api/kbs/kb/documents/{self.finance['document_id']}/access", {"department": "研发部"}),
            ("POST", "/api/kbs/kb/example-documents", {}),
        ):
            self.assertEqual(self.request(method, path, json=payload).status_code, 403)

    def history_answer(self, citation):
        with db.connect() as connection:
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('room',2,'kb')")
            return connection.execute("""INSERT INTO messages(conversation_id,role,content,citations,citation_status)
                VALUES('room','assistant',?,?,'verified')""", (citation["excerpt"], json.dumps([citation]))).lastrowid

    def test_transfer_invalidates_old_login_and_hides_historical_sources(self):
        message = self.history_answer(self.finance)
        self.assertEqual(self.request("GET", "/api/conversations/room/messages").json()[0]["citation_status"], "verified")
        response = self.request("PATCH", "/api/admin/users/2/department", 1, json={"department": "研发部"})
        self.assertEqual(response.status_code, 204, response.text)  # Works with gaps feature disabled.
        self.assertEqual(self.request("GET", "/api/kbs/kb/documents").status_code, 401)
        history = self.request("GET", "/api/conversations/room/messages", version=1).json()[0]
        self.assertEqual(history["citation_status"], "unavailable")
        self.assertNotIn(self.finance["excerpt"], history["content"])
        self.assertEqual(self.request("GET", f"/api/conversations/room/messages/{message}/citations/1", version=1).status_code, 404)
        self.assertEqual(self.request("GET", self.finance["preview_url"], version=1).status_code, 404)
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM audit_events WHERE action='更新账号部门'").fetchone()[0], 1)

    def test_browser_follows_only_consecutive_department_transfers(self):
        refresh = "/api/auth/department-session"
        initial = self.request("POST", refresh).json()
        old = {"Authorization": "Bearer " + initial["token"]}
        claims = jwt.decode(initial["token"], os.environ["JWT_SECRET"], algorithms=["HS256"])
        self.assertFalse(initial["changed"])
        for department in ("运维部", "研发部"):
            self.assertEqual(self.request("PATCH", "/api/admin/users/2/department", 1,
                                          json={"department": department}).status_code, 204)
        self.assertEqual(self.client.get("/api/auth/me", headers=old).status_code, 401)
        self.assertEqual(self.request("POST", refresh).status_code, 401)
        renewed = self.client.post(refresh, headers=old).json()
        self.assertTrue(renewed["changed"])
        self.assertEqual(renewed["user"]["department"], "研发部")
        new_claims = jwt.decode(renewed["token"], os.environ["JWT_SECRET"], algorithms=["HS256"])
        self.assertEqual(new_claims["exp"], claims["exp"])
        headers = {"Authorization": "Bearer " + renewed["token"]}
        self.assertEqual(self.client.get(self.finance["preview_url"], headers=headers).status_code, 404)
        self.assertEqual(self.client.get(self.development["preview_url"], headers=headers).status_code, 200)
        self.assertEqual(self.request("POST", "/api/admin/users/2/password", 1,
                                      json={"password":"new-example-password"}).status_code, 204)
        self.assertEqual(self.client.post(refresh, headers=headers).status_code, 401)
        self.assertEqual(self.request("PATCH", "/api/admin/users/2/department", 1,
                                      json={"department":"财务部"}).status_code, 204)
        self.assertEqual(self.client.post(refresh, headers=old).status_code, 401)
        self.assertEqual(self.client.post(refresh, headers=headers).status_code, 401)

    def test_document_scope_changes_invalidate_history_and_cache(self):
        self.history_answer(self.public)
        with db.connect() as connection:
            before = semantic_cache.knowledge_revision(connection, "kb")
        response = self.request("PATCH", f"/api/kbs/kb/documents/{self.public['document_id']}/access", 1,
                                json={"classification": "shared", "department": "研发部"})
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(self.request("GET", self.public["preview_url"]).status_code, 404)
        self.assertEqual(self.request("GET", "/api/conversations/room/messages").json()[0]["citation_status"], "unavailable")
        with db.connect() as connection:
            self.assertNotEqual(before, semantic_cache.knowledge_revision(connection, "kb"))
            self.assertEqual(connection.execute("SELECT change_seq FROM knowledge_bases WHERE id='kb'").fetchone()[0], 1)

    def test_upload_and_new_employee_capture_department(self):
        options = self.request("GET", "/api/departments", 1)
        self.assertEqual(options.status_code, 200, options.text)
        self.assertTrue(set(access.DEFAULT_DEPARTMENTS).issubset(options.json()))
        self.assertEqual(self.request("GET", "/api/departments").status_code, 403)
        response = self.request("POST", "/api/admin/users", 1,
                                json={"username": "new", "password": "example-test-only-123", "department": " 研发部 "})
        self.assertEqual(response.status_code, 201, response.text)
        account_id = response.json()["id"]
        login = self.client.post("/api/auth/login", json={"username": "new", "password": "example-test-only-123"})
        self.assertEqual(login.json()["user"]["department"], "研发部")
        self.assertEqual(self.request("GET", "/api/auth/me", account_id).json()["department"], "研发部")
        for classification, department, expected in (("shared", " 研发部 ", "研发部"), ("restricted", "财务部", None)):
            uploaded = self.request("POST", "/api/kbs/kb/documents", 1,
                                    data={"classification": classification, "department": department},
                                    files={"file": ("操作手册.txt", "说明".encode(), "text/plain")})
            self.assertEqual(uploaded.status_code, 202, uploaded.text)
            with db.connect() as connection:
                row = connection.execute("SELECT department FROM documents WHERE id=?", (uploaded.json()["id"],)).fetchone()
                self.assertEqual(row["department"], expected)

    def test_batch_upload_keeps_each_files_department_and_queues_valid_files(self):
        main.app.state.cutover_mode = "new"
        response = self.request(
            "POST", "/api/kbs/kb/documents/batch", 1,
            data={
                "file_access": json.dumps([
                    {"department": " 财务部 "},
                    {"department": "人力资源部"},
                    {"department": "研发部"},
                    {"classification": "restricted", "department": "财务部"},
                    {"classification": "shared"},
                ]),
                "source_url": "https://example.test/policy",
            },
            files=[
                ("files", ("finance.txt", b"Finance policy")),
                ("files", ("empty.txt", b"")),
                ("files", ("development.md", b"Development policy")),
                ("files", ("restricted.txt", b"Restricted policy")),
                ("files", ("public.txt", b"Public policy")),
            ],
        )
        self.assertEqual(response.status_code, 202, response.text)
        finance, empty, development, restricted, public = response.json()
        self.assertEqual(empty, {"error": "文件为空"})
        expected = {
            finance["id"]: ("finance.txt", "shared", "财务部"),
            development["id"]: ("development.md", "shared", "研发部"),
            restricted["id"]: ("restricted.txt", "restricted", None),
            public["id"]: ("public.txt", "shared", None),
        }
        with db.connect() as connection:
            rows = connection.execute("SELECT * FROM documents WHERE status='queued'").fetchall()
            tasks = connection.execute("SELECT document_id FROM document_index_tasks").fetchall()
        self.assertEqual(
            {row["id"]: (row["filename"], row["classification"], row["department"]) for row in rows},
            expected,
        )
        self.assertEqual({row["source_url"] for row in rows}, {"https://example.test/policy"})
        self.assertEqual({task["document_id"] for task in tasks}, set(expected))
        for user, allowed in ((2, {finance["id"], public["id"]}), (3, {development["id"], public["id"]})):
            visible = {row["id"] for row in self.request("GET", "/api/kbs/kb/documents", user).json()}
            self.assertEqual(visible & set(expected), allowed)

    def test_batch_upload_rejects_unmatched_access_settings_and_non_admins(self):
        route = "/api/kbs/kb/documents/batch"
        files = [("files", ("first.txt", b"First")), ("files", ("second.txt", b"Second"))]
        denied = self.request("POST", route, data={"file_access": "[{}, {}]"}, files=files)
        self.assertEqual(denied.status_code, 403, denied.text)
        unmatched = self.request("POST", route, 1, data={"file_access": "[{}]"}, files=files)
        self.assertEqual(unmatched.status_code, 422, unmatched.text)
        with db.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM documents").fetchone()[0], 4)

    def test_only_admin_can_create_employee_account(self):
        path = "/api/admin/users"
        account = {"username": "new-employee", "password": "example-test-only-123", "department": "研发部"}

        unauthenticated = self.client.post(path, json=account)
        self.assertEqual(unauthenticated.status_code, 401, unauthenticated.text)
        employee = self.request("POST", path, 2, json=account)
        self.assertEqual(employee.status_code, 403, employee.text)

        admin = self.request("POST", path, 1, json=account)
        self.assertEqual(admin.status_code, 201, admin.text)
        created = self.request("GET", "/api/auth/me", admin.json()["id"]).json()
        self.assertEqual((created["username"], created["role"], created["department"]),
                         ("new-employee", "user", "研发部"))

    def test_managed_department_change_keeps_index_and_revokes_source_immediately(self):
        main.app.state.cutover_mode = "new"
        response = self.request("PATCH", f"/api/kbs/kb/documents/{self.finance['document_id']}/access", 1,
                                json={"classification": "shared", "department": "研发部"})
        self.assertEqual(response.status_code, 204, response.text)
        with db.connect() as connection:
            row = connection.execute("SELECT status,source_indexed FROM documents WHERE id=?", (self.finance["document_id"],)).fetchone()
            self.assertEqual(tuple(row), ("ready", 1))
            self.assertEqual(connection.execute("SELECT count(*) FROM document_index_tasks").fetchone()[0], 0)
        self.assertEqual(self.request("GET", self.finance["preview_url"]).status_code, 404)
        self.assertEqual(self.request("GET", self.finance["preview_url"], 3).status_code, 200)

    def test_example_import_is_complete_and_idempotent(self):
        first = self.request("POST", "/api/kbs/kb/example-documents", 1)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(first.json(), {"added": 111, "skipped": 0})
        self.assertEqual(self.request("POST", "/api/kbs/kb/example-documents", 1).json(), {"added": 0, "skipped": 111})
        records = example_documents.load()
        self.assertEqual(sum(item["department"] is None and item["classification"] == "shared" for item in records), 12)
        self.assertEqual(sum(item["classification"] == "restricted" for item in records), 3)
        for department in access.DEFAULT_DEPARTMENTS:
            self.assertEqual(sum(item["department"] == department and item["classification"] == "shared" for item in records), 12)
        self.assertEqual({item["department"] for item in records if item["department"]}, set(access.DEFAULT_DEPARTMENTS))
        self.assertTrue(all(len(list(sources.sections(item["filename"], item["content"]))) >= 6 for item in records))

    def test_multi_document_answer_uses_only_authorized_evidence(self):
        model = MagicMock()

        async def generate(prompt, **_):
            evidence = json.loads(prompt[1][1])["evidence"]
            self.assertEqual({item["document"] for item in evidence}, {self.public["filename"], self.finance["filename"]})
            yield SimpleNamespace(text=json.dumps({"segments": [{"span": item["spans"][0]["span"], "citations": [item["number"]]} for item in evidence]}))

        model.bind.return_value.astream.side_effect = generate
        embedder = MagicMock()

        async def embed(_):
            return [1.0]
        embedder.aembed_query.side_effect = embed
        room = self.request("POST", "/api/conversations", json={"kb_id": "kb"}).json()["id"]
        with patch.object(rag, "embeddings", return_value=embedder), patch.object(rag, "chat_model", return_value=model):
            response = self.request("POST", f"/api/conversations/{room}/stream", json={"content": "报销的材料和审核要求是什么？"})
        self.assertEqual(response.status_code, 200, response.text)
        done = next(part for part in response.text.split("\n\n") if part.startswith("event: done\n"))
        answer = json.loads(done.split("\ndata: ", 1)[1])
        self.assertEqual(answer["citation_status"], "verified")
        self.assertEqual({item["document_id"] for item in answer["citations"]}, {self.public["document_id"], self.finance["document_id"]})

    def test_diverse_evidence_retains_multiple_documents(self):
        candidates = {i: {"document_id": "long" if i <= 6 else f"other-{i}", "chunk_id": str(i)} for i in range(1, 13)}
        selected = confidence.select_evidence(candidates)
        self.assertEqual(len(selected), 8)
        self.assertEqual(sum(item["document_id"] == "long" for item in selected.values()), 2)

    def test_diversity_does_not_admit_unrelated_low_quality_passages(self):
        rows = {1: {"document_id": "relevant", "chunk_id": "1", "rerank": 40, "retrieval": 60},
                2: {"document_id": "unrelated", "chunk_id": "2", "rerank": 0, "retrieval": 30},
                3: {"document_id": "synonym", "chunk_id": "3", "rerank": 0, "retrieval": 85}}
        self.assertEqual({item["document_id"] for item in confidence.select_evidence(rows).values()}, {"relevant", "synonym"})
        question = "出差前如何申请，回来报销要准备哪些材料？"
        self.assertEqual(len(confidence.requested_slots(question)), 2)
        self.assertEqual(len(confidence.question_topics(question)), 2)

    def test_colloquial_multi_question_coverage_accepts_both_verified_documents(self):
        question = "出差前如何申请，回来报销要准备哪些材料？"
        rows = {1: {"document_id": "a", "chunk_id": "apply", "filename": "出差申请", "distance": .1,
                    "excerpt": "员工出差前应填写出差申请，由直属负责人审批。"},
                2: {"document_id": "b", "chunk_id": "expense", "filename": "报销材料", "distance": .1,
                    "excerpt": "报销材料包括已批准的出差申请、发票和支付凭证。"}}
        candidates = confidence.rerank(rows, question, .75)
        reports = [{"valid": True, "chunk_ids": [item["chunk_id"]], "quote": item["excerpt"]} for item in rows.values()]
        assessment = confidence.assess(question, question, False, candidates, reports, "verified", confidence.Settings())
        self.assertNotIn("incomplete_coverage", assessment["reason_codes"])
        self.assertEqual(assessment["signals"]["coverage"]["covered_slots"], 2)


if __name__ == "__main__":
    unittest.main()
