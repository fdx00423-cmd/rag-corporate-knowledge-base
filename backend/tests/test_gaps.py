import csv
import io
import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import jwt
from fastapi.testclient import TestClient

import db
import closure
import gap_jobs
import regression_jobs
import publication_impact
import freshness
import index_runtime
import index_publish
import gaps
import main
import rag
from test_managed_index_publish import WritableVectors
from vector_test_support import FixtureStore


class KnowledgeGapTests(unittest.TestCase):
    base = "/api/admin/knowledge-gaps"

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, "DATA", Path(directory.name)))
        self.secret = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {
            "KB_CONFIDENCE_V2_ENABLED": "false", "KB_TEMPORAL_PUBLICATION_GUARD_ENABLED": "false",
            "JWT_SECRET": self.secret, "KB_GAPS_ENABLED": "true", "RAG_CONFIDENCE_ENABLED": "true",
            "RAG_LOW_CONFIDENCE_ACTION": "refuse", "RAG_CONFIDENCE_MEDIUM": "60", "RAG_CONFIDENCE_HIGH": "80",
        }))
        db.init()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        with db.connect() as connection:
            connection.executemany("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)",
                                   [(1, "member", "unused", "user"), (2, "admin", "unused", "admin"),
                                    (3, "other", "unused", "user")])
            connection.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','Test','','public')")
            connection.executemany("INSERT INTO conversations(id,user_id,kb_id) VALUES(?,?,'kb')",
                                   [("mine", 1), ("other", 3)])

    def auth(self, user_id):
        # Simulate re-login after department changes invalidate prior tokens.
        with db.connect() as connection:
            version = connection.execute("SELECT token_version FROM users WHERE id=?", (user_id,)).fetchone()[0]
        token = jwt.encode({
            "sub": str(user_id), "ver": version, "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        }, self.secret, algorithm="HS256")
        return {"Authorization": f"Bearer {token}"}

    def call(self, method, path, status=200, user=2, **kwargs):
        response = self.client.request(method, path, headers=self.auth(user), **kwargs)
        self.assertEqual(response.status_code, status, response.text)
        return response

    def vote(self, answer_id, vote=True, user=1, status=200):
        self.call("PUT", f"/api/conversations/mine/messages/{answer_id}/feedback", status=status,
                  user=user, json={"downvoted": vote})

    def refresh(self, user=2):
        return self.call("POST", self.base + "/refresh", user=user).json()

    def scan(self):
        stop = Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            closure.worker(stop, main.replay_gap_approval, main.gap_approval_inputs)

    def list_gaps(self, user=2, **filters):
        return self.call("GET", self.base, user=user, params=filters).json()["items"]

    def seed(self, question, *, room="mine", level=None, action=None, state="scored",
             citation_status="verified", status="done", when="2026-01-01T03:00:00.000Z",
             department=None, legacy=False, reasons=()):
        with db.connect() as connection:
            question_id = connection.execute("""
                INSERT INTO messages(conversation_id,role,content,question_department,asked_at)
                VALUES(?,'user',?,?,?)
            """, (room, question, department, when)).lastrowid
            answer_id = connection.execute("""
                INSERT INTO messages(conversation_id,role,content,status,citation_status)
                VALUES(?,'assistant','Answer',?,?)
            """, (room, status, citation_status)).lastrowid
            if level or action:
                connection.execute("""
                    INSERT INTO confidence_events(id,conversation_id,message_id,question_message_id,state,level,
                                                  disposition,reason_codes,thresholds,rule_version,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,'test-v2',?)
                """, (secrets.token_hex(6), room, answer_id, None if legacy else question_id,
                      state, level, action, json.dumps(reasons), "{}", when))
        return answer_id

    def test_stage_two_collection_idempotency_and_department_snapshot(self):
        self.add_department_admin(4, "finance", "财务部")
        self.call("PATCH", "/api/admin/users/1/department", 204, json={"department": " 财务部 "})
        response = self.call("POST", "/api/conversations/mine/stream", user=1,
                             json={"content": "出差报销多久需要提交？"})
        final = next(block for block in response.text.split("\n\n") if block.startswith("event: done\n"))
        answer = json.loads(final.split("\ndata: ", 1)[1])
        self.assertEqual(answer["confidence"]["level"], "low")
        self.assertEqual(answer["disposition"]["type"], "refuse")
        self.vote(answer["id"])
        self.vote(answer["id"])
        self.call("PATCH", "/api/admin/users/1/department", 204, json={"department": "其他部门"})
        self.assertEqual(self.refresh(user=4), {"gaps": 1, "occurrences": 1})
        self.assertEqual(self.refresh(user=4), {"gaps": 1, "occurrences": 1})
        gap = self.list_gaps(user=4)[0]
        self.assertEqual(gap["frequency"], 1)
        self.assertEqual(gap["departments"], ["财务部"])
        self.assertEqual(gap["sources"], {"refused": 1, "low_confidence": 1, "downvote": 1})
        history = self.call("GET", "/api/conversations/mine/messages", user=1).json()
        self.assertTrue(history[-1]["downvoted"])
        with db.connect() as connection:
            event = connection.execute("SELECT question_message_id FROM confidence_events WHERE message_id=?",
                                       (answer["id"],)).fetchone()
        self.assertEqual(event["question_message_id"], history[0]["id"])
        self.vote(answer["id"], vote=False)
        self.refresh(user=4)
        self.assertEqual(self.list_gaps(user=4)[0]["sources"], {"refused": 1, "low_confidence": 1})

    def test_same_unanswered_question_stays_in_each_department_on_automatic_scan(self):
        self.add_department_admin(4, "finance", "财务部")
        self.add_department_admin(5, "sales", "销售部")
        for member, department in [(1, "财务部"), (3, "销售部")]:
            self.call("PATCH", f"/api/admin/users/{member}/department", 204, json={"department": department})
        question = "出差报销最晚几天提交？"
        for user in (1, 3, 1):
            room = self.call("POST", "/api/conversations", 201, user=user, json={"kb_id": "kb"}).json()["id"]
            answer = self.call("POST", f"/api/conversations/{room}/stream", user=user, json={"content": question})
            self.assertIn('"type": "refuse"', answer.text)
        self.scan()
        self.scan()
        finance, = self.list_gaps(user=4)
        sales, = self.list_gaps(user=5)
        self.assertEqual((finance["frequency"], sales["frequency"]), (2, 1))
        self.assertNotEqual(finance["id"], sales["id"])
        self.assertEqual((finance["departments"], sales["departments"]), (["财务部"], ["销售部"]))
        self.assertEqual(self.list_gaps(), [])
        for actor in (2, 5):
            self.call("GET", self.base + "/" + finance["id"], 404, user=actor)
            self.call("GET", self.base + "/" + finance["id"] + "/documents", 404, user=actor)
            self.transition(finance["id"], "start", 0, user=actor, status=404)
            exported = self.call("GET", self.base + "/export", user=actor).content.decode("utf-8-sig")
            self.assertNotIn("财务部", [r["责任部门"] for r in csv.DictReader(io.StringIO(exported))])
        self.transition(finance["id"], "start", 0, user=4)
        self.assertEqual(self.list_gaps(user=5)[0]["status"], "pending")
        # One overdue review and one overdue supplement, both in the same public KB.
        with db.connect() as conn:
            conn.execute("UPDATE knowledge_gaps SET updated_at='2020-01-01T00:00:00Z'")
            conn.execute("UPDATE knowledge_gaps SET open_stage='in_review' WHERE id=?", (finance["id"],))
        self.scan()
        self.scan()
        inbox = "/api/closure/deadlines"
        for actor, expected in ((4, finance), (5, sales)):
            task, = [r for r in self.call("GET", inbox, user=actor).json() if r["kind"] == "知识缺口"]
            self.assertEqual((task["id"], task["overdue"], task["escalated"]), (expected["id"], True, False))
        self.assertFalse(any(r["kind"] == "知识缺口" for r in self.call("GET", inbox).json()))
        self.assertFalse(any(r["kind"] == "知识缺口" for r in self.call("GET", "/api/closure/alerts").json()))
        with db.connect() as conn:
            alerts = list(conn.execute("SELECT source_id,recipient,level FROM closure_alerts WHERE kind='知识缺口'"))
            self.assertCountEqual([tuple(row) for row in alerts],
                                  [(finance["id"], "finance", "overdue"), (sales["id"], "sales", "overdue")])
            conn.execute("UPDATE users SET active=0 WHERE id=4")
        self.scan()
        with db.connect() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM closure_alerts WHERE kind='知识缺口' AND recipient='总管理员队列'").fetchone())
        self.assertFalse(any(r["kind"] == "知识缺口" for r in self.call("GET", inbox).json()))

    def test_library_policy_only_resolves_eligible_rooms_and_rechecks_citation_access(self):
        self.use_vectors()
        self.add_department_admin(4, "finance", "财务部")
        self.add_department_admin(5, "sales", "销售部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
            conn.execute("UPDATE users SET department='销售部' WHERE id=3")
            conn.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb2','第二库','','public')")
            conn.executemany("INSERT INTO conversations(id,user_id,kb_id) VALUES(?,1,?)",
                             [("repeat", "kb"), ("anotherkb", "kb2")])
        question = "报销几天内提交？"
        def ask(room):
            return self.seed(question, room=room, level="low", action="refuse",
                             department="销售部" if room == "other" else "财务部")
        first, repeated, elsewhere = [ask(room) for room in ("mine", "mine", "repeat")]
        ask("other")
        ask("anotherkb")
        unrelated = self.seed("密码怎么重置？", room="mine", level="low", action="refuse", department="财务部")
        self.seed("报销审批由谁负责？", room="mine", level="low", action="refuse", department="财务部")
        self.scan()
        upload = {"file": ("日常报销制度.txt", "发票报销须在 7 天内提交。".encode(), "text/plain")}
        doc = self.call("POST", "/api/kbs/kb/documents", 202, files=upload, data={"department": "财务部"}).json()["id"]
        self.scan()
        self.assertTrue(all(g["status"] == "pending" for g in self.list_gaps(user=4)))
        stop = Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            main.worker(stop)
        self.scan()
        self.scan()
        finance = self.list_gaps(user=4)
        self.assertCountEqual([g["status"] for g in finance], ["resolved", "pending", "pending", "pending"])
        self.assertEqual(self.list_gaps(user=5)[0]["status"], "pending")
        self.assertEqual(self.list_gaps(), [])
        def updates(room, user=1):
            return self.call("GET", f"/api/conversations/{room}/gap-resolutions", user=user).json()
        notice, = updates("mine").values()
        self.assertEqual(set(updates("mine")), {str(first)})
        self.assertEqual(updates("repeat"), {str(elsewhere): notice})
        self.assertEqual(updates("other", 3), {})
        self.assertEqual(updates("anotherkb"), {})
        self.call("GET", "/api/conversations/mine/gap-resolutions", user=3, status=404)
        self.assertIn("7", notice["content"])
        ref, = notice["citations"]
        self.assertEqual(ref["document_id"], doc)
        self.call("GET", ref["preview_url"], user=1)
        def history():
            return {m["id"]: m for m in self.call("GET", "/api/conversations/mine/messages", user=1).json()}
        messages = history()
        self.assertEqual(messages[first]["resolution_notice"], notice)
        for answer_id in (repeated, unrelated):
            self.assertNotIn("resolution_notice", messages[answer_id])
        self.call("PATCH", "/api/admin/users/1/department", 204, json={"department": "销售部"})
        self.assertEqual(updates("mine"), {})
        self.assertNotIn("resolution_notice", history()[first])
        self.call("PATCH", "/api/admin/users/1/department", 204, json={"department": "财务部"})
        self.assertEqual(updates("mine"), {str(first): notice})
        with db.connect() as conn:
            conn.execute("UPDATE documents SET version=version+1 WHERE id=?", (doc,))
        self.assertEqual(updates("mine"), {})

    def seed_returned_answer(self):
        self.use_vectors()
        self.add_department_admin(4, "finance", "财务部")
        self.add_department_admin(5, "sales", "销售部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
            conn.execute("UPDATE users SET department='销售部' WHERE id=3")
        question = "报销几天内提交？"
        message = self.seed(question, level="low", action="refuse", department="财务部")
        self.seed(question, room="other", level="low", action="refuse", department="销售部")
        self.scan()
        self.add_document("finance-policy", department="财务部")
        self.scan()
        gap, = self.list_gaps(user=4)
        self.assertEqual(gap["status"], "resolved", gap["revalidation_reason"])
        notice = self.call("GET", "/api/conversations/mine/gap-resolutions", user=1).json()[str(message)]
        return gap, message, notice

    def test_resolution_feedback_scoped_idempotent_and_reopens_original(self):
        gap, message, notice = self.seed_returned_answer()
        path = f"/api/conversations/mine/gap-resolutions/{message}/feedback"
        data = {"edition": notice["edition"], "status": "solved"}
        self.call("PUT", path, 404, user=3, json=data)
        self.call("PUT", path, 409, user=1, json={**data, "edition": "a"*64})
        for _ in range(2):
            self.call("PUT", path, 204, user=1, json=data)
        self.assertEqual(len(self.list_gaps(user=4)[0]["employee_feedback"]), 1)
        data.update(status="unresolved", parts=notice["parts"], note="过期怎么补交？")
        self.call("PUT", path, 422, user=1, json={**data, "parts": ["无关题目"]})
        for _ in range(2):
            self.call("PUT", path, 204, user=1, json=data)
        self.scan()
        issue, = self.list_gaps(user=4)
        self.assertEqual((issue["id"], issue["status"], issue["revision"]), (gap["id"], "pending", gap["revision"] + 1))
        feedback, = issue["employee_feedback"]
        self.assertEqual((feedback["note"], feedback["parts"]), (gaps.redact(data["note"]), data["parts"]))
        self.assertFalse(self.call("GET", "/api/conversations/mine/gap-resolutions", user=1).json())
        self.assertEqual(self.list_gaps(user=5)[0]["employee_feedback"], [])
        self.assertEqual(self.list_gaps(), [])
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='销售部' WHERE id=1")
        self.call("PUT", path, 404, user=1, json=data)

    def test_policy_preview_matches_scope_and_has_no_publication_side_effects(self):
        gap, _, _ = self.seed_returned_answer()
        path = "/api/kbs/kb/documents/impact"
        fields = {"department": "财务部"}
        file = {"file": ("新报销时限.txt", "报销在15天内提交。".encode(), "text/plain")}
        def preview(user, data, status=200):
            return self.call("POST", path, status, user=user, data=data, files=file).json()
        local = preview(4, fields)
        self.assertEqual(local["items"], [{"id": gap["id"], "topic": gap["topic"], "answers": 1, "questions": gap["samples"]}])
        self.assertEqual((local["gaps"], local["answers"]), (1, 1))
        self.assertEqual([doc["id"] for doc in local["documents"]], ["finance-policy"])
        self.assertEqual(preview(5, {})["answers"], 0)
        preview(5, fields, 403)
        preview(1, fields, 403)
        public = preview(2, {})
        self.assertEqual((public["gaps"], public["answers"], public["items"]), (2, 1, []))
        self.assertEqual(preview(2, {"classification": "restricted"})["gaps"], 0)
        self.assertEqual(self.list_gaps(user=4)[0]["revision"], gap["revision"])
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 1)
        self.call("POST", "/api/kbs/kb/documents", 202, data=fields, files=file)
        self.assertTrue(preview(4, fields)["reused"])

    def test_regression_retrieves_as_original_asker_and_keeps_production_answer(self):
        gap, message, notice = self.seed_returned_answer()
        path = self.base + "/" + gap["id"] + "/regression"
        self.assertEqual(self.call("GET", self.base + "/regression-suite", user=4).json()[0]["id"], gap["id"])
        self.call("POST", path, 404, user=5)
        self.call("POST", path, 404, user=2)
        def check(state):
            report = self.call("POST", path, user=4).json()
            self.assertEqual([r["state"] for r in report["cases"]], [state], report)
            return report
        check("passed")
        with patch.object(main, "retrieve", return_value=({}, [])):
            report = check("failed")
        self.assertEqual(self.list_gaps(user=4)[0]["regression_report"], report)
        self.assertEqual(self.call("GET", "/api/conversations/mine/gap-resolutions", user=1).json()[str(message)], notice)
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='销售部' WHERE id=1")
        with patch.object(main, "retrieve", side_effect=AssertionError("revoked scope must not retrieve")):
            check("unavailable")
        self.assertEqual(self.list_gaps(user=4)[0]["status"], "resolved")

    def test_policy_change_keeps_original_regression_until_employee_accepts_new_answer(self):
        gap, message, old = self.seed_returned_answer()
        # A verified notice created before the baseline columns existed remains a regression case.
        with db.connect() as conn:
            conn.execute("UPDATE knowledge_gaps SET regression_baseline=NULL WHERE id=?", (gap["id"],))
        content = "发票报销须在 15 天内提交。".encode()
        with db.connect() as conn:
            conn.execute("UPDATE documents SET content=?,version=version+1 WHERE id='finance-policy'", (content,))
            doc = dict(conn.execute("SELECT * FROM documents WHERE id='finance-policy'").fetchone())
        rag.index_document(doc)
        self.scan()
        current = self.list_gaps(user=4)[0]
        self.assertEqual(current["status"], "resolved", current["revalidation_reason"])
        self.assertEqual(current["regression_report"]["cases"][0]["state"], "changed")
        path = "/api/conversations/mine/gap-resolutions"
        notice = self.call("GET", path, user=1).json()[str(message)]
        self.assertNotEqual(old["edition"], notice["edition"])
        self.assertIn("15", notice["content"])
        feedback = path + f"/{message}/feedback"
        self.call("PUT", feedback, 409, user=1, json={"edition": old["edition"], "status": "solved"})
        replay = self.base + "/" + gap["id"] + "/regression"
        self.assertEqual(self.call("POST", replay, user=4).json()["cases"][0]["state"], "changed")
        self.call("PUT", feedback, 204, user=1, json={"edition": notice["edition"], "status": "solved"})
        self.assertEqual(self.call("POST", replay, user=4).json()["cases"][0]["state"], "passed")

    def test_release_audit_and_effective_date_pair(self):
        gap, message, _ = self.seed_returned_answer()
        base = "/api/kbs/kb/documents"
        fields = {"department": "财务部"}
        def content(start, days):
            return (f"制度名称：报销制度\n生效日期：{start}\n适用口径：费用发生日\n\n"
                    f"## 报销期限\n发票报销须在 {days} 天内提交。").encode()
        with db.connect() as conn:
            conn.execute("UPDATE documents SET content=?,version=version+1 WHERE id='finance-policy'",
                         (content("2026-01-01", 7),))
            doc = dict(conn.execute("SELECT * FROM documents WHERE id='finance-policy'").fetchone())
        rag.index_document(doc)
        self.scan()
        file = {"file": ("新版报销制度.md", content("2026-12-01", 15), "text/markdown")}
        # Simulate a forecast miss to verify the audit independently searches older answers.
        with patch.object(gap_jobs, "policy_topics", return_value=[]):
            preview = self.call("POST", base + "/impact", files=file, data=fields).json()
            self.assertEqual(preview["gaps"], 0)
            upload = self.call("POST", base, 202, files=file,
                               data={**fields, "preview_revision": preview["preview_revision"]}).json()
            stop = Event()
            with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
                main.worker(stop)
        self.scan()
        path = self.base + "/publication-reports"
        report = next(r for r in self.call("GET", path, user=4).json() if r["id"] == upload["id"])
        self.assertEqual((report["predicted"], report["rows"][0]["state"]), (0, "unexpected"), report)
        self.assertEqual(self.call("GET", path, user=5).json(), [])
        self.call("GET", path, 403, user=1)
        notice = self.call("GET", "/api/conversations/mine/gap-resolutions", user=1).json()[str(message)]
        def needs_review():
            rooms = self.call("GET", "/api/conversations?kb_id=kb", user=1).json()
            return next(r for r in rooms if r["id"] == "mine").get("needs_review", False)
        self.assertTrue(needs_review())
        self.assertTrue(notice["answer_changed"])
        self.assertIn("15 天", notice["content"])
        self.assertEqual(notice["citations"][0]["document_id"], upload["id"])
        self.scan()
        repeated = self.call("GET", "/api/conversations/mine/gap-resolutions", user=1).json()[str(message)]
        self.assertEqual(repeated["edition"], notice["edition"])
        self.call("PUT", f"/api/conversations/mine/gap-resolutions/{message}/feedback", 204, user=1,
                  json={"edition": notice["edition"], "status": "solved"})
        self.assertFalse(needs_review())
        with db.connect() as conn:
            regression_jobs.discover(conn, gap["id"], regression_jobs.config_version())
        interrupted = Event()
        queried = []
        async def replay_one(plan):
            queried.append(plan["cases"][0]["question"])
            interrupted.set()
            return await main.replay_gap_approval(plan)
        regression_jobs.run(interrupted, replay_one)
        jobs = self.base + "/regression-jobs"
        job, = self.call("GET", jobs, user=4).json()
        self.assertEqual((job["reason"], job["done"], job["total"]), ("制度生效边界变更", 1, 3))
        db.init()
        regression_jobs.run(Event(), replay_one)
        job, = self.call("GET", jobs, user=4).json()
        self.assertEqual((job["state"], job["passed"], len(set(queried)), len(queried)), ("done", 3, 3, 3))
        tasks = lambda user: [t for t in self.call("GET", "/api/closure/deadlines", user=user).json() if t["kind"] == "发布影响核对"]
        task, = tasks(4)
        self.assertEqual(task["stage"], "预览漏列，答案有变化")
        self.assertFalse(tasks(5))
        ack = "/api/closure/publication-tasks/" + task["id"] + "/review"
        self.call("POST", ack, 404, user=5)
        self.call("POST", ack, 204, user=4)
        self.call("POST", ack, 204, user=4)
        with db.connect() as conn:
            publication_impact.backfill_tasks(conn)
        self.assertFalse(tasks(4))
        regression = self.call("POST", self.base + "/" + gap["id"] + "/regression", user=4).json()["cases"]
        dated = [r for r in regression if "费用发生日为" in r["question"]]
        self.assertEqual(len(dated), 2, regression)
        for row, point, duration in zip(dated, ["2026-11-30", "2026-12-01"], ["7 天", "15 天"]):
            self.assertIn(point, row["question"])
            self.assertEqual(row["state"], "passed", row)
            self.assertIn(duration, row["detail"])
        with db.connect() as conn:
            conn.execute("UPDATE documents SET status='deleting' WHERE id='finance-policy'")
        rerun = self.call("POST", self.base + "/" + gap["id"] + "/regression", user=4).json()["cases"]
        self.assertEqual([(r["state"]) for r in rerun if "费用发生日为" in r["question"]], ["unavailable", "passed"])

    def test_release_audit_retains_preview_through_upload_and_distinguishes_unfinished(self):
        self.seed_returned_answer()
        path = "/api/kbs/kb/documents"
        fields = {"department": "财务部"}
        file = {"file": ("报销时限补充.txt", "报销须核对发票。".encode(), "text/plain")}
        preview = self.call("POST", path + "/impact", files=file, data=fields).json()
        fields["preview_revision"] = preview["preview_revision"]
        self.call("POST", path, 409, files=file, data={**fields, "department": "销售部"})
        with patch.object(gap_jobs, "policy_topics", return_value=[]):
            doc_id = self.call("POST", path, 202, files=file, data=fields).json()["id"]
        stop = Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            main.worker(stop)
        def state():
            report = next(r for r in self.call("GET", self.base + "/publication-reports", user=4).json() if r["id"] == doc_id)
            self.assertEqual((report["predicted"], report["answers"]), (1, 1))
            return report["rows"][0]["state"]
        self.assertEqual(state(), "pending")
        with patch.object(main, "retrieve", return_value=({}, [])):
            self.scan()
        self.assertEqual(state(), "unresolved")
        tasks = self.call("GET", "/api/closure/deadlines", user=4).json()
        self.assertTrue(any(t["kind"] == "发布影响核对" and t["stage"] == "预计涉及，复测仍未解决" for t in tasks))

    def test_background_suite_retries_only_unfinished_questions(self):
        gap, _, _ = self.seed_returned_answer()
        self.call("POST", self.base + "/regression-suite", 202, user=4)
        cases = [{"question": text} for text in "甲乙丙"]
        seen = []
        async def run(subset, replay, boundaries):
            name = subset[0]["question"]
            seen.append(name)
            if name == "甲" and seen.count(name) == 1:
                raise RuntimeError("private details")
            state = "incomplete" if name == "甲" and seen.count(name) < 4 else ("failed" if name == "乙" else "passed")
            return {"cases": [dict(question=name, state=state)]}

        def advance(now):
            with patch.object(regression_jobs, "time", return_value=now):
                while regression_jobs.step(gap["id"], None, regression_jobs.config_version()):
                    pass
            return self.call("GET", self.base + "/regression-jobs", user=4).json()[0]
        def inbox(user):
            return [t for t in self.call("GET", "/api/closure/deadlines", user=user).json() if t["kind"] == "原题回归"]

        with patch.object(regression_jobs.gap_regression, "snapshot", return_value=cases), patch.object(
                regression_jobs.gap_regression, "run", side_effect=run):
            job = advance(100)
            self.assertEqual((job["done"], job["passed"], job["retrying"], job["next_retry"]), (2, 1, 1, 160))
            db.init()
            advance(159)
            self.assertEqual(seen, list("甲乙丙"))
            advance(160)
            self.assertEqual(inbox(4), [])
            self.assertEqual(advance(280)["escalated_cases"], 1)
            with db.connect() as conn:
                closure.record_alerts(conn, 300)
                closure.record_alerts(conn, 301)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM closure_alerts WHERE kind='原题回归'").fetchone()[0], 1)
            self.assertEqual(inbox(4)[0]["next_retry"], 520)
            self.assertEqual(inbox(5) + inbox(2), [])
            self.assertFalse(any(t["kind"] == "原题回归" for t in self.call("GET", "/api/closure/alerts").json()))
            self.assertEqual(advance(520)["state"], "done")
            self.assertEqual(inbox(4), [])
            self.assertEqual(seen, list("甲乙丙甲甲甲"))
            with db.connect() as conn:
                report = json.loads(conn.execute("SELECT regression_report FROM knowledge_gaps WHERE id=?", (gap["id"],)).fetchone()[0])
            self.assertEqual([r["question"] for r in report["cases"]], list("甲乙丙"))

    def test_background_suite_resumes_and_configuration_change_runs_once(self):
        gap, _, _ = self.seed_returned_answer()
        regression_jobs.run(Event(), main.replay_gap_approval)
        path = self.base + "/regression-suite"
        self.call("POST", path, 403, user=1)
        first, = self.call("POST", path, 202, user=4).json()
        second, = self.call("POST", path, 202, user=4).json()
        self.assertEqual(first["batch"], second["batch"])
        self.assertEqual(self.call("GET", self.base + "/regression-jobs", user=5).json(), [])
        regression_jobs.run(Event(), main.replay_gap_approval)
        with patch.dict(os.environ, {"RAG_MAX_DISTANCE": "0.69"}):
            with patch.object(main, "replay_gap_approval", wraps=main.replay_gap_approval) as replay:
                regression_jobs.run(Event(), replay)
                regression_jobs.run(Event(), replay)
                self.assertEqual(replay.await_count, 1)
        job, = self.call("GET", self.base + "/regression-jobs", user=4).json()
        self.assertEqual((job["state"], job["reason"], job["passed"]), ("done", "检索配置变更", 1))

    def test_department_queue_orders_recurring_then_distinct_askers_then_frequency(self):
        self.add_department_admin(4, "finance", "财务部")
        self.add_department_admin(5, "sales", "销售部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id IN (1,3)")
            conn.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('more',1,'kb')")
        topics = ["备份保留多久？", "报销几天内提交？", "入职培训多久？"]
        for question, rooms in zip(topics, [("mine", "more", "mine"), ("mine", "other"), ("mine",)]):
            for room in rooms:
                self.seed(question, room=room, level="low", action="refuse", department="财务部")
        self.scan()
        grouped = self.list_gaps(user=4)
        self.assertEqual([(g["asker_count"], g["frequency"]) for g in grouped], [(2, 2), (1, 3), (1, 1)])
        recur = grouped[-1]["id"]
        with db.connect() as conn:
            conn.execute("UPDATE knowledge_gaps SET status='resolved',closed_at='2025-01-01T00:00:00Z' WHERE id=?", (recur,))
        self.scan()
        grouped = self.list_gaps(user=4)
        self.assertEqual([g["id"] for g in grouped[:1]], [recur])
        self.assertEqual(grouped[0]["new_since_closed"], 1)
        # All three tasks are in the same SLA band.
        with db.connect() as conn:
            conn.execute("UPDATE knowledge_gaps SET updated_at='2025-12-01T00:00:00Z'")
        queue = [r for r in self.call("GET", "/api/closure/deadlines", user=4).json() if r["kind"] == "知识缺口"]
        self.assertEqual([r["id"] for r in queue], [g["id"] for g in grouped])
        self.assertEqual([(r["asker_count"], r["frequency"]) for r in queue], [(1, 1), (2, 2), (1, 3)])
        self.assertTrue(queue[0]["recurring"])
        self.assertEqual(self.list_gaps(user=5), [])

    def test_department_retry_keeps_selected_evidence_and_rechecks_all_questions(self):
        self.use_vectors()
        self.add_department_admin(4, "finance", "财务部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
        self.seed("报销几天内提交？", level="low", action="refuse", department="财务部")
        self.scan()
        item, = self.list_gaps(user=4)
        self.add_document("retention", "财务部")
        self.transition(item["id"], "submit", item["revision"], user=4, status=422,
                        document_id="retention", note="初次复验")
        failed, = self.list_gaps(user=4)
        self.assertEqual(len(failed["revalidation_failures"]), 1)
        path = self.base + "/" + item["id"] + "/documents"
        data = {"auto_review": "true", "revision": failed["revision"], "kb_id": "kb", "selected_documents": "retention"}
        upload = {"file": ("报销时限.txt", "发票报销须在 7 天内提交。".encode(), "text/plain")}
        self.call("POST", path, 409, user=4, files=upload, data={**data, "selected_documents": "inaccessible"})
        new = self.call("POST", path, 202, user=4, files=upload, data=data).json()["id"]
        stop = Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            main.worker(stop)
        self.scan()
        done, = self.list_gaps(user=4)
        self.assertEqual(done["status"], "resolved", done["revalidation_reason"])
        self.assertFalse(done["revalidation_failures"])
        self.assertEqual({d["id"] for d in done["document_refs"]}, {"retention", new})

    def test_conflicting_reimbursement_deadlines_stay_in_department_until_withdrawal(self):
        self.use_vectors()
        self.add_department_admin(4, "finance", "财务部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
        questions = ["报销几天内提交？", "出差报销最晚几天提交？"]
        for question in questions:
            self.seed(question, level="low", action="refuse", department="财务部")
        def publish(name, days):
            upload = {"file": (name, f"出差发票报销须在 {days} 天内提交。".encode(), "text/plain")}
            return self.call("POST", "/api/kbs/kb/documents", 202, files=upload,
                             data={"department": "财务部"}).json()["id"]
        def index_and_scan():
            stop = Event()
            with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
                main.worker(stop)
            self.scan()
        old = publish("原报销制度.txt", 7)
        index_and_scan()
        self.assertEqual(self.list_gaps(user=4)[0]["status"], "resolved")
        path = "/api/conversations/mine/gap-resolutions"
        first_notice = next(iter(self.call("GET", path, user=1).json().values()))
        current = publish("新报销制度.txt", 15)
        with patch.dict(os.environ, KB_CONFIDENCE_V2_ENABLED="true"):
            index_and_scan()
        self.scan()
        gap, = self.list_gaps(user=4)
        self.assertEqual(gap["status"], "in_review")
        self.assertEqual(gap["revalidation_result"], "failed")
        failures = gap["revalidation_failures"]
        self.assertCountEqual([failure["question"] for failure in failures], [gaps.redact(q) for q in questions])
        self.assertTrue(all("矛盾" in failure["detail"] for failure in failures), failures)
        self.assertFalse(gap["can_close_manually"])
        self.assertEqual(self.list_gaps(), [])
        self.assertFalse(self.call("GET", path, user=1).json())
        # Even a previously verified direct answer must consider the newly published policy.
        saved = first_notice["content"], first_notice["citations"], []
        with db.connect() as conn:
            member = dict(conn.execute("SELECT id,token_version FROM users WHERE id=1").fetchone())
        with patch.object(main.citations, "published_gap_answer", return_value=saved):
            _, _, conflict = main.reviewed_gap_references({"kb_id": "kb", "question": questions[0]},
                                                          member, {old}, None, department_only=True)
        self.assertTrue(conflict)
        self.call("PATCH", f"/api/kbs/kb/documents/{old}/access", 204,
                  json={"classification": "restricted"})
        self.scan()
        gap, = self.list_gaps(user=4)
        self.assertEqual(gap["status"], "resolved", gap["revalidation_reason"])
        notices = self.call("GET", path, user=1).json()
        self.assertTrue(notices)
        for answer in notices.values():
            self.assertIn("15", answer["content"])
            self.assertEqual({ref["document_id"] for ref in answer["citations"]}, {current})

    def test_policy_waits_until_every_original_asker_can_read_evidence(self):
        self.use_vectors()
        self.add_department_admin(4, "finance", "财务部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id IN (1,3)")
        for room in ("mine", "other"):
            self.seed("报销几天内提交？", room=room, level="low", action="refuse", department="财务部")
        self.call("PATCH", "/api/admin/users/3/department", 204, json={"department": "销售部"})
        self.add_document("department-policy", department="财务部")
        self.scan()
        gap, = self.list_gaps(user=4)
        self.assertEqual((gap["frequency"], gap["revalidation_result"]), (2, "failed"))
        for room, user in (("mine", 1), ("other", 3)):
            self.assertFalse(self.call("GET", f"/api/conversations/{room}/gap-resolutions", user=user).json())
        self.add_document("public-policy")
        self.scan()
        gap, = self.list_gaps(user=4)
        self.assertEqual(gap["status"], "resolved", gap["revalidation_reason"])
        for room, user in (("mine", 1), ("other", 3)):
            notice, = self.call("GET", f"/api/conversations/{room}/gap-resolutions", user=user).json().values()
            self.assertIn("7", notice["content"])
            if user == 3:
                self.assertTrue(all(ref["document_id"] == "public-policy" for ref in notice["citations"]))

    def test_managed_library_batch_policy_delivers_after_publication(self):
        self.use_vectors()
        self.add_department_admin(4, "finance", "财务部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
        answer = self.seed("报销几天内提交？", level="low", action="refuse", department="财务部")
        self.enterContext(patch.object(main.app.state, "cutover_mode", "new", create=True))
        uploads = {"files": ("全员制度.txt", "发票报销须在 7 天内提交。".encode(), "text/plain")}
        doc, = self.call("POST", "/api/kbs/kb/documents/batch", 202, files=uploads,
                         data={"file_access": json.dumps([{"classification": "shared"}])}).json()
        with db.connect() as conn, freshness.write_transaction(conn):
            source = index_publish.load_source(conn, *index_runtime.claim(conn))
        prepared = index_publish.prepare_vectors(source, store=rag.vector_store(),
                                                 embed_documents=rag.embeddings().embed_documents)
        with db.connect() as conn, freshness.write_transaction(conn):
            index_publish.publish(conn, prepared)
        self.scan()
        gap, = self.list_gaps(user=4)
        self.assertEqual(gap["status"], "resolved", gap["revalidation_reason"])
        notice = self.call("GET", "/api/conversations/mine/gap-resolutions", user=1).json()[str(answer)]
        self.assertEqual(notice["citations"][0]["document_id"], doc["id"])

    def test_old_mixed_gap_splits_without_sharing_notes_or_other_base_work(self):
        self.add_department_admin(4, "finance", "财务部")
        self.add_department_admin(5, "sales", "销售部")
        question = "出差报销最晚几天提交？"
        one = self.seed(question, level="low", action="clarify", department="财务部")
        two = self.seed(question, room="other", level="low", action="clarify", department="销售部")
        self.scan()
        old, = self.list_gaps()
        with db.connect() as conn:
            conn.execute("UPDATE knowledge_gaps SET note='历史混合备注',revision=3 WHERE id=?", (old["id"],))
            conn.execute("UPDATE confidence_events SET disposition='refuse' WHERE message_id IN (?,?)", (one, two))
            conn.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb2','二号库','','public')")
            conn.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('second',1,'kb2')")
        self.seed(question, room="second", level="low", action="refuse", department="财务部")
        self.scan()
        self.scan()
        self.assertEqual(self.list_gaps(), [])
        finance = self.list_gaps(user=4)
        sales, = self.list_gaps(user=5)
        self.assertEqual(len({r["id"] for r in [*finance, sales]}), 3)
        for item in [*finance, sales]:
            self.assertEqual((item["note"], item["revision"], item["frequency"]), ("", 0, 1))
        self.call("GET", self.base + "/" + old["id"], user=4, status=404)
        with db.connect() as conn:
            archived = conn.execute("SELECT rule_version,note FROM knowledge_gaps WHERE id=?", (old["id"],)).fetchone()
            self.assertEqual(tuple(archived), (gaps.ARCHIVED_RULE, "历史混合备注"))

    def test_department_can_retry_timed_out_replay_and_submit_updated_document(self):
        self.add_department_admin(4, "finance", "财务部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
        self.seed("报销几天内提交？", level="low", action="refuse", department="财务部")
        self.scan()
        gap, = self.list_gaps(user=4)
        self.add_document("finance-proof", department="财务部")
        with patch.object(main, "replay_gap_approval", new_callable=AsyncMock,
                          return_value=(503, main.gap_revalidation.TIMEOUT, [], None, None)):
            self.transition(gap["id"], "submit", 0, user=4, status=503, document_id="finance-proof", note="提交材料")
        failed, = self.list_gaps(user=4)
        self.assertEqual((failed["status"], failed["revalidation_result"]), ("in_review", "failed"))
        self.assertTrue(failed["can_close_manually"])
        self.transition(gap["id"], "approve", 1, status=404)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET version=version+1 WHERE id='finance-proof'")
            doc = dict(conn.execute("SELECT * FROM documents WHERE id='finance-proof'").fetchone())
        rag.index_document(doc)
        self.transition(gap["id"], "submit", 1, user=4, document_id="finance-proof", note="提交新版材料")
        result, = self.list_gaps(user=4)
        self.assertEqual((result["status"], result["revalidation_result"], result["resolved_by"]),
                         ("resolved", "passed", "finance"))

    def test_upload_and_review_waits_for_index_then_closes_without_page_or_second_submission(self):
        self.add_department_admin(4, "finance", "财务部")
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=1")
        self.seed("报销几天内提交？", level="low", action="refuse", department="财务部")
        self.scan()
        gap, = self.list_gaps(user=4)
        path = self.base + "/" + gap["id"] + "/documents"
        fields = {"kb_id": "kb", "auto_review": "true", "revision": 0}
        upload = {"file": ("报销时限.txt", "发票报销须在 7 天内提交。".encode(), "text/plain")}
        doc_id = self.call("POST", path, 202, user=4, data=fields, files=upload).json()["id"]
        self.call("POST", path, 409, user=4, data=fields, files=upload)
        self.scan()
        waiting, = self.list_gaps(user=4)
        self.assertEqual(waiting["auto_review"]["phase"], "indexing")
        self.assertIsNone(waiting["resolved_by"])
        # Install the fixture vector store, then publish the actual uploaded document.
        self.add_document("fixture", department="销售部")
        with db.connect() as conn:
            doc = dict(conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone())
        chunks = rag.index_document(doc)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET status='ready',source_indexed=1,chunk_count=? WHERE id=?", (chunks, doc_id))
        self.scan()
        self.scan()
        result, = self.list_gaps(user=4)
        self.assertEqual((result["status"], result["document_id"], result["resolved_by"]), ("resolved", doc_id, "系统"))
        self.assertIsNone(result["auto_review"])

    def test_upload_index_failure_and_permission_loss_return_to_department(self):
        self.add_department_admin(4, "finance", "财务部")
        self.seed("报销几天内提交？", level="low", action="refuse", department="财务部")
        self.scan()
        item, = self.list_gaps(user=4)
        path = self.base + "/" + item["id"] + "/documents"
        upload = {"file": ("时限.txt", "报销须在七天内提交。".encode(), "text/plain")}
        data = {"kb_id": "kb", "auto_review": "true", "revision": item["revision"]}
        doc_id = self.call("POST", path, 202, user=4, data=data, files=upload).json()["id"]
        with db.connect() as conn:
            conn.execute("UPDATE documents SET status='failed' WHERE id=?", (doc_id,))
        with patch.object(main, "replay_gap_approval", new_callable=AsyncMock) as replay:
            self.scan()
            failed, = self.list_gaps(user=4)
            self.assertIn("索引失败", failed["revalidation_reason"])
            self.scan()
            self.scan()
            with db.connect() as conn:
                recipients = [r[0] for r in conn.execute("""SELECT recipient FROM closure_alerts
                    WHERE source_id=? AND level='needs_attention'""", (item["id"],))]
            self.assertEqual(recipients, ["finance"])
            self.assertIsNone(failed["auto_review"])
            data["revision"] = failed["revision"]
            self.call("POST", path, 202, user=4, data=data, files=upload)
            with db.connect() as conn:
                conn.execute("UPDATE users SET department='销售部' WHERE id=4")
            self.scan()
            self.add_department_admin(5, "finance2", "财务部")
            returned, = self.list_gaps(user=5)
            self.assertEqual(returned["status"], "pending")
            self.assertIn("权限", returned["revalidation_reason"])
            self.assertEqual(self.list_gaps(), [])
            replay.assert_not_awaited()

    def test_new_question_during_background_replay_invalidates_success(self):
        self.add_department_admin(4, "finance", "财务部")
        question = "报销几天内提交？"
        self.seed(question, level="low", action="refuse", department="财务部")
        self.scan()
        gap, = self.list_gaps(user=4)
        self.add_document("proof")
        with db.connect() as conn:
            gap_jobs.enqueue(conn, gap["id"], "upload", [{"id": "proof", "kb_id": "kb", "version": 1}], 4)
        async def receive_new_question(plan):
            self.assertEqual(len(plan["cases"]), 1)
            self.seed("报销发票过期最晚几天补交？", level="low", action="refuse", department="财务部")
            return 204, None, [{"document_id": "proof", "chunk_id": "example", "kb_id": "kb", "version": 1}], None, None
        with patch.object(main, "replay_gap_approval", side_effect=receive_new_question):
            self.scan()
        pending, = self.list_gaps(user=4)
        self.assertEqual((pending["status"], pending["frequency"]), ("in_review", 2))
        self.assertEqual(pending["auto_review"]["phase"], "review")
        self.assertIsNone(pending["resolved_by"])

    def test_timeout_retries_persist_and_stop_in_department(self):
        self.add_department_admin(4, "finance", "财务部")
        self.seed("报销几天内提交？", level="low", action="refuse", department="财务部")
        self.scan()
        gap, = self.list_gaps(user=4)
        self.add_document("public-proof")
        timeout = (503, main.gap_revalidation.TIMEOUT, [], None, None)
        with patch.object(main, "replay_gap_approval", new_callable=AsyncMock, return_value=timeout) as replay:
            self.transition(gap["id"], "submit", 0, user=4, status=503, document_id="public-proof", note="核验")
            self.scan()
            self.assertEqual(replay.await_count, 1)
            for count in range(len(gap_jobs.RETRY_DELAYS)):
                job = self.list_gaps(user=4)[0]["auto_review"]
                self.assertEqual((job["phase"], job["retries"]), ("retry", count))
                with patch.object(gap_jobs, "time_now", return_value=job["due"]):
                    self.scan()
                if count + 1 < len(gap_jobs.RETRY_DELAYS):
                    next_job = self.list_gaps(user=4)[0]["auto_review"]
                    self.assertEqual(next_job["due"] - job["due"], gap_jobs.RETRY_DELAYS[count + 1])
            self.scan()
            self.assertEqual(replay.await_count, 4)
        item, = self.list_gaps(user=4)
        self.assertEqual((item["auto_review"]["phase"], item["status"]), ("exhausted", "in_review"))
        self.assertEqual(self.list_gaps(), [])
        self.assertFalse(any(x["id"] == item["id"] for x in self.call("GET", "/api/closure/deadlines").json()))

    def test_downvote_only_and_foreign_conversation(self):
        answer = self.seed("VPN 如何开通？", level="high", action="answer", department="技术部")
        self.vote(answer, user=3, status=404)
        self.vote(answer)
        self.assertEqual(self.refresh()["occurrences"], 1)
        self.assertEqual(self.list_gaps()[0]["sources"], {"downvote": 1})
        self.vote(answer, vote=False)
        self.assertEqual(self.refresh()["occurrences"], 0)
        self.assertEqual(self.list_gaps(), [])

    def test_legacy_sources_and_failed_attempts(self):
        self.seed("报销截止时间是多久？", level="low", action="clarify", legacy=True)
        self.seed("报销申请最晚何时提交？", citation_status="unverified", when=None)
        self.seed("报销需要哪些材料？", level="low", action="handoff", department="运营部")
        self.seed("VPN 怎么开通？", level="low", action="cancelled", state="cancelled", status="failed")
        self.seed("VPN 如何接入？", level=None, action="failed", state="failed", status="failed")
        self.add_department_admin(4, "finance", "财务部")
        self.add_department_admin(5, "operations", "运营部")
        self.assertEqual(self.refresh(), {"gaps": 1, "occurrences": 1})
        shared, = self.list_gaps()
        self.assertEqual(shared["sources"], {"low_confidence": 1})
        legacy, = [g for g in self.list_gaps(user=4) if g["department_only"]]
        self.assertEqual((legacy["topic"], legacy["frequency"]), ("报销提交时限", 1))
        owned, = self.list_gaps(user=5)
        self.assertEqual(owned["departments"], ["运营部"])

    def add_department_admin(self, user_id, username, department):
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(?,?, 'unused','user',?,1)
            """, (user_id, username, department))

    def use_vectors(self):
        if not hasattr(self, "gap_vectors"):
            self.gap_vectors = WritableVectors()
            self.enterContext(patch.object(rag, "vector_store", side_effect=lambda references=(): FixtureStore(self.gap_vectors, references)))
            embedder = self.enterContext(patch.object(rag, "embeddings")).return_value
            embedder.aembed_query = AsyncMock(return_value=[1., 0.])
            embedder.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]

    def add_document(self, document_id, department=None, status="ready", classification="shared", kb="kb"):
        self.use_vectors()
        content = "备份保留 30 天，其他部门内部细节适用同一保留时限。" if "retention" in document_id else "发票报销须在 7 天内提交。"
        with db.connect() as connection:
            connection.execute("""
                INSERT INTO documents(id,kb_id,filename,status,content,classification,department,source_indexed)
                VALUES(?,?,?,?,?,?,?,?)
            """, (document_id, kb, document_id + ".txt", status, content.encode(), classification, department, int(status == "ready")))
            document = connection.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        if status == "ready":
            rag.index_document(dict(document))

    def transition(self, gap_id, action, revision, *, user=2, status=204, **fields):
        return self.call("PATCH", self.base + "/" + gap_id, status, user=user,
                         json={"action": action, "revision": revision, **fields})

    def test_department_ownership_and_review_reopens_after_recurrence(self):
        self.add_department_admin(4, "ops_admin", "运维部")
        self.add_department_admin(5, "hr_admin", "人力资源部")
        self.seed("备份保留多久？", level="low", action="clarify", department="运维部")
        self.seed("备份保留多少天？其他部门内部细节", level="low", action="clarify", department="财务部")
        self.seed("入职培训需要多久？", level="low", action="clarify", department="人力资源部")
        self.refresh()
        response = self.call("GET", self.base, user=4, params={"owner": "人力资源部", "department": "财务部"})
        gap, = response.json()["items"]
        gap_id = gap["id"]
        self.assertEqual(gap["owner_department"], "运维部")
        self.assertEqual(gap["responsible_accounts"], ["ops_admin"])
        self.assertEqual(gap["samples"], ["备份保留多久?"])
        self.assertNotIn("内部细节", self.call("GET", self.base + "/export", user=4).text)
        self.call("GET", "/api/admin/users", 403, user=4)
        self.call("GET", self.base + f"/{gap_id}/documents", 404, user=5)
        self.transition(gap_id, "start", 0, user=5, status=404)
        self.transition(gap_id, "start", 0, status=403)
        self.transition(gap_id, "start", 0, user=4)
        self.transition(gap_id, "submit", 0, user=4, status=409, note="旧版本操作")
        self.transition(gap_id, "submit", 1, user=4, status=422, note="缺少文档")
        self.add_document("other-dept", "财务部")
        self.add_document("pending-document", "运维部", status="queued")
        self.add_document("private", classification="restricted")
        for document_id in ("other-dept", "pending-document", "private"):
            self.transition(gap_id, "submit", 1, user=4, status=409, note="无效补充", document_id=document_id)
        result = self.call("POST", self.base + f"/{gap_id}/documents", 202, user=4,
                           data={"kb_id": "kb", "department": "财务部", "classification": "restricted"},
                           files={"file": ("retention.md", b"# Retention", "text/markdown")}).json()
        with db.connect() as connection:
            document = connection.execute("SELECT department,classification,status FROM documents WHERE id=?",
                                          (result["id"],)).fetchone()
            self.assertEqual(tuple(document), ("运维部", "shared", "queued"))
            connection.execute("UPDATE documents SET status='ready',source_indexed=1 WHERE id=?", (result["id"],))
        options = self.call("GET", self.base + f"/{gap_id}/documents", user=4).json()
        self.assertTrue(options["knowledge_bases"][0]["requires_public"])
        rejection = self.transition(gap_id, "submit", 1, user=4, status=422, note="补充备份保留期限", document_id=result["id"])
        self.assertIn("全员", rejection.json()["detail"])
        self.add_document("public-retention")
        self.transition(gap_id, "submit", 1, user=4, note="补充公开版", document_id="public-retention")
        self.transition(gap_id, "approve", 2, user=4, status=403, note="无复核权限")
        self.transition(gap_id, "return", 2, note="请补充复测说明")
        self.assertEqual(self.call("GET", self.base + "/" + gap_id).json()["assigned_username"], "ops_admin")
        self.transition(gap_id, "submit", 3, user=4, note="补充公开版", document_id="public-retention")
        with patch.object(gaps, "timestamp", return_value="2026-01-02T00:00:00.000Z"):
            self.transition(gap_id, "approve", 4, note="复测问答返回更新后的保留时限")
        row, = self.list_gaps(status="resolved")
        self.assertEqual((row["document_id"], row["submitted_by"], row["updated_by"]),
                         ("public-retention", "ops_admin", "admin"))
        self.seed("备份保留多少天？", level="low", action="clarify", when="2026-01-03T03:00:00.000Z", department="运维部")
        self.refresh()
        self.refresh()
        row, = self.list_gaps(status="pending", owner="运维部")
        self.assertEqual((row["frequency"], row["new_since_closed"], row["updated_by"], row["revision"]), (3, 1, "系统", 6))

    def test_legacy_closure_reopens_once_for_new_occurrence_and_returns_to_owner(self):
        self.add_department_admin(4, "office_admin", "行政部")
        question = "会议室如何预订并签到？"
        self.seed(question, level="low", department="行政部")
        self.refresh()
        gap, = self.list_gaps()
        with db.connect() as connection:
            connection.execute("""UPDATE knowledge_gaps SET status='resolved',closed_at=?,resolved_by=?
                                  WHERE id=?""", ("2026-01-02T00:00:00.000Z", "运维批量结办", gap["id"]))
        self.refresh()
        self.assertEqual(self.list_gaps(status="resolved")[0]["revision"], 0)
        inbox = "/api/closure/deadlines"
        self.assertFalse(any(row["id"] == gap["id"] for row in self.call("GET", inbox, user=4).json()))
        self.seed(question, level="low", department="行政部", when="2026-01-03T01:00:00.000Z")
        self.refresh()
        self.refresh()
        row, = self.list_gaps(status="pending")
        self.assertEqual((row["revision"], row["new_since_closed"], row["resolved_by"]), (1, 1, "运维批量结办"))
        task, = [row for row in self.call("GET", inbox, user=4).json() if row["id"] == gap["id"]]
        self.assertEqual((task["owner"], task["stage"]), ("office_admin", "待补充"))
        self.transition(gap["id"], "ignore", 1, note="不跟踪这个主题")
        self.seed(question, level="low", department="行政部", when="2099-01-01T00:00:00.000Z")
        self.refresh()
        self.assertEqual(self.list_gaps(status="ignored")[0]["revision"], 2)

    def test_admin_completes_only_listed_deadline_cycles(self):
        self.add_department_admin(4, "office_admin", "行政部")
        question = "会议室如何预订并签到？"
        self.seed(question, level="low", department="行政部")
        self.refresh()
        inbox = "/api/closure/deadlines"
        first, = self.call("GET", inbox).json()
        request = {"keys": [first["completion_key"]]}
        self.seed("请问如何申请 VPN？", level="low")
        self.refresh()
        self.call("POST", inbox + "/complete", user=4, status=403, json=request)
        self.assertEqual(self.call("POST", inbox + "/complete", json=request).json()["completed"], 1)
        self.assertEqual(self.call("POST", inbox + "/complete", json=request).json()["completed"], 0)
        remaining, = self.call("GET", inbox).json()
        self.assertNotEqual(remaining["id"], first["id"])
        owned, = self.call("GET", inbox, user=4).json()
        self.assertEqual((owned["id"], owned["stage"]), (first["id"], "待补充"))
        self.seed(question, level="low", department="行政部", when="2026-01-02T00:00:00.000Z")
        self.refresh()
        updated, = [r for r in self.call("GET", inbox).json() if r["id"] == first["id"]]
        self.assertNotEqual(updated["completion_key"], first["completion_key"])
        self.assertEqual(self.call("POST", inbox + "/complete", json=request).json()["completed"], 0)
        with db.connect() as connection:
            audit, = connection.execute("SELECT actor,target FROM audit_events WHERE action='督办已完成'")
            self.assertEqual(audit["actor"], "admin")
            self.assertIn(first["title"], audit["target"])

    def test_cross_knowledge_base_gap_requires_complete_and_visible_evidence(self):
        self.add_department_admin(4, "finance_admin", "财务部")
        with db.connect() as connection:
            connection.executemany("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES(?,?,'','public')",
                                   [("kb-2", "二号知识库"), ("kb-3", "三号知识库")])
            connection.executemany("INSERT INTO conversations(id,user_id,kb_id) VALUES(?,1,?)",
                                   [("mine-2", "kb-2"), ("mine-3", "kb-3")])
        self.seed("发票报销多久提交？", level="low", action="clarify", department="销售部")
        self.seed("发票报销多久提交？", room="mine-2", level="low", action="clarify", department="销售部")
        self.refresh()
        gap, = self.list_gaps()
        self.add_document("proof-one")
        self.add_document("proof-two-department", department="财务部", kb="kb-2")
        self.add_document("proof-two-public", kb="kb-2")
        rejection = self.transition(gap["id"], "submit", 0, user=4, status=422,
                                    document_id="proof-one", note="光补一号库")
        self.assertIn("二号知识库", rejection.json()["detail"])
        private_refs = ["proof-one", "proof-two-department"]
        rejection = self.transition(gap["id"], "submit", 0, user=4, status=422, document_ids=private_refs, note="补齐资料")
        self.assertIn("二号知识库", rejection.json()["detail"])
        self.transition(gap["id"], "submit", 0, user=4, status=422, request_public_evidence=True,
                        document_ids=["proof-one"], note="仍缺二号库资料")
        self.transition(gap["id"], "submit", 0, user=4, request_public_evidence=True,
                        document_ids=private_refs, note="部门资料已补齐，请复核并补齐二号库公共依据")
        self.refresh()
        awaiting, = self.list_gaps(status="in_review")
        self.assertEqual(awaiting["submitted_by"], "finance_admin")
        self.assertEqual({doc["id"] for doc in awaiting["document_refs"]}, set(private_refs))
        self.transition(gap["id"], "approve", 1, status=422, document_ids=private_refs,
                        request_public_evidence=True, note="公共依据仍未补齐")
        self.transition(gap["id"], "approve", 1, status=422, document_ids=private_refs, note="二号库销售不可见")
        self.transition(gap["id"], "approve", 1, status=422, document_ids=["proof-one"], note="覆盖不全")
        with patch.object(gaps, "timestamp", return_value="2026-01-02T00:00:00.000Z"):
            self.transition(gap["id"], "approve", 1, document_ids=["proof-one", "proof-two-public"], note="各库均已复测")
        item, = self.list_gaps(status="resolved")
        self.assertEqual({ref["kb_id"] for ref in item["document_refs"]}, {"kb", "kb-2"})
        self.seed("发票报销多久提交？", room="mine-3", level="low", action="clarify", department="销售部",
                  when="2025-12-31T03:00:00.000Z")
        self.refresh()
        item, = self.list_gaps(status="pending")
        self.assertIn("未覆盖", item["note"])
        self.assertEqual(item["new_since_closed"], 0)

    def test_department_submits_visible_bases_and_admin_finishes_cross_scope_review(self):
        self.add_department_admin(4, "finance_admin", "财务部")
        with db.connect() as c:
            c.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('private-kb','管理库','','admin')")
            c.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('admin-room',2,'private-kb')")
        for room in ("mine", "admin-room"):
            self.seed("发票报销多久提交？", room=room, level="low", action="clarify", department="财务部")
        self.refresh()
        gap, = self.list_gaps()
        self.add_document("finance-proof")
        self.add_document("admin-proof", kb="private-kb")
        self.transition(gap["id"], "submit", 0, user=4, document_id="finance-proof", note="部门资料已补齐")
        self.transition(gap["id"], "approve", 1, status=422, note="检查所有知识库")
        self.transition(gap["id"], "approve", 1, document_ids=["admin-proof", "finance-proof"], note="全部补齐并复测")
        detail = self.call("GET", self.base + "/" + gap["id"], user=4).json()
        self.assertEqual([ref["id"] for ref in detail["document_refs"]], ["finance-proof"])
        self.assertEqual(detail["document_id"], "finance-proof")

    def test_closed_gap_reopens_when_last_visible_proof_expires(self):
        self.add_department_admin(4, "finance_admin", "财务部")
        self.seed("发票报销多久提交？", level="low", action="clarify", department="销售部")
        self.refresh()
        gap, = self.list_gaps()
        self.add_document("proof-primary")
        self.add_document("proof-alternative")
        self.transition(gap["id"], "submit", 0, user=4, document_ids=["proof-primary", "proof-alternative"], note="补齐资料")
        with patch.object(gaps, "timestamp", return_value="2026-01-02T00:00:00.000Z"):
            self.transition(gap["id"], "approve", 1, note="复测已通过")
        self.call("PATCH", "/api/kbs/kb/documents/proof-primary/access", status=204,
                  json={"classification": "shared", "department": "财务部"})
        self.refresh()
        self.assertEqual(len(self.list_gaps(status="resolved")), 1)
        with db.connect() as connection:
            connection.execute("UPDATE documents SET version=version+1 WHERE id='proof-alternative'")
        self.refresh()
        reopened, = self.list_gaps(status="pending")
        self.assertIn("补充凭证", reopened["note"])
        self.assertEqual((reopened["new_since_closed"], reopened["updated_by"], reopened["revision"]), (0, "系统", 3))
        self.refresh()
        self.assertEqual(self.list_gaps(status="pending")[0]["revision"], 3)

    def test_named_assignee_and_self_supplement(self):
        self.add_department_admin(4, "ops_a", "运维部")
        self.add_department_admin(5, "ops_b", "运维部")
        self.seed("备份保留多久？", level="low", action="clarify", department="财务部")
        self.refresh()
        gap = self.list_gaps()[0]
        gap_id = gap["id"]
        path = self.base + "/" + gap_id + "/documents"
        options = self.call("GET", path).json()
        self.assertEqual([person["username"] for person in options["assignees"]], ["ops_a", "ops_b"])
        self.transition(gap_id, "assign", 0, status=422, department="运维部", assigned_username="member", note="请接手")
        self.transition(gap_id, "assign", 0, department="运维部", assigned_username="ops_b", note="请接手")
        self.assertEqual(self.list_gaps()[0]["responsible_accounts"], ["ops_b"])
        for user, expected in ((4, []), (5, ["ops_b"])):
            tasks = self.call("GET", "/api/closure/deadlines", user=user).json()
            self.assertEqual([task["owner"] for task in tasks if task["id"] == gap_id], expected)
        self.assertFalse(self.call("GET", path, user=4).json()["can_supplement"])
        self.transition(gap_id, "start", 1, user=4, status=403)
        self.transition(gap_id, "start", 1, user=5)
        upload = dict(data={"kb_id": "kb", "revision": 2, "visibility": "public"},
                      files={"file": ("保留期限.txt", "备份保留 30 天。".encode(), "text/plain")})
        self.call("POST", path, 403, user=5, **upload)
        upload["data"]["revision"] = 1
        self.call("POST", path, 409, **upload)
        upload["data"]["revision"] = 2
        doc_id = self.call("POST", path, 202, **upload).json()["id"]
        with db.connect() as conn:
            doc = conn.execute("SELECT department,content FROM documents WHERE id=?", (doc_id,)).fetchone()
            self.assertIsNone(doc["department"])
            self.assertIn("30 天", doc["content"].decode())
        self.transition(gap_id, "submit", 2, status=409, document_id=doc_id, note="等待索引")
        self.add_document("public-retention")
        self.transition(gap_id, "submit", 2, document_id="public-retention")
        review = self.list_gaps()[0]
        self.assertEqual((review["status"], review["submitted_by"], review["revalidation_result"]),
                         ("resolved", "admin", "passed"))
        self.assertTrue(review["revalidation_evidence"])

    def test_admin_can_supplement_unassigned_gap_without_department(self):
        self.seed("怎样种草莓？", level="low", action="clarify", department="财务部")
        self.refresh()
        gap = self.list_gaps()[0]
        self.assertIsNone(gap["owner_department"])
        self.add_document("public-document")
        self.transition(gap["id"], "submit", 0, status=422, document_id="public-document")
        review = self.list_gaps()[0]
        self.assertEqual((review["status"], review["submitted_by"], review["revalidation_result"]),
                         ("in_review", "admin", "failed"))
        self.assertFalse(review["can_close_manually"])
        self.transition(gap["id"], "return", review["revision"], status=409, note="没有部门提交人")
        self.assertEqual(review["document_refs"][0]["id"], "public-document")

    def test_existing_admin_submission_retries_without_a_written_result(self):
        self.seed("备份保留多久？", level="low", action="clarify", department="运维部")
        self.refresh()
        gap = self.list_gaps()[0]
        self.add_document("unrelated")
        self.transition(gap["id"], "submit", 0, status=422, document_id="unrelated")
        self.transition(gap["id"], "approve-manual", 1, status=409, note="资料无关")
        path = self.base + "/" + gap["id"] + "/documents"
        self.call("POST", path, 202, data={"kb_id": "kb", "revision": 1, "visibility": "public"},
                  files={"file": ("备份规则.txt", "备份保留 30 天。".encode(), "text/plain")})
        self.add_document("public-retention")
        self.transition(gap["id"], "approve", 1, document_ids=["public-retention"])
        resolved = self.list_gaps()[0]
        self.assertEqual((resolved["status"], resolved["revalidation_result"]), ("resolved", "passed"))
        self.assertEqual(resolved["document_refs"][0]["id"], "public-retention")

    def test_unclassified_assignment_transfer_and_account_roles(self):
        self.add_department_admin(4, "ops_admin", "运维部")
        self.add_department_admin(5, "hr_admin", "人力资源部")
        self.seed("怎样种草莓，其他部门内部细节？", level="low", action="clarify", department="财务部")
        self.refresh()
        gap, = self.list_gaps()
        self.assertIsNone(gap["owner_department"])
        self.assertEqual(self.list_gaps(unassigned=True)[0]["id"], gap["id"])
        self.transition(gap["id"], "assign", 0, department="运维部", note="请核对适用范围")
        item, = self.call("GET", self.base, user=4).json()["items"]
        self.assertEqual(item["topic"], "待分类问题")
        self.assertEqual(item["samples"], [])
        self.transition(gap["id"], "assign", 1, department="人力资源部", note="转交核对")
        self.call("GET", self.base + f"/{gap['id']}/documents", 404, user=4)
        self.assertEqual(self.call("GET", self.base, user=5).json()["total"], 1)
        self.assertEqual(self.call("GET", "/api/auth/me", user=5).json()["role"], "department_admin")
        self.call("PATCH", "/api/admin/users/5/department", 422, json={"department": None})
        self.call("PATCH", "/api/admin/users/1", 422, json={"role": "department_admin", "active": True})
        headers = self.auth(5)
        self.call("PATCH", "/api/admin/users/5", 204, json={"role": "user", "active": True})
        self.assertEqual(self.client.get(self.base, headers=headers).status_code, 401)
        self.call("GET", self.base, 403, user=5)

    def test_export_filter_redaction_csv_escape_and_permission(self):
        self.seed('=报销要提交哪些"材料",请发到qa-person@example.com或拨打13812345678。密码:demo-private',
                  level="low", action="clarify", department="+财务部")
        self.seed("VPN 怎么开通？", level="low", action="clarify", department="IT")
        self.refresh()
        self.call("GET", self.base + "/export", status=403, user=1)
        response = self.call("GET", self.base + "/export",
                             params={"domain": "财务报销", "department": "+财务部", "status": "pending",
                                     "from_time": "2026-01-01T00:00:00Z", "until_time": "2026-01-02T00:00:00Z"})
        self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("attachment", response.headers["content-disposition"])
        text = response.content.decode("utf-8-sig")
        self.assertNotIn("qa-person", text)
        self.assertNotIn("13812345678", text)
        self.assertNotIn("demo-private", text)
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["频次"], "1")
        self.assertEqual(rows[0]["涉及部门"], "'+财务部")
        self.assertTrue(rows[0]["脱敏问题样例"].startswith("'="))
        self.assertIn('"材料",', rows[0]["脱敏问题样例"])

    def test_taxonomy_separates_topics_and_unknowns(self):
        classify = gaps.classify
        self.assertEqual(classify("出差报销截止时间是多久")[0], classify("报销最晚几天提交")[0])
        self.assertNotEqual(classify("报销期限")[0], classify("报销需要哪些材料")[0])
        self.assertEqual(classify("客户工单首次响应多久")[1], "客户支持")
        self.assertEqual(classify("如何种草莓")[1], "待分类")
        self.assertNotEqual(classify("如何种草莓")[0], classify("如何画彩虹")[0])

    def test_disable_hides_gaps_and_keeps_stage_two(self):
        answer = self.seed("VPN 怎么开通？", level="low", action="refuse")
        with patch.dict(os.environ, {"KB_GAPS_ENABLED": "false"}):
            self.call("GET", self.base, status=404)
            self.vote(answer, status=404)
            who = self.call("GET", "/api/auth/me", user=1).json()
            self.assertFalse(who["gaps_enabled"])
            response = self.call("POST", "/api/conversations/mine/stream", user=1,
                                 json={"content": "VPN 怎么开通？"})
            self.assertIn('"type": "refuse"', response.text)
            self.assertIn('"ticket_id"', response.text)
