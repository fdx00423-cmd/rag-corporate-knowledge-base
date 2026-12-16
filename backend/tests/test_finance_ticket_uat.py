"""Finance UAT through HTTP; only model/vector transports are fixtures."""
import unittest
import os
from threading import Event

import gap_jobs
import gaps
from unittest.mock import patch

import closure
import closure_knowledge
import citations
import db
import rag
import main
import review_tickets
import sources
import test_cache


class FinanceTicketUAT(unittest.TestCase):
    quote = '报销材料需要发票、支付凭证和已审批的差旅申请。'
    question = '报销需要哪些材料？'
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask

    def seed_finance_lead(self):
        with db.connect() as c:
            c.execute("UPDATE users SET department='财务部' WHERE id=1")
            c.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                         VALUES(4,'finance_lead','unused','user','财务部',1)""")

            c.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                         VALUES(5,'dev_lead','unused','user','研发部',1)""")

    def limit_to_development(self):
        self.call('PATCH', '/api/kbs/kb', user=3, json={
            'name': '研发知识库', 'visibility': 'department', 'department': '研发部'})

    def create_finance_ticket(self):
        room, answer = self.ask()
        return self.call('POST', f"/api/conversations/{room}/messages/{answer['id']}/review-ticket", status=201).json()

    def collect_and_replay_gaps(self):
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            gaps.refresh(conn)
            gap_jobs.collect_ticket_documents(conn)
        gap_jobs.run(Event(), main.gap_approval_inputs, main.replay_gap_approval)

    def test_unanswered_department_flow_deduplicates_and_retests_as_requester(self):
        self.seed_finance_lead()
        self.raw = '{"segments":[]}'
        room, first = self.ask()
        second_room, second = self.ask()
        ticket = first["disposition"]["ticket"]
        tid = ticket["id"]
        self.assertEqual((ticket["assignee"], ticket["department_only"]), ("finance_lead", 1))
        self.assertEqual(second["disposition"]["ticket_id"], tid)
        for conversation in (room, second_room):
            history = self.call("GET", f"/api/conversations/{conversation}/messages").json()
            self.assertEqual(history[-1]["disposition"]["ticket_id"], tid)
        work = "/api/admin/review-tickets/" + tid
        own = "/api/review-tickets/" + tid
        self.call("PATCH", work, user=4, status=403, json={"action":"escalate", "revision":0})
        self.call("PATCH", work, user=3, status=404, json={"action":"accept", "revision":0})
        self.assertEqual(self.call("GET", "/api/admin/review-tickets", user=3).json()["items"], [])
        self.call("PATCH", work, user=4, status=204, json={"action":"resolve", "result":self.quote, "revision":0})
        self.assertEqual(self.call("GET", own).json()["result"], self.quote)
        closed = self.call("PATCH", own, json={"action":"close","revision":1}).json()
        self.assertEqual(closed["knowledge_stage"], "supplement")
        self.assertFalse(self.call("GET", "/api/closure/reviews", user=3).json())
        publish = {"outcome":"publish","revision":closed["revision"],"note":"已核对","body":self.quote,
                   "audience":"department","department":"财务部"}
        path = "/api/closure/reviews/ticket/" + tid
        self.call("POST", path, user=3, status=403, json=publish)
        self.call("POST", path, user=5, status=403, json=publish)
        self.call("POST", path, user=4, status=422, json=dict(publish, audience="public"))
        doc_id = self.call("POST", path, user=4, json=publish).json()["document_id"]
        with db.connect() as conn:
            document = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            chunk, locator, excerpt, digest, _ = rag.document_parts(document)[0]
            conn.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,?,1,?,?,?)",
                         (chunk, doc_id, locator, excerpt, digest))
            conn.execute("UPDATE documents SET status='ready',source_indexed=1 WHERE id=?", (doc_id,))
            rag.vector_store().fixture.get.return_value = {"ids": [chunk], "documents": [excerpt]}
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='研发部' WHERE id=2")
        self.ask(user=2)
        self.collect_and_replay_gaps()
        self.collect_and_replay_gaps()
        base = "/api/admin/knowledge-gaps"
        finance, = self.call("GET", base, user=4).json()["items"]
        other, = self.call("GET", base, user=5).json()["items"]
        self.assertEqual((finance["status"], finance["frequency"], finance["resolved_by"]), ("resolved", 2, "系统"))
        self.assertEqual(finance["document_id"], doc_id)
        self.assertEqual((other["status"], other["document_refs"], other["auto_review"]), ("pending", [], None))
        closure.retest_department_answers(main.replay_gap_approval)
        closure.retest_department_answers(main.replay_gap_approval)
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_events WHERE target=? AND action='结单原题复测通过'", (tid,)).fetchone()[0], 1)
        self.assertEqual(self.call("GET", own).json()["knowledge_stage"], "ready")
        _, repeated = self.ask()
        self.assertEqual(repeated["citations"][0]["document_id"], doc_id)

    def test_ticket_publication_only_covering_one_original_keeps_department_gap_open(self):
        self.seed_finance_lead()
        self.raw = '{"segments":[]}'
        _, first = self.ask()
        missing_question = "报销丢失发票要提供哪些替代材料？"
        self.ask(missing_question)
        tid = first["disposition"]["ticket_id"]
        self.call("PATCH", "/api/admin/review-tickets/" + tid, user=4, status=204,
                  json={"action": "resolve", "result": self.quote, "revision": 0})
        ticket = self.call("PATCH", "/api/review-tickets/" + tid, json={"action": "close", "revision": 1}).json()
        doc_id = self.call("POST", "/api/closure/reviews/ticket/" + tid, user=4,
                           json={"outcome": "publish", "revision": ticket["revision"], "note": "已核对",
                                 "body": self.quote, "audience": "department", "department": "财务部"}).json()["document_id"]
        with db.connect() as conn:
            document = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            chunk, locator, excerpt, digest, _ = rag.document_parts(document)[0]
            conn.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,?,1,?,?,?)",
                         (chunk, doc_id, locator, excerpt, digest))
            conn.execute("UPDATE documents SET status='ready',source_indexed=1 WHERE id=?", (doc_id,))
            rag.vector_store().fixture.get.return_value = {"ids": [chunk], "documents": [excerpt]}
        self.collect_and_replay_gaps()
        self.collect_and_replay_gaps()
        gap, = self.call("GET", "/api/admin/knowledge-gaps", user=4).json()["items"]
        self.assertEqual((gap["status"], gap["frequency"], gap["revalidation_result"]), ("in_review", 2, "failed"))
        self.assertEqual((gap["revalidation_failure"]["number"], gap["revalidation_failure"]["total"]), (2, 2))
        self.assertIn("丢失发票", gap["revalidation_failure"]["question"])
        self.assertEqual([ref["document_id"] for ref in gap["revalidation_evidence"]], [doc_id])
        self.assertIsNone(gap["auto_review"])

    def test_no_lead_or_overdue_never_escalates_unanswered_question(self):
        self.seed_finance_lead()
        self.call("PATCH", "/api/admin/users/4", user=3, status=204, json={"role":"department_admin","active":False})
        self.raw = '{"segments":[]}'
        with patch.dict(os.environ, RAG_CONFIDENCE_ENABLED="false"):
            _, answer = self.ask()
        ticket = answer["disposition"]["ticket"]
        self.assertEqual((ticket["department"],ticket["assignee"]), ("财务部",None))
        with db.connect() as c:
            c.execute("UPDATE review_tickets SET updated_at='2020-01-01T00:00:00Z' WHERE id=?", (ticket["id"],))
            closure.record_alerts(c, 1900000000)
            recipients = [row[0] for row in c.execute("SELECT recipient FROM closure_alerts WHERE source_id=?", (ticket["id"],))]
            self.assertTrue(recipients)
            self.assertNotIn("总管理员队列", recipients)
        deadlines = self.call("GET", "/api/closure/deadlines", user=3).json()
        self.assertFalse(any(item["id"] == ticket["id"] for item in deadlines))
        alerts = self.call("GET", "/api/closure/alerts", user=3).json()
        self.assertFalse(any(item["source_id"] == ticket["id"] for item in alerts))
        self.call("PATCH", "/api/admin/users/4", user=3, status=204, json={"role":"department_admin","active":True})
        latest = self.call("GET", "/api/review-tickets/" + ticket["id"]).json()
        self.assertEqual(latest["assignee"], "finance_lead")

    def test_department_lead_escalates_private_ticket_then_admin_replies(self):
        self.seed_finance_lead()
        with db.connect() as c:
            c.execute("UPDATE users SET department='研发部' WHERE id=1")
        self.limit_to_development()
        ticket = self.create_finance_ticket()
        self.assertEqual((ticket['department'], ticket['assignee']), ('研发部', 'dev_lead'))
        self.assertEqual(self.call('GET', '/api/admin/review-tickets', user=4).json()['items'], [])
        work = f"/api/admin/review-tickets/{ticket['id']}"
        own = f"/api/review-tickets/{ticket['id']}"
        self.call('PATCH', work, user=3, status=409, json={'action': 'assign', 'revision': 0, 'department': None})
        self.call('PATCH', work, user=5, status=409, json={'action': 'escalate', 'revision': 0})
        self.call('PATCH', work, user=5, status=204, json={'action': 'accept', 'revision': 0})
        self.call('PATCH', work, user=5, status=204, json={'action': 'escalate', 'revision': 1})
        with db.connect() as c:
            review_tickets.backfill(c)
        escalated = self.call('GET', own).json()
        self.assertEqual((escalated['id'], escalated['department'], escalated['assignee'], escalated['status']),
                         (ticket['id'], None, 'admin', 'pending'))
        self.assertEqual(self.call('GET', '/api/admin/review-tickets', user=5).json()['items'], [])
        self.call('PATCH', work, user=3, status=204, json={'action': 'accept', 'revision': 2})
        self.call('PATCH', work, user=3, status=204, json={'action': 'resolve', 'revision': 3, 'result': '报销资料已核对'})
        self.assertEqual(self.call('PATCH', own, json={'action': 'close', 'revision': 4}).json()['status'], 'closed')

    def test_publication_and_review_follow_requester_visibility(self):
        self.seed_finance_lead()
        self.call("PATCH", "/api/kbs/kb", user=3, json={"name":"财务资料","visibility":"department","department":"财务部"})
        ticket = self.create_finance_ticket()
        tid = ticket["id"]
        work = f"/api/admin/review-tickets/{tid}"
        self.call("PATCH", work, user=4, status=204, json={"action":"accept","revision":0})
        self.call("PATCH", work, user=4, status=204, json={"action":"resolve","revision":1,"result":"人工核对完成"})
        self.call("PATCH", f"/api/review-tickets/{tid}", json={"action":"close","revision":2,"knowledge":"publish"})
        path = f"/api/closure/reviews/ticket/{tid}"
        self.call("POST", f"/api/closure/tickets/{tid}/supplement", user=4, status=204, json={"body":self.quote})
        review, = self.call("GET", "/api/closure/reviews", user=3).json()
        payload = {"outcome":"publish","body":"验收知识内容","note":"复核记录","reviewed_at":review["reviewed_at"]}
        self.call("POST", path, user=3, status=422, json=payload)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id=(SELECT id FROM documents WHERE kb_id='kb' LIMIT 1)")
            doc = conn.execute("SELECT id FROM documents WHERE kb_id='kb' AND classification='restricted' LIMIT 1").fetchone()[0]
            conn.execute("UPDATE closure_reviews SET outcome='publish',document_id=? WHERE source_id=?", (doc,tid))
        reviewed = self.call("GET","/api/closure/reviews",user=3).json()
        row = next(item for item in reviewed if item["id"] == tid)
        self.assertEqual((row["requester_department"],row["review_state"],row["requester_blocked"]),("财务部","review",1))
        self.call("POST",path,user=3,json={"outcome":"individual","note":"本次结论只适用于此工单"})

    def test_published_reply_is_searchable_and_answers_the_original_question(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        tid = ticket["id"]
        work = "/api/admin/review-tickets/" + tid
        self.call("PATCH", work, user=4, status=204, json={"action": "accept", "revision": 0})
        self.call("PATCH", work, user=4, status=204, json={"action": "resolve", "revision": 1, "result": "草稿"})
        self.call("PATCH", "/api/review-tickets/" + tid, json={"action": "close", "revision": 2, "knowledge": "publish"})
        search = "/api/kbs/kb/search"
        self.assertEqual(self.call("GET", search, params={"q": self.question}).json(), [])
        path = "/api/closure/reviews/ticket/" + tid
        self.call("POST", f"/api/closure/tickets/{tid}/supplement", user=4, status=204, json={"body":self.quote})
        review, = self.call("GET", "/api/closure/reviews", user=3).json()
        for placeholder in ("测试", "已归档。", " **已处理**\n（测试） ", "ＴＥＳＴ"):
            self.call("POST", path, user=3, status=422, json={
                "outcome": "publish", "body": placeholder, "note": "复核", "audience": "public", "reviewed_at":review["reviewed_at"]})
        answer = "报销需提供发票和支付凭证。"
        doc_id = self.call("POST", "/api/closure/reviews/ticket/" + tid, user=3, json={
            "outcome": "publish", "body": answer, "note": "复核完成", "audience": "department", "department": "财务部",
            "reviewed_at": review["reviewed_at"]
        }).json()["document_id"]
        with db.connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            chunk, locator, excerpt, digest, _ = rag.document_parts(doc)[0]
            conn.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,?,1,?,?,?)",
                         (chunk, doc_id, locator, excerpt, digest))
            conn.execute("UPDATE documents SET status='ready',source_indexed=1 WHERE id=?", (doc_id,))
            conn.execute("UPDATE users SET department='财务部' WHERE id=2")
        rag.vector_store().fixture.get.return_value = {"ids": [chunk], "documents": [answer]}
        self.assertEqual(self.call("GET", search, user=5, params={"q": self.question}).json(), [])
        hit, = self.call("GET", search, user=2, params={"q": self.question}).json()
        self.assertEqual((hit["document_id"], hit["excerpt"]), (doc_id, answer))
        count = self.model_calls
        room, response = self.ask(self.question, user=2)
        self.assertEqual(self.model_calls, count)
        self.assertEqual(response["content"], answer + " [1]")
        self.assertEqual(response["citations"][0]["document_id"], doc_id)
        source = self.call("GET", f"/api/conversations/{room}/messages/{response['id']}/citations/1", user=2).json()
        self.assertEqual(source["match"], answer)
        _, unrelated = self.ask(self.question, user=5)
        self.assertNotIn(answer, unrelated["content"])

    def test_reusable_draft_drops_case_details_and_preserves_policy_conditions(self):
        instruction = "出差结束后须在 15 天内提交报销申请,并附上发票。"
        personal = "张三的工号A8192,手机号13812345678,本次报销350元。"
        self.assertEqual(closure_knowledge.reusable_draft(personal + instruction, "张三"), instruction)
        self.assertEqual(closure_knowledge.reusable_draft(self.quote), self.quote)
        for case in (personal, "特批。" + instruction, "仅限试点城市。" + instruction,
                     "申请人须向王晓敏提交材料。", "请向 finance@example.com 提交材料。"):
            self.assertEqual(closure_knowledge.reusable_draft(case), "")
        self.assertEqual(closure_knowledge.reusable_draft("请向主管提交材料。", "主管"), "")

    def test_suggested_clause_requires_explicit_current_readable_source(self):
        self.seed_finance_lead()
        tid = self.create_finance_ticket()["id"]
        path = "/api/closure/reviews/ticket/" + tid
        with db.connect() as c:
            c.execute("UPDATE review_tickets SET closed_at=updated_at,result=? WHERE id=?", (self.quote, tid))
            c.execute("UPDATE documents SET filename='报销材料.txt' WHERE id='doc'")
            c.execute("INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,department) "
                      "VALUES('hidden','kb','他部材料.txt',?,'ready',1,'研发部')", (self.quote.encode(),))
            c.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) "
                      "SELECT 'hidden-chunk','hidden',version,locator,excerpt,digest FROM document_chunks WHERE chunk_id='chunk'")
        endpoint = path + "/sources?kb_id=kb"
        self.call("GET", endpoint, user=4, status=403)
        self.call("GET", path + "/sources?kb_id=other", user=3, status=422)
        review, = self.call("GET", "/api/closure/reviews", user=3).json()
        self.assertEqual(review["supplement_draft"], self.quote)
        self.assertNotIn("draft_requester", review)
        candidates = self.call("GET", endpoint, user=3).json()
        self.assertEqual([d["id"] for d in candidates["documents"]], ["doc"])
        clause, = candidates["clauses"]
        self.assertEqual((clause["chunk_id"], clause["excerpt"], clause["location"]), ("chunk", self.quote, "第 1 段"))
        self.assertEqual(self.call("GET", clause["preview_url"], user=3).json()["match"], self.quote)
        decision = dict(outcome="existing", note="原文覆盖材料要求", document_id="doc",
                        source_chunk_id="chunk", source_version=1)
        with db.connect() as c:
            self.assertIsNone(c.execute("SELECT outcome FROM closure_reviews WHERE source_id=?", (tid,)).fetchone())
            c.execute("UPDATE documents SET department='研发部' WHERE id='doc'")
        self.call("POST", path, user=3, json=decision, status=422)
        self.assertEqual(self.call("GET", endpoint, user=3).json()["clauses"], [])
        with db.connect() as c:
            c.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
        self.call("POST", path, user=3, json=dict(decision, source_chunk_id="hidden-chunk"), status=409)
        self.call("POST", path, user=3, json=dict(decision, source_version=2), status=409)
        self.call("POST", path, user=3, json=decision)
        review, = self.call("GET", "/api/closure/reviews", user=3).json()
        self.assertEqual((review["source_chunk_id"], review["source_version"], review["review_state"]),
                         ("chunk", 1, "complete"))
        with db.connect() as c:
            c.execute("UPDATE documents SET version=version+1 WHERE id='doc'")
        review, = self.call("GET", "/api/closure/reviews", user=3).json()
        self.assertTrue(review["needs_review"])
        self.assertEqual(self.call("GET", endpoint, user=3).json()["clauses"], [])

        updated = self.quote.replace("支付凭证", "行程单")
        with db.connect() as c:
            c.execute("DELETE FROM document_chunks WHERE document_id='doc'")
            c.execute("UPDATE documents SET content=? WHERE id='doc'", (updated.encode(),))
            doc = c.execute("SELECT * FROM documents WHERE id='doc'").fetchone()
            chunk, locator, excerpt, digest, _ = rag.document_parts(doc)[0]
            c.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,'doc',2,?,?,?)",
                      (chunk, locator, excerpt, digest))
        comparison = self.call("GET", endpoint, user=3).json()["comparison"]
        self.assertEqual((comparison["version"], comparison["excerpt"]), (1, self.quote))
        candidate, = comparison["matches"]
        self.assertEqual("".join(part["after"] for part in candidate["changes"]), updated)
        self.assertTrue(any(part["changed"] for part in candidate["changes"]))
        with db.connect() as c:
            c.execute("UPDATE documents SET department='研发部' WHERE id='doc'")
        hidden = self.call("GET", endpoint, user=3).json()["comparison"]
        self.assertEqual((hidden["excerpt"], hidden["matches"]), (None, []))
        with db.connect() as c:
            c.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
        self.call("POST", path, user=3, json=dict(decision, source_chunk_id=chunk, source_version=2))
        review, = self.call("GET", "/api/closure/reviews", user=3).json()
        self.assertEqual((review["source_version"], review["review_state"]), (2, "complete"))

    def test_separate_dated_edition_reopens_only_after_requester_can_read_it(self):
        self.seed_finance_lead()
        tid = self.create_finance_ticket()["id"]
        path = "/api/closure/reviews/ticket/" + tid
        endpoint = path + "/sources?kb_id=kb"
        def add_edition(conn, doc, date, days, dept):
            sentence = f"发票报销须在 {days} 天内提交。"
            raw = f"制度名称：报销制度\n生效日期：{date}\n\n## 报销期限\n{sentence}"
            conn.execute("INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,department) "
                         "VALUES(?,'kb',?,?,'ready',1,?)", (doc, doc + ".md", raw.encode(), dept))
            record = conn.execute("SELECT * FROM documents WHERE id=?", (doc,)).fetchone()
            for chunk, locator, excerpt, digest, _ in rag.document_parts(record):
                conn.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) "
                             "VALUES(?,?,1,?,?,?)", (chunk, doc, locator, excerpt, digest))
                if sentence in excerpt:
                    clause = chunk
            return clause
        with patch.dict(os.environ, KB_TEMPORAL_APPLICABILITY_ENABLED="true", KB_TEMPORAL_AS_OF="2026-12-11"):
            with db.connect() as c:
                c.execute("UPDATE review_tickets SET closed_at=updated_at,result=?,question=? WHERE id=?",
                          (self.quote, "发票报销期限是几天？", tid))
                first = add_edition(c, "first", "2025-01-01", 7, "财务部")
            self.call("POST", path, user=3, json=dict(outcome="existing", note="已核实", document_id="first",
                      source_chunk_id=first, source_version=1))
            with db.connect() as c:
                second = add_edition(c, "second", "2026-12-01", 15, "研发部")
                closure.reopen_outdated_clauses(c)
            self.assertFalse(self.call("GET", "/api/closure/reviews", user=3).json()[0]["needs_review"])
            with db.connect() as c:
                c.execute("UPDATE documents SET department='财务部' WHERE id='second'")
                closure.reopen_outdated_clauses(c)
                closure.reopen_outdated_clauses(c)
            comparison = self.call("GET", endpoint, user=3).json()["comparison"]
            self.assertIn("7 天", comparison["excerpt"])
            candidate, = comparison["matches"]
            self.assertEqual(candidate["chunk_id"], second)
            self.assertIn("15 天", candidate["excerpt"])
            self.call("POST", path, user=3, json=dict(outcome="existing", note="已确认新版", document_id="second",
                      source_chunk_id=second, source_version=1))
            self.assertFalse(self.call("GET", "/api/closure/reviews", user=3).json()[0]["needs_review"])

    def test_employee_suggestion_stays_actionable_until_review_and_indexing(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        tid = ticket["id"]
        work = "/api/admin/review-tickets/" + tid
        own = "/api/review-tickets/" + tid
        supplement = "/api/closure/tickets/" + tid + "/supplement"
        queue = "/api/admin/review-tickets"
        self.call("PATCH", work, user=4, status=204, json={"action":"accept","revision":0})
        self.call("PATCH", work, user=4, status=204, json={"action":"resolve","revision":1,"result":"王敏的工号是F318。"+self.quote})
        closed = self.call("PATCH", own, json={"action":"close","revision":2,"knowledge":"publish"}).json()
        self.assertEqual((closed["status"], closed["knowledge_stage"]), ("closed","supplement"))
        inbox = "/api/closure/deadlines"
        assigned, = self.call("GET", inbox, user=4).json()
        self.assertEqual((assigned["id"], assigned["title"], assigned["stage"], assigned["owner"]),
                         (tid, self.question.replace("？", "?"), "待部门补充", "finance_lead"))
        for user in (1, 3, 5):
            self.assertEqual(self.call("GET", inbox, user=user).json(), [])
        self.assertEqual(self.call("GET", "/api/closure/reviews", user=3).json(), [])
        self.call("POST", "/api/closure/reviews/ticket/" + tid, user=3, status=409,
                  json={"outcome":"individual","note":"部门尚未提交"})
        self.assertEqual(self.call("GET",queue,user=5,params={"ticket_id":tid}).json()["items"], [])
        with db.connect() as conn:
            manager = {"id":3, "username":"admin"}
            overdue, = closure.deadlines(conn, manager, "admin", assigned["due"])
            self.assertTrue(overdue["overdue"] and overdue["escalated"])
            conn.execute("UPDATE users SET active=0 WHERE id=4")
            fallback, = closure.deadlines(conn, manager, "admin", assigned["due"])
            self.assertEqual((fallback["kind"], fallback["stage"]), ("结单知识复核","待复核"))
            conn.execute("UPDATE users SET active=1 WHERE id=4")
        self.assertEqual([row["id"] for row in self.call("GET",queue,user=4,params={"status":"supplement"}).json()["items"]], [tid])
        draft, = self.call("GET", queue, user=4, params={"ticket_id":tid}).json()["items"]
        self.assertEqual(draft["supplement_draft"], self.quote)
        body = "报销材料包括发票、支付凭证及已审批的差旅申请。"
        self.call("POST",supplement,status=403,json={"body":body})
        self.call("POST",supplement,user=5,status=404,json={"body":body})
        self.call("POST",supplement,user=4,status=422,json={"body":"已处理"})
        self.call("POST",supplement,user=4,status=204,json={"body":body})
        self.call("POST",supplement,user=4,status=409,json={"body":"重复提交"})
        self.assertEqual(self.call("GET",own).json()["knowledge_stage"],"review")
        review, = self.call("GET","/api/closure/reviews",user=3).json()
        self.assertEqual(self.call("GET", inbox, user=4).json(), [])
        target, = self.call("GET", inbox, user=3).json()
        self.assertEqual((target["id"],target["source_kind"],target["stage"]),(tid,"ticket","待复核"))
        with db.connect() as conn:
            overdue, = closure.deadlines(conn, {"id":3,"username":"admin"}, "admin", target["due"])
            self.assertEqual((overdue["overdue"], overdue["escalated"], overdue["reminder"]), (True,False,False))
            closure.record_alerts(conn, target["due"])
            closure.record_alerts(conn, target["due"]+60)
            levels = conn.execute("SELECT level FROM closure_alerts WHERE source_id=? AND stage='待复核'", (tid,)).fetchall()
            self.assertEqual([row[0] for row in levels], ["overdue"])
        self.assertEqual((review["note"],review["outcome"],review["reviewer"]),(body,"submitted","finance_lead"))
        decision = {"outcome":"publish","note":"核对完成","body":body,"audience":"department","department":"财务部"}
        review_path = "/api/closure/reviews/ticket/" + tid
        self.call("POST",review_path,user=3,status=409,json=decision)
        self.call("POST",review_path,user=4,status=403,json=decision)
        doc = self.call("POST",review_path,user=3,json=dict(decision,reviewed_at=review["reviewed_at"])).json()["document_id"]
        self.assertEqual(self.call("GET",own).json()["knowledge_stage"],"indexing")
        with db.connect() as c:
            c.execute("UPDATE documents SET status='ready',source_indexed=1 WHERE id=?", (doc,))
        self.assertEqual(self.call("GET",own).json()["knowledge_stage"],"ready")
        with db.connect() as c:
            c.execute("UPDATE documents SET status='failed',source_indexed=0 WHERE id=?", (doc,))
        self.assertEqual(self.call("GET",own).json()["knowledge_stage"],"review")

    def test_legacy_placeholder_returns_to_review_and_cannot_be_reindexed(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        tid = ticket["id"]
        work = "/api/admin/review-tickets/" + tid
        self.call("PATCH", work, user=4, status=204, json={"action": "accept", "revision": 0})
        self.call("PATCH", work, user=4, status=204, json={"action": "resolve", "revision": 1, "result": "已归档"})
        self.call("PATCH", "/api/review-tickets/" + tid, json={"action": "close", "revision": 2})
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE documents SET filename=?,content=? WHERE id='doc'",
                         (f"工单经验-ticket-{tid}.md", "已归档".encode()))
            conn.execute("UPDATE closure_reviews SET outcome='publish',document_id='doc' WHERE source_id=?", (tid,))
            self.assertIsNone(citations.published_ticket_answer(conn, "kb", "admin", self.question, None))
            closure.reopen_placeholder_reviews(conn, managed=False)
            closure.reopen_placeholder_reviews(conn, managed=False)
            doc = conn.execute("SELECT * FROM documents WHERE id='doc'").fetchone()
            self.assertEqual((doc["status"], doc["source_indexed"]), ("failed", 0))
            with self.assertRaises(sources.DocumentContentError):
                rag.document_parts(doc)
        self.assertEqual(self.call("GET", "/api/kbs/kb/search", params={"q": self.question}).json(), [])
        row, = self.call("GET", "/api/closure/reviews", user=3).json()
        self.assertEqual((row["review_state"], row["result"]), ("review", "已归档"))
        replacement = self.call("POST", "/api/closure/reviews/ticket/" + tid, user=3, json={
            "outcome": "publish", "body": "报销需提供发票和支付凭证。", "note": "已核对依据", "audience": "public"})
        self.assertNotEqual(replacement.json()["document_id"], "doc")

    def test_stream_names_missing_field_in_compound_question(self):
        with patch.dict(os.environ, KB_CONFIDENCE_V2_ENABLED="true"):
            _, response = self.ask("报销的材料和保管期限分别是什么？")
        self.assertIn("发票", response["content"])
        self.assertIn("缺少可核验的依据：保管期限", response["content"])

    def test_visibility_change_reassigns_in_progress_ticket(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        self.assertEqual(ticket['assignee'], 'finance_lead')
        work = f"/api/admin/review-tickets/{ticket['id']}"
        self.call('PATCH', work, user=4, status=204, json={'action': 'accept', 'revision': 0})
        self.limit_to_development()
        queued, = self.call('GET', '/api/admin/review-tickets', user=3).json()['items']
        self.assertEqual((queued['status'], queued['revision'], queued['assignee'], queued['handler']),
                         ('pending', 2, None, None))
        self.assertEqual(self.call('GET', '/api/admin/review-tickets', user=4).json()['items'], [])
        self.call('PATCH', '/api/kbs/kb', user=3, json={'name':'公共资料','visibility':'public'})
        self.assertEqual(self.call('GET', f"/api/review-tickets/{ticket['id']}").json()['assignee'], 'finance_lead')

    def test_startup_repairs_untouched_global_assignment_once(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        with db.connect() as c:
            c.execute("UPDATE review_tickets SET department=NULL,assignee_id=3 WHERE id=?", (ticket['id'],))
            review_tickets.backfill(c)
            review_tickets.backfill(c)
        repaired = self.call('GET', f"/api/review-tickets/{ticket['id']}").json()
        self.assertEqual((repaired['department'], repaired['assignee'], repaired['revision']), ('财务部', 'finance_lead', 1))

    def test_department_without_lead_waits_for_enabled_lead(self):
        self.seed_finance_lead()
        self.call('PATCH', '/api/admin/users/4', user=3, status=204, json={'role':'department_admin','active':False})
        ticket = self.create_finance_ticket()
        self.assertEqual((ticket['department'], ticket['assignee']), ('财务部', None))
        self.call('PATCH', '/api/admin/users/4', user=3, status=204, json={'role':'department_admin','active':True})
        self.assertEqual(self.call('GET', f"/api/review-tickets/{ticket['id']}").json()['assignee'], 'finance_lead')

    def test_promoted_lead_does_not_take_home_queue_to_global_role(self):
        self.seed_finance_lead()
        room, answer = self.ask('资金预测与收支差异跟踪事务')
        ticket = self.call('POST', f"/api/conversations/{room}/messages/{answer['id']}/review-ticket", status=201).json()
        self.assertEqual(ticket['assignee'], 'finance_lead')
        with db.connect() as c:
            c.execute("""INSERT INTO users(username,password_hash,role,department,department_admin)
                         VALUES('finance_backup','unused','user','财务部',1)""")
        self.call('PATCH', '/api/admin/users/4', user=3, status=204, json={'role':'admin','active':True})
        updated = self.call('GET', f"/api/review-tickets/{ticket['id']}").json()
        self.assertEqual((updated['department'], updated['assignee']), ('财务部', 'finance_backup'))

    def test_inactive_employee_confirmation_has_audited_admin_fallback(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        item = ticket["id"]
        path = "/api/admin/review-tickets/" + item
        self.call("PATCH",path,user=4,status=204,json={"action":"accept","revision":0})
        self.call("PATCH",path,user=4,status=204,json={"action":"resolve","revision":1,"result":"已核验"})
        archive = "/api/closure/tickets/"+item+"/archive"
        data = {"note":"业务移交人已核实处理结果"}
        self.call("POST",archive,user=3,status=409,json=data)
        with db.connect() as c:
            c.execute("UPDATE users SET active=0 WHERE id=1")
        self.assertTrue(next(x for x in self.call("GET","/api/closure/deadlines",user=3).json() if x["id"]==item)["can_archive"])
        self.call("POST",archive,user=4,status=403,json=data)
        self.call("POST",archive,user=3,json=data)
        self.call("POST",archive,user=3,status=409,json=data)
        record, = self.call("GET","/api/closure/reviews",user=3).json()
        self.assertEqual(record["archive_note"],data["note"])
        self.assertTrue(record["needs_review"])

    def test_admin_can_archive_when_active_requester_loses_kb_access(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        item = ticket["id"]
        work = "/api/admin/review-tickets/" + item
        self.call("PATCH", work, user=4, status=204, json={"action":"accept","revision":0})
        self.call("PATCH", work, user=4, status=204, json={"action":"resolve","revision":1,"result":"已答复"})
        self.limit_to_development()
        self.call("PATCH", "/api/review-tickets/"+item, status=404, json={"action":"close","revision":2})
        deadline = next(x for x in self.call("GET","/api/closure/deadlines",user=3).json() if x["id"]==item)
        self.assertTrue(deadline["can_archive"] and deadline["escalated"])
        archive = "/api/closure/tickets/"+item+"/archive"
        self.call("POST", archive, user=4, status=403, json={"note":"已核实"})
        self.call("POST", archive, user=3, status=422, json={"note":" "})
        self.call("PATCH", "/api/kbs/kb", user=3, json={"name":"财务资料","visibility":"department","department":"财务部"})
        self.call("POST", archive, user=3, status=409, json={"note":"访问权已恢复"})
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='行政部' WHERE id=1")
        self.call("POST", archive, user=3, json={"note":"已线下确认"})
        self.call("POST", archive, user=3, status=409, json={"note":"重复归档"})
        review, = self.call("GET","/api/closure/reviews",user=3).json()
        self.assertEqual(review["archive_note"],"已线下确认")

    def test_deadline_reminder_escalation_and_access(self):
        self.seed_finance_lead()
        ticket = self.create_finance_ticket()
        with db.connect() as c:
            start = closure.epoch(ticket["updated_at"])
            due = start + 4 * 3600
            closure.record_alerts(c, due - 901)
            self.assertEqual(c.execute("SELECT count(*) FROM closure_alerts").fetchone()[0], 0)
            for now in [due - 900, due - 1, due, due + 70]:
                closure.record_alerts(c, now)
            events = c.execute("SELECT level, recipient FROM closure_alerts ORDER BY created_at,level DESC").fetchall()
            self.assertEqual({tuple(r) for r in events},
                             {("reminder", "finance_lead"), ("escalated", "总管理员队列")})
            self.assertEqual(len(events), 2)
        self.assertEqual(self.call("GET","/api/closure/deadlines",user=2).json(), [])
        self.call("GET","/api/closure/alerts",user=4,status=403)
        self.assertEqual(self.call("GET","/api/closure/deadlines",user=4).json()[0]["id"],ticket["id"])

    def test_employee_finance_reply_return_confirmation_and_idempotency(self):
        with db.connect() as c:
            c.execute("UPDATE users SET department='财务部' WHERE id=1")
            c.executemany('''INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(?,?,'unused','user',?,1)''', [(4, 'finance_lead', '财务部'), (5, 'dev_lead', '研发部')])
        room, answer = self.ask()
        create = f"/api/conversations/{room}/messages/{answer['id']}/review-ticket"
        ticket = self.call('POST', create, status=201).json()
        tid = ticket['id']
        self.assertEqual((ticket['department'], ticket['assignee'], ticket['status']), ('财务部', 'finance_lead', 'pending'))
        self.assertEqual(self.call('POST', create, status=201).json(), ticket)
        path = f'/api/review-tickets/{tid}'
        work = f'/api/admin/review-tickets/{tid}'
        self.call('GET', path, user=2, status=404)
        self.call('PATCH', work, user=1, status=403, json={'action': 'accept', 'revision': 0})
        self.call('PATCH', work, user=5, status=404, json={'action': 'accept', 'revision': 0})
        self.assertEqual(self.call('GET', '/api/admin/review-tickets', user=5).json()['items'], [])
        queued = self.call('GET', '/api/admin/review-tickets', user=4).json()['items']
        self.assertEqual([item['id'] for item in queued], [tid])
        self.call('PATCH', work, user=4, status=204, json={'action': 'accept', 'revision': ticket['revision']})
        accepted = self.call('GET', path).json()
        result = '财务已核对：请补充支付凭证后重新提交。'
        self.call('PATCH', work, user=4, status=204,
                  json={'action': 'resolve', 'revision': accepted['revision'], 'result': result})
        resolved = self.call('GET', path).json()
        self.assertEqual((resolved['status'], resolved['result']), ('resolved', result))
        messages = self.call('GET', f'/api/conversations/{room}/messages').json()
        self.assertEqual(messages[-1]['disposition']['ticket']['result'], result)
        self.call('GET', f'/api/conversations/{room}/messages', user=2, status=404)
        self.call('PATCH', path, json={'action': 'return', 'revision': resolved['revision'], 'note': '还需确认票据格式'})
        returned = self.call('GET', path).json()
        self.assertEqual(returned['status'], 'in_progress')
        self.call('PATCH', work, user=4, status=204,
                  json={'action': 'resolve', 'revision': returned['revision'], 'result': '已确认电子发票可用。'})
        resolved = self.call('GET', path).json()
        closed = self.call('PATCH', path, json={'action': 'close', 'revision': resolved['revision']}).json()
        self.assertEqual(closed['status'], 'closed')
        with db.connect() as c:
            c.execute("DELETE FROM closure_reviews WHERE kind='ticket' AND source_id=?", (tid,))
        deadlines = lambda: [r['id'] for r in self.call('GET', '/api/closure/deadlines', user=3).json()
                             if r['kind'] == '结单知识复核']
        self.assertIn(tid, deadlines())
        path_review = '/api/closure/reviews/ticket/' + tid
        decision = {'outcome':'existing','note':'依据可供原问题复用','document_id':'missing'}
        self.call('POST',path_review,user=3,status=422,json=decision)
        decision['document_id'] = 'doc'
        receipt = self.call('POST',path_review,user=3,json=decision).json()
        self.assertEqual(receipt['document_id'],'doc')
        self.assertNotIn(tid, deadlines())
        with db.connect() as c:
            c.execute("UPDATE documents SET status='indexing',source_indexed=0 WHERE id='doc'")
        waiting = next(row for row in self.call('GET','/api/closure/deadlines',user=3).json() if row['id']==tid)
        self.assertEqual(waiting['stage'], '等待知识入库')
        self.call('POST',path_review,user=3,status=409,json=decision)
        with db.connect() as c:
            c.execute("UPDATE documents SET status='ready' WHERE id='doc'")
        self.assertIn(tid, deadlines())
        self.call('POST',path_review,user=3,status=422,json=decision)
        with db.connect() as c:
            c.execute("UPDATE documents SET source_indexed=1 WHERE id='doc'")
        self.assertNotIn(tid, deadlines())
        with db.connect() as c:
            c.execute("UPDATE documents SET status='failed' WHERE id='doc'")
        self.assertIn(tid, deadlines())
        self.assertEqual(self.call('POST', create, status=201).json()['id'], tid)
        with db.connect() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM review_tickets').fetchone()[0], 1)
        self.call('PATCH', '/api/kbs/kb', user=3, json={'name': 'finance private', 'visibility': 'admin'})
        self.call('GET', path, status=404)
        self.assertEqual(self.call('GET', '/api/admin/review-tickets', user=4).json()['items'], [])
