"""Reproduce the original question before approving a supplemented gap."""
import asyncio
import os
import sqlite3
import time
from threading import Event
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from anyio import fail_after

import db
import freshness
import gap_jobs
import gaps
import index_publish
import index_runtime
import main
import migrate_gap_workflow
import rag
import test_cache
from test_managed_index_publish import WritableVectors
from vector_test_support import FixtureStore


SEARCH = rag.search


class GapRevalidationTests(unittest.TestCase):
    base = "/api/admin/knowledge-gaps"
    quote = '报销材料需要发票和支付凭证。'
    question = '报销需要哪些材料？'
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask

    def counters(self):
        with db.connect() as connection:
            tables = ("messages", "citation_checks", "confidence_events", "semantic_cache_entries")
            return tuple(connection.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables) + (
                connection.execute("SELECT change_seq FROM knowledge_bases WHERE id='kb'").fetchone()[0],
            )

    def stage(self, text=None):
        self.enterContext(patch.dict(os.environ, {"KB_GAPS_ENABLED": "true", "KB_CACHE_ENABLED": "false"}))
        with db.connect() as connection:
            connection.execute("UPDATE users SET department='财务部' WHERE id=1")
            connection.execute("INSERT INTO users(id,username,password_hash,role,department,department_admin) "
                               "VALUES(4,'finance','unused','user','财务部',1)")
        # A downvoted verified answer enters the shared feedback review workflow.
        room, answer = self.ask()
        self.assertEqual(answer["disposition"]["type"], "answer")
        self.call("PUT", f"/api/conversations/{room}/messages/{answer['id']}/feedback", json={"reaction": "down"})
        if text:
            vectors = WritableVectors()
            self.enterContext(patch.object(rag, "vector_store",
                                            side_effect=lambda references=(): FixtureStore(vectors, references)))
            with db.connect() as connection:
                connection.execute("UPDATE documents SET content=? WHERE id='doc'", (text.encode(),))
                doc = dict(connection.execute("SELECT * FROM documents WHERE id='doc'").fetchone())
            rag.embeddings().embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
            rag.index_document(doc)
            hits = [dict(chunk_id=key, excerpt=excerpt, metadata=metadata, distance=distance)
                    for key, (excerpt, metadata, distance) in vectors.records.items()]
            self.enterContext(patch.object(rag, "search", return_value=hits))
        self.call("POST", self.base + "/refresh", user=3)
        gap, = self.call("GET", self.base, user=3).json()["items"]
        path = self.base + "/" + gap["id"]
        self.call("PATCH", path, user=4, status=204, json={
            "action": "submit", "revision": 0, "note": "待复验", "document_id": "doc",
        })
        return path

    def approve(self, label, path, status, *, action="approve", note="补充复验", user=3):
        started = time.perf_counter()
        response = self.call("PATCH", path, user=user, status=status,
                             json={"action": action, "revision": 1, "note": note})
        body = response.json()["detail"] if status >= 400 else ""
        print(f"{label} HTTP {status}, {(time.perf_counter() - started) * 1000:.1f} ms {body}")
        return body

    def run_jobs(self):
        gap_jobs.run(Event(), main.gap_approval_inputs, main.replay_gap_approval)

    def test_admin_answer_survives_page_close_and_waits_for_index(self):
        path = self.stage(self.quote)
        options = self.call("GET", path + "/documents", user=3).json()
        doc = options["answer_targets"][0]
        payload = {"revision": 1, "visibility": "public", "question_id": options["questions"][0]["id"],
                   "answer": "财务报销须提供发票和支付凭证。", "document_id": doc["id"], "document_version": doc["version"]}
        response = self.call("POST", path + "/answers", user=3, json=payload, status=202).json()
        self.assertTrue(response["auto_review"])
        self.run_jobs()
        self.assertEqual(self.call("GET", path, user=3).json()["auto_review"]["phase"], "indexing")
        stop = Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            main.worker(stop)
        self.run_jobs()
        self.run_jobs()
        final = self.call("GET", path, user=3).json()
        self.assertEqual((final["status"], final["resolved_by"], final["revision"]), ("resolved", "系统", 3))
        self.assertIsNone(final["auto_review"])

    def test_admin_upload_can_submit_and_finish_without_a_second_request(self):
        path = self.stage(self.quote)
        self.call("PATCH", path, user=3, status=204,
                  json={"action": "return", "revision": 1, "note": "补充原文"})
        fields = {"revision": 2, "visibility": "public", "kb_id": "kb", "auto_review": "true"}
        upload = {"file": ("材料.txt", self.quote.encode(), "text/plain")}
        doc_id = self.call("POST", path + "/documents", user=3, data=fields, files=upload, status=202).json()["id"]
        self.run_jobs()
        self.assertEqual(self.call("GET", path, user=3).json()["auto_review"]["phase"], "indexing")
        stop = Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            main.worker(stop)
        with db.connect() as conn:
            row = conn.execute("SELECT chunk_id,excerpt FROM document_chunks WHERE document_id=?", (doc_id,)).fetchone()
        hit = dict(row) | {"metadata": {"document_id": doc_id, "kb_id": "kb", "version": 1}, "distance": 0.01}
        with patch.object(rag, "search", return_value=[hit]):
            self.run_jobs()
        result = self.call("GET", path, user=3).json()
        self.assertEqual((result["status"], result["submitted_by"], result["resolved_by"]),
                         ("resolved", "admin", "系统"), result["revalidation_reason"])

    def test_admin_upload_cannot_outlive_permission(self):
        path = self.stage(self.quote)
        fields = {"revision": 1, "visibility": "public", "kb_id": "kb", "auto_review": "true"}
        upload = {"file": ("材料.txt", self.quote.encode(), "text/plain")}
        self.call("POST", path + "/documents", user=4, data=fields, files=upload, status=422)
        self.call("POST", path + "/documents", user=3, data=fields, files=upload, status=202)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=3")
        self.run_jobs()
        with db.connect() as conn:
            row = conn.execute("SELECT status,auto_review,revalidation_reason FROM knowledge_gaps WHERE id=?",
                               (path.split("/")[-1],)).fetchone()
            self.assertEqual((row["status"], row["auto_review"]), ("pending", None))
            self.assertIn("权限", row["revalidation_reason"])

    def test_admin_replay_retries_service_failure_and_stops_on_new_version(self):
        path = self.stage()
        with patch.object(rag.embeddings(), "aembed_query", AsyncMock(side_effect=ConnectionError("offline"))):
            self.approve("offline", path, 503)
        job = self.call("GET", path, user=3).json()["auto_review"]
        self.assertEqual(job["phase"], "retry")
        with db.connect() as conn:
            conn.execute("UPDATE documents SET version=version+1")
        with patch.object(gap_jobs, "time_now", return_value=job["due"]):
            self.run_jobs()
        final = self.call("GET", path, user=3).json()
        self.assertEqual((final["status"], final["auto_review"]), ("in_review", None))
        self.assertIn("版本", final["revalidation_reason"])

    def test_published_gap_answer_is_exact_scoped_and_can_close_compound_case(self):
        path = self.stage(self.quote)
        question = "访客登记的办理步骤、复核要求与归档要求是什么？"
        body = "先办蓝卡。\n\n复核使用蓝章，凭证存入蓝夹。"
        with db.connect() as connection:
            connection.execute("UPDATE messages SET content=? WHERE role='user'", (question,))
            connection.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
            room, answer = connection.execute("SELECT conversation_id,answer_message_id FROM gap_occurrences").fetchone()
        ticket = self.call("POST", f"/api/conversations/{room}/messages/{answer}/review-ticket", status=201).json()
        work = "/api/admin/review-tickets/" + ticket["id"]
        self.call("PATCH", work, user=4, status=204, json={"action": "accept", "revision": ticket["revision"]})

        def queue(**filters):
            return self.call("GET", "/api/admin/review-tickets", user=4,
                             params={"ticket_id": ticket["id"], **filters}).json()["items"]

        def ticket_progress(expected_status):
            row, = queue()
            self.assertEqual(row["queue_status"], expected_status)
            self.assertEqual([r["id"] for r in queue(status=expected_status)], [ticket["id"]])
            return row["gap_progress"]

        self.assertEqual(ticket_progress("in_progress"), "in_review")
        self.assertEqual(queue(status="supplemented"), [])
        options = self.call("GET", path + "/documents", user=3).json()
        entry, = options["questions"]
        target, = options["answer_targets"]
        self.assertNotIn("answer_targets", self.call("GET", path + "/documents", user=4).json())
        with db.connect() as conn:
            conn.execute("UPDATE knowledge_gaps SET owner_department=NULL")
        self.assertEqual(self.call("GET", path + "/documents", user=3).json()["questions"][0]["target_ids"], ["doc"])
        payload = {"revision": 1, "visibility": "department", "question_id": entry["id"], "answer": body,
                   "document_id": target["id"], "document_version": target["version"]}
        self.call("POST", path + "/answers", user=3, json={**payload, "document_id": "wrong"}, status=403)
        self.call("POST", path + "/answers", user=3, json={**payload, "document_version": 14}, status=409)
        self.call("POST", path + "/answers", user=3, json={**payload, "visibility": "public"}, status=409)
        with db.connect() as connection:
            connection.execute("UPDATE documents SET department='采购部' WHERE id='doc'")
        self.assertFalse(self.call("GET", path + "/documents", user=3).json()["answer_targets"])
        self.call("POST", path + "/answers", user=3, json=payload, status=403)
        with db.connect() as connection:
            connection.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
            connection.execute("UPDATE users SET department='采购部' WHERE id=1")
        self.call("POST", path + "/answers", user=3, json=payload, status=403)
        with db.connect() as connection:
            connection.execute("UPDATE users SET department='财务部' WHERE id=1")
            digest = main.document_digest.sha256(self.quote.encode())
            connection.execute("UPDATE documents SET content_digest=? WHERE id='doc'", (digest,))
            connection.execute("""INSERT INTO closure_reviews(kind,source_id,outcome,note,archive_note,document_id,reviewer,reviewed_at)
                                  VALUES('gap_answer',?,'answered','older',?,'doc','admin','earlier')""",
                               (main.citations.gap_answer_key("kb", self.question), digest))
        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET visibility='admin' WHERE id='kb'")
        self.assertFalse(self.call("GET", path + "/documents", user=3).json()["answer_targets"])
        self.call("POST", path + "/answers", user=3, json=payload, status=403)
        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET visibility='public' WHERE id='kb'")
        self.call("POST", path + "/answers", user=4, json=payload, status=403)
        self.enterContext(patch.object(main.app.state, "cutover_mode", "new", create=True))
        doc = self.call("POST", path + "/answers", user=3, json=payload, status=202).json()["id"]
        self.assertEqual(ticket_progress("in_progress"), "indexing")
        self.call("POST", path + "/answers", user=3, json=payload, status=409)
        with db.connect() as connection:
            row = dict(connection.execute("SELECT * FROM documents WHERE id=?", (doc,)).fetchone())
        self.assertEqual(doc, "doc")
        self.assertIn(self.quote, row["content"].decode())
        self.assertEqual(row["version"], target["version"] + 1)
        with db.connect() as connection, freshness.write_transaction(connection):
            claim = index_runtime.claim(connection)
            source = index_publish.load_source(connection, *claim)
        prepared = index_publish.prepare_vectors(source, store=rag.vector_store(),
                                                 embed_documents=rag.embeddings().embed_documents)
        with db.connect() as connection, freshness.write_transaction(connection):
            index_publish.publish(connection, prepared)
            published = main.citations.published_gap_answer
            self.assertIsNone(published(connection, "kb", main.access.Scope("user", "采购部"), question, None))
            self.assertIsNone(published(connection, "kb", "admin", question + "其他要求", None))
            self.assertIsNone(published(connection, "different-kb", "admin", question, None))
        _, reply = self.ask(question)
        self.assertEqual(ticket_progress("supplemented"), "supplemented")
        self.assertEqual(queue(status="in_progress"), [])
        self.assertEqual(queue(status="supplemented", offset=1), [])
        self.assertTrue(reply["content"].startswith(body))
        self.assertNotIn(self.quote, reply["content"])
        _, older = self.ask(self.question)
        self.assertTrue(older["content"].startswith(self.quote))
        self.assertNotIn(body, older["content"])
        self.assertEqual({r["document_id"] for r in reply["citations"]}, {doc})
        self.call("PATCH", path, user=3, status=204, json={"action": "approve", "revision": 2, "document_ids": [doc]})
        self.assertEqual(self.call("GET", path, user=3).json()["status"], "resolved")
        with db.connect() as connection:
            connection.execute("UPDATE documents SET department='采购部' WHERE id='doc'")
        self.assertEqual(ticket_progress("supplemented"), "gap_resolved")
        self.call("PATCH", work, user=4, status=204, json={"action": "resolve", "revision": 1, "result": body})
        self.assertEqual(ticket_progress("resolved"), "gap_resolved")
        self.assertEqual(queue(status="supplemented"), [])

    def test_target_options_follow_each_current_asker_and_preserve_same_question_editions(self):
        path = self.stage(self.quote)
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='人力资源部' WHERE id=2")
            conn.execute("UPDATE knowledge_gaps SET owner_department='行政部'")
            conn.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
            for doc_id, dept, classification in [('hr', '人力资源部', 'shared'), ('public', None, 'shared'),
                                                  ('secret', None, 'restricted')]:
                conn.execute("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,department,classification)
                                VALUES(?,'kb','手册.txt',?,'ready',1,?,?)""", (doc_id, self.quote.encode(), dept, classification))
            conn.execute("""INSERT INTO conversations(id,kb_id,user_id) VALUES('hr-conv','kb',2)""")
            q = conn.execute("INSERT INTO messages(conversation_id,role,content,status) VALUES('hr-conv','user',?,'done')",
                             (self.question,)).lastrowid
            a = conn.execute("INSERT INTO messages(conversation_id,role,content,status) VALUES('hr-conv','assistant','','done')").lastrowid
            conn.execute("""INSERT INTO gap_occurrences(gap_id,conversation_id,question_message_id,answer_message_id,
                            department,sample,triggers,first_seen,last_seen)
                            SELECT gap_id,'hr-conv',?,?,'人力资源部',sample,triggers,first_seen,last_seen FROM gap_occurrences LIMIT 1""", (q, a))
        def options():
            return {q["requester"]: q for q in self.call("GET", path + "/documents", user=3).json()["questions"]}
        questions = options()
        self.assertEqual(set(questions["member"]["target_ids"]), {"doc", "public"})
        self.assertEqual(set(questions["other"]["target_ids"]), {"hr", "public"})
        payload = {"revision": 1, "visibility": "department", "question_id": questions["other"]["id"],
                   "answer": "人力资源部办理。", "document_id": "hr", "document_version": 1}
        self.call("POST", path + "/answers", user=3, json={**payload, "document_id": "doc"}, status=403)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=2")
        self.assertEqual(options()["other"]["target_ids"], [])
        self.call("POST", path + "/answers", user=3, json=payload, status=403)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=2")
        self.enterContext(patch.object(main.app.state, "cutover_mode", "new", create=True))
        first = self.call("POST", path + "/answers", user=3, json=payload, status=202).json()
        self.assertFalse(first["auto_review"])
        self.call("POST", path + "/answers", user=3, json={**payload, "revision": 2, "document_id": "doc",
                  "question_id": questions["member"]["id"], "answer": "财务部办理。"}, status=202)
        questions = options()
        self.assertEqual(questions["member"]["document_id"], "doc")
        self.assertEqual(questions["other"]["document_id"], "hr")

        for _ in range(2):
            with db.connect() as conn, freshness.write_transaction(conn):
                source = index_publish.load_source(conn, *index_runtime.claim(conn))
            prepared = index_publish.prepare_vectors(source, store=rag.vector_store(),
                                                     embed_documents=rag.embeddings().embed_documents)
            with db.connect() as conn, freshness.write_transaction(conn):
                index_publish.publish(conn, prepared)
        for user, document, answer in [(1, "doc", "财务部办理。"), (2, "hr", "人力资源部办理。")]:
            _, reply = self.ask(self.question, user=user)
            self.assertTrue(reply["content"].startswith(answer), reply["content"])
            self.assertEqual({item["document_id"] for item in reply["citations"]}, {document})
        self.call("PATCH", path, user=3, status=204, json={"action": "approve", "revision": 3, "document_ids": ["doc", "hr"]})
        self.assertEqual(self.call("GET", path, user=3).json()["status"], "resolved")
        with db.connect() as conn:
            gaps.reopen_outdated_gaps(conn, gaps.timestamp())
        self.assertEqual(self.call("GET", path, user=3).json()["status"], "resolved")

    def test_unrelated_published_document_keeps_gap_open_without_model(self):
        path = self.stage("备份保留 30 天。")
        before = self.counters()
        with patch.object(rag, "chat_model", side_effect=AssertionError("Unrelated evidence called model")) as chat:
            reason = self.approve("A unrelated", path, 422)
            chat.assert_not_called()
        detail = self.call("GET", path, user=3).json()
        self.assertIn("仍无法由补充文档回答", reason)
        self.assertEqual((detail["status"], detail["revalidation_result"], detail["revalidation_reason"]),
                         ("in_review", "failed", reason))
        failure = detail["revalidation_failure"]
        self.assertEqual((failure["number"], failure["total"], failure["question"]), (1, 1, gaps.redact(self.question)))
        self.assertTrue(failure["detail"])
        self.assertTrue(failure["kb_name"])
        self.assertIsNone(self.call("GET", path, user=4).json()["revalidation_failure"])
        self.approve("A manual without outage", path, 409, action="approve-manual")
        self.assertEqual(self.counters(), before)
        print(f"E A counters before={before} after={self.counters()}")

    def test_embedding_outage_allows_only_explicit_manual_approval(self):
        path = self.stage()
        before = self.counters()
        with patch.object(rag.embeddings(), "aembed_query", AsyncMock(side_effect=ConnectionError("offline"))):
            reason = self.approve("C embedding outage", path, 503)
        self.assertIn("复验服务不可用", reason)
        detail = self.call("GET", path, user=3).json()
        self.assertEqual((detail["status"], detail["revision"], detail["revalidation_result"]), ("in_review", 1, "failed"))
        self.approve("C unauthorized manual", path, 403, action="approve-manual", user=4)
        self.approve("C missing manual reason", path, 422, action="approve-manual", note="")
        note = "已逐条核对原文并确认可关闭"
        self.approve("C manual", path, 204, action="approve-manual", note=note)
        detail = self.call("GET", path, user=3).json()
        listed, = self.call("GET", self.base, user=3).json()["items"]
        for result in (detail, listed):
            self.assertEqual((result["status"], result["revalidation_result"], result["resolved_by"]),
                             ("resolved", "manual", "admin"))
            self.assertEqual(result["revalidation_reason"], note)
            self.assertEqual(result["revalidation_evidence"], [])
        self.assertEqual(self.counters(), before)
        print(f"E C counters before={before} after={self.counters()}")

    def assert_unavailable_account_failure(self, path, label):
        before = self.counters()
        with patch.object(main, "replay_gap_approval") as replay:
            reason = self.approve(label, path, 422)
            replay.assert_not_called()
        self.assertEqual(reason, "原提问账号已停用或删除，无法复验；总管理员确认后可人工关闭。")
        detail = self.call("GET", path, user=3).json()
        self.assertEqual((detail["status"], detail["revision"], detail["revalidation_result"]),
                         ("in_review", 1, "failed"))
        self.assertEqual((detail["revalidation_reason"], detail["revalidation_evidence"], detail["resolved_by"]),
                         (reason, [], None))
        with db.connect() as connection:
            expected = gaps.approval_generation(connection, detail["document_refs"])
        self.assertTrue(expected)
        self.assertEqual(detail["revalidation_generation"], expected)
        self.assertEqual(self.counters(), before)
        return reason

    def test_disabled_original_account_can_be_manually_closed(self):
        path = self.stage()
        before = self.counters()
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=0 WHERE id=1")
        reason = self.assert_unavailable_account_failure(path, "G1 A disabled approve")
        self.approve("G1 B non-admin manual", path, 403, action="approve-manual", user=4)
        self.approve("G1 B empty reason", path, 422, action="approve-manual", note="")
        note = "已复核补充资料并确认关闭"
        self.approve("G1 B admin manual", path, 204, action="approve-manual", note=note)
        detail = self.call("GET", path, user=3).json()
        listed, = self.call("GET", self.base, user=3).json()["items"]
        for gap in (detail, listed):
            self.assertEqual((gap["status"], gap["revalidation_result"], gap["resolved_by"], gap["revalidation_reason"]),
                             ("resolved", "manual", "admin", reason))
            self.assertEqual(gap["note"], note)
            self.assertEqual(gap["revalidation_evidence"], [])
        self.assertEqual(self.counters(), before)
        print(f"G1 B resolved result={detail['revalidation_result']} resolved_by={detail['resolved_by']} "
              f"reason={detail['revalidation_reason']}, read-only counters={before} -> {self.counters()}")

    def test_deleted_original_account_keeps_replay_case(self):
        path = self.stage()
        # Preserve historical conversation and messages when simulating a deleted
        # account. The MySQL conversations schema has no user foreign key.
        with closing(sqlite3.connect(db.DATA / "app.sqlite3")) as connection, connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("DELETE FROM users WHERE id=1")
        reason = self.assert_unavailable_account_failure(path, "G1 C deleted approve")
        self.approve("G1 C deleted manual", path, 204, action="approve-manual")
        self.assertEqual(self.call("GET", path, user=3).json()["revalidation_reason"], reason)

    def test_active_account_with_narrower_kb_access_cannot_approve_or_close_manually(self):
        path = self.stage()
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=0 WHERE id=1")
        self.assert_unavailable_account_failure(path, "G1 D initial disabled")
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=1,department='采购部' WHERE id=1")
            connection.execute("UPDATE knowledge_bases SET visibility='department',department='财务部' WHERE id='kb'")
        with patch.object(main, "replay_gap_approval") as replay:
            for action in ("approve", "approve-manual"):
                reason = self.approve("G1 D active narrower " + action, path, 409, action=action)
                self.assertEqual(reason, "原提问账号或知识库权限已变化，无法复验")
            replay.assert_not_called()
        detail = self.call("GET", path, user=3).json()
        self.assertEqual((detail["status"], detail["resolved_by"]), ("in_review", None))

    def test_active_account_without_supplement_access_has_no_manual_override(self):
        path = self.stage()
        with db.connect() as connection:
            connection.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
            connection.execute("UPDATE users SET department='采购部' WHERE id=1")
        reason = self.approve("G1 active lacks supplement", path, 422)
        self.assertEqual(reason, "原提问账号当前无法访问任何补充文档。")
        self.approve("G1 active lacks supplement manual", path, 409, action="approve-manual")
        detail = self.call("GET", path, user=3).json()
        self.assertEqual((detail["status"], detail["revalidation_reason"]), ("in_review", reason))

    def test_offline_case_does_not_hide_active_account_without_supplement_access(self):
        path = self.stage()
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=0 WHERE id=1")
            connection.execute("UPDATE users SET department='采购部' WHERE id=2")
            connection.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('another',2,'kb')")
            question_id = connection.execute(
                "INSERT INTO messages(conversation_id,role,content) VALUES('another','user',?)",
                (self.question,)).lastrowid
            answer_id = connection.execute(
                "INSERT INTO messages(conversation_id,role,content) VALUES('another','assistant','无答案')").lastrowid
            connection.execute("""
                INSERT INTO gap_occurrences(conversation_id,answer_message_id,question_message_id,
                    gap_id,department,sample,triggers,first_seen,last_seen)
                SELECT 'another',?,?,gap_id,department,sample,triggers,first_seen,last_seen FROM gap_occurrences
            """, (answer_id, question_id))
        reason = self.approve("G1 mixed accounts approve", path, 422)
        self.assertEqual(reason, "原提问账号当前无法访问任何补充文档。")
        self.approve("G1 mixed accounts manual", path, 409, action="approve-manual")
        detail = self.call("GET", path, user=3).json()
        self.assertEqual((detail["status"], detail["revalidation_reason"]), ("in_review", reason))

    def test_unavailable_account_manual_record_requires_current_generation_and_account_state(self):
        path = self.stage()
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=0 WHERE id=1")
        self.assert_unavailable_account_failure(path, "G1 current generation disabled")
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=1 WHERE id=1")
        self.approve("G1 reactivated manual", path, 409, action="approve-manual")
        with db.connect() as connection:
            connection.execute("UPDATE users SET active=0 WHERE id=1")
            connection.execute("UPDATE documents SET index_generation='replacement' WHERE id='doc'")
        self.approve("G1 stale generation manual", path, 409, action="approve-manual")
        with db.connect() as connection:
            connection.execute("UPDATE documents SET source_indexed=0 WHERE id='doc'")
        reason = self.approve("G1 unpublished supplement", path, 409)
        self.assertEqual(reason, "部分补充文档已不可检索，请关联有效文档")
        result = self.call("PATCH", path, user=3, status=409, json={
            "action": "approve-manual", "revision": 0, "note": "既有审核说明",
        })
        self.assertEqual(result.json()["detail"], "缺口已更新，请刷新后重试")
        print(f"G1 stale revision HTTP {result.status_code} {result.json()['detail']}")
        self.assertEqual(self.call("GET", path, user=3).json()["status"], "in_review")

    def test_version_change_still_returns_original_conflict_before_embedding(self):
        path = self.stage()
        with db.connect() as connection:
            connection.execute("UPDATE documents SET version=version+1 WHERE id='doc'")
        with patch.object(rag, "embeddings") as embeddings:
            reason = self.approve("D updated document", path, 409)
            embeddings.assert_not_called()
        self.assertEqual(reason, "补充文档已更新，请退回后重新提交")

    def test_generation_change_during_replay_cannot_close_gap(self):
        path = self.stage()

        async def rebuild(_):
            with db.connect() as connection:
                connection.execute("UPDATE documents SET index_generation='different' WHERE id='doc'")
            return [1., 0.]

        with patch.object(rag.embeddings(), "aembed_query", AsyncMock(side_effect=rebuild)):
            self.assertIn("发布代已变化", self.approve("concurrent publication", path, 409))
        self.assertEqual(self.call("GET", path, user=3).json()["status"], "in_review")

    def test_ambiguous_selection_generates_once_and_timeout_does_not_close(self):
        path = self.stage()
        before = self.counters()

        def short_deadline(seconds):
            self.assertEqual(seconds, 20)
            return fail_after(0.5)

        async def slow_model(*_):
            await asyncio.sleep(10)

        with (patch.object(main.gap_revalidation, "deterministic_spans", return_value=('{"segments":[]}', True)),
              patch.object(main, "fail_after", side_effect=short_deadline)):
            model = rag.chat_model().bind.return_value
            model.ainvoke = AsyncMock(side_effect=slow_model)
            rag.chat_model.reset_mock()
            reason = self.approve("fallback timeout", path, 503)
            model.ainvoke.assert_awaited_once()
            rag.chat_model.assert_called_once_with(timeout=20, max_retries=0)
            self.assertIn("复验超时", reason)
            self.assertEqual(self.call("GET", path, user=3).json()["status"], "in_review")
        with patch.object(main.gap_revalidation, "deterministic_spans", return_value=('{"segments":[]}', True)):
            model.ainvoke = AsyncMock(return_value=SimpleNamespace(text='{"segments":[{"citations":[1],"span":1}]}'))
            rag.chat_model.reset_mock()
            self.approve("fallback verified", path, 204)
            model.ainvoke.assert_awaited_once()
            rag.chat_model.assert_called_once_with(timeout=20, max_retries=0)
        self.assertEqual(self.counters(), before)

    def test_missing_upload_original_question_answers_close_then_recur(self):
        self.enterContext(patch.dict(os.environ, {'KB_GAPS_ENABLED': 'true', 'KB_CACHE_ENABLED': 'false'}))
        with db.connect() as c:
            c.execute("UPDATE users SET department='财务部' WHERE id=1")
            c.execute("INSERT INTO users(id,username,password_hash,role,department,department_admin) VALUES(4,'finance','unused','user','财务部',1)")
            c.execute('DELETE FROM documents')
        _, missing = self.ask()
        self.assertEqual(missing['disposition']['type'], 'refuse')
        # Freeze collection clock inputs; no wall-clock sleep or external model.
        with db.connect() as c:
            c.execute("UPDATE confidence_events SET created_at='2026-01-01T00:00:00.000Z'")
        base = '/api/admin/knowledge-gaps'
        self.call('POST', base + '/refresh', user=3)
        gap, = self.call('GET', base, user=4).json()['items']
        path = base + '/' + gap['id']
        uploaded = self.call('POST', path + '/documents', user=4, status=202,
                             data={'kb_id': 'kb'}, files={'file': ('materials.txt', self.quote.encode())}).json()
        vectors = WritableVectors()
        with db.connect() as c, freshness.write_transaction(c):
            doc = dict(c.execute('SELECT * FROM documents WHERE id=?', (uploaded['id'],)).fetchone())
            index_publish.enqueue(c, kb_id="kb", document_id=doc["id"], purpose="upload")
            claim = index_runtime.claim(c)
            source = index_publish.load_source(c, *claim)
        self.enterContext(patch.object(rag, 'vector_store', side_effect=lambda references=(): FixtureStore(vectors, references)))
        prepared = index_publish.prepare_vectors(source, store=FixtureStore(vectors),
                                                embed_documents=lambda texts: [[1., 0.] for _ in texts])
        with db.connect() as c, freshness.write_transaction(c):
            index_publish.publish(c, prepared)
        self.enterContext(patch.object(rag, 'search', SEARCH))
        _, verified = self.ask()
        self.assertEqual(verified['disposition']['type'], 'answer')
        self.assertEqual(verified['content'].replace('[1]', '').strip(), self.quote)
        self.assertEqual(verified['citations'][0]['document_id'], doc['id'])
        _, repeated = self.ask()
        self.assertEqual((verified['content'], verified['citations']), (repeated['content'], repeated['citations']))
        before = self.counters()
        with (patch.object(gaps, 'timestamp', return_value='2026-01-02T00:00:00.000Z'),
              patch.object(rag, "chat_model") as chat):
            self.call('PATCH', path, user=4, status=204, json={'action': 'submit', 'revision': 0,
                      'note': '原问题回放已答出并核验引用', 'document_id': doc['id']})
            chat.assert_not_called()
        self.assertEqual(self.counters(), before)
        print(f"E B counters before={before} after={self.counters()}")
        self.call('POST', base + '/refresh', user=3)
        closed, = self.call('GET', base, user=4).json()['items']
        self.assertEqual(closed['status'], 'resolved')
        self.assertEqual(closed["revalidation_result"], "passed")
        self.assertEqual(closed["revalidation_evidence"][0]["chunk_id"], verified["citations"][0]["chunk_id"])
        generation, = closed["revalidation_generation"]
        with db.connect() as connection:
            pointer = connection.execute("SELECT index_generation FROM documents WHERE id=?", (doc["id"],)).fetchone()[0]
        self.assertEqual(generation["index_generation"], pointer)
        self.assertEqual((pointer, generation["published_index_attempt_no"]), tuple(claim))
        print("B result=passed, evidence matches supplemental chunk, current generation recorded")
        self.raw = '{"segments":[]}'
        _, recurrence = self.ask()
        self.assertEqual(recurrence['disposition']['type'], 'refuse')
        with db.connect() as c:
            c.execute("UPDATE confidence_events SET created_at='2026-01-03T00:00:00.000Z' WHERE message_id=?", (recurrence['id'],))
        self.call('POST', base + '/refresh', user=3)
        reopened, = self.call('GET', base, user=4).json()['items']
        self.assertEqual((reopened['id'], reopened['status'], reopened['revision']), (gap['id'], 'pending', 3))
        self.call('POST', base + '/refresh', user=3)
        again, = self.call('GET', base, user=4).json()['items']
        self.assertEqual(again['revision'], reopened['revision'])

    def test_sqlite_migration_is_repeatable_and_rolls_back_on_failure(self):
        path = db.DATA / "old-gap.sqlite3"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE conversations(id TEXT)")
        with self.assertRaises(sqlite3.OperationalError):
            migrate_gap_workflow.migrate_sqlite(path)
        with closing(sqlite3.connect(path)) as connection, connection:
            self.assertEqual([row[1] for row in connection.execute("PRAGMA table_info(conversations)")], ["id"])
            connection.execute("CREATE TABLE documents(id TEXT)")
            connection.execute("CREATE TABLE gap_occurrences(answer_message_id INTEGER)")
            connection.execute("CREATE TABLE users(id TEXT)")
            connection.execute("CREATE TABLE knowledge_gaps(id TEXT PRIMARY KEY)")
            connection.execute("INSERT INTO knowledge_gaps VALUES('old')")
        for _ in range(2):
            migrate_gap_workflow.migrate_sqlite(path)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT id,revalidation_result FROM knowledge_gaps").fetchall(),
                             [("old", None)])
