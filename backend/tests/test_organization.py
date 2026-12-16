"""Exercise the public routes, live SQL permissions and the deadline scanner."""
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from unittest.mock import patch, AsyncMock

import access
import db
import main
import org_approvals as approvals
import org_schema
import organization
import rag
import test_ontology
import test_business_decisions as business


class OrganizationTests(unittest.TestCase):
    auth = test_ontology.OntologyTests.auth

    def setUp(self):
        test_ontology.OntologyTests.setUp(self)
        with db.connect() as c:
            c.execute("UPDATE gap_occurrences SET first_seen='2026-12-01T00:00:00Z',last_seen='2026-12-01T00:00:00Z'")
            c.executemany("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                    VALUES(?,?,'unused','user',?,?)""", [
                (3, "ops_admin", "运维部", 1), (4, "ops_head", "运维部", 2),
                (5, "fin_head", "财务部", 2), (6, "fin_admin", "财务部", 1),
                (7, "ops_backup", "运维部", 1), (8, "free", None, 0)])
            c.execute("""INSERT INTO knowledge_bases(id,name,description,visibility,department)
                         VALUES('dept','运维规程','','department','运维部')""")

    def req(self, uid, path="desk", method="GET", data=None, status=200, **kwargs):
        url = path if path.startswith("/") else "/api/organization/" + path
        r = self.client.request(method, url, headers=self.auth(uid), json=data, **kwargs)
        self.assertEqual(r.status_code, status, r.text)
        return r.json() if r.content else None

    def act(self, uid, key, revision, action="approve", status=200, **more):
        return self.req(uid, "requests/" + key, "PATCH",
                        dict(revision=revision, action=action, note="办理说明", **more), status)

    def submit(self, **kwargs):
        return self.req(2, "requests", "POST", dict(title="内部标题", details="内部资料", **kwargs), 201)["id"]

    def scan(self, now):
        organization.scan(now)

    def test_single_operator_automatic_routing_still_requires_independent_decisions(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=7")
        key = self.submit()
        item = next(i for i in self.req(2)["items"] if i["id"] == key)
        self.assertEqual((item["stage"], item["executor"], item["revision"]), ("review", 3, 1))
        self.assertEqual([(e["actor"], e["action"]) for e in item["history"]],
                         [("ops", "提交"), ("系统", "自动分派")])
        self.req(4, "grants", "POST", dict(uid=3, duty="business", hours=1), 201)
        self.assertFalse(self.req(5)["items"])
        for uid, action in ((2, "approve"), (3, "accept"), (3, "approve"), (3, "submit")):
            self.act(uid, key, 1, action, 403)
        self.assertEqual(self.act(4, key, 1)["stage"], "execute")
        self.act(4, key, 1, status=409)
        self.assertEqual(self.act(3, key, 2, "submit")["stage"], "verify")
        self.act(3, key, 3, status=403)
        self.assertEqual(self.act(4, key, 3)["stage"], "done")
        with db.connect() as conn:
            self.assertEqual(conn.execute("""SELECT COUNT(*) FROM audit_events WHERE actor='系统'
                AND action='自动分派业务申请' AND target=?""", (key,)).fetchone()[0], 1)

    def test_automatic_routing_exceptions(self):
        def manual(**kwargs):
            key = self.submit(**kwargs)
            item = next(i for i in self.req(2)["items"] if i["id"] == key)
            self.assertEqual((item["stage"], item["executor"]), ("intake", None))
        manual()  # two administrators
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=7")
        manual(peer="财务部", handoff="会签摘要")
        manual(critical=True)
        for uid in (3, 4):
            res = self.req(uid, "requests", "POST", dict(title="自提", details="自提说明"), 201)
            self.assertEqual(res["stage"], "intake")
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=4")
        manual()
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=4")
            conn.execute("UPDATE users SET active=0 WHERE id=3")
        manual()

    def test_lost_automatic_executor_returns_to_intake_once_and_keeps_recusal(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=7")
        key = self.submit()
        before, = self.req(2)["items"]
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=3")
            conn.execute("UPDATE users SET active=1 WHERE id=7")
        self.act(4, key, 1, status=409)
        self.scan(time.time())
        self.scan(time.time())
        item, = self.req(7)["items"]
        self.assertEqual((item["revision"], item["stage"], item["executor"], item["due"]),
                         (2, "intake", None, before["due"]))
        self.assertEqual(item["history"][-1]["previous_executor"], 3)
        self.act(7, key, 2, "accept", executor=7)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=3")
        self.req(4, "grants", "POST", dict(uid=3, duty="business", hours=1), 201)
        self.act(3, key, 3, status=403)
        self.assertEqual(self.act(4, key, 3)["stage"], "execute")

    def test_pending_list_and_scan_use_bounded_queries(self):
        head = access.Scope(access.DEPARTMENT_MANAGER, "运维部")
        operator = access.Scope(access.DEPARTMENT_ADMIN, "运维部")
        self.req(4, "grants", "POST", dict(uid=7, duty="policy", hours=1), 201)
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for number in range(100):
                approvals.create(conn, dict(id=3, username="ops_admin"), operator, "policy", f"样本{number}", "说明")
            now = time.time()
            queries = []
            conn.set_trace_callback(queries.append)
            for uid, scope, maximum in ((4, head, 1), (7, operator, 2)):
                queries.clear()
                items = approvals.listing(conn, {"id": uid}, scope, now)
                self.assertEqual(len(items), 100)
                self.assertTrue(all("approve" in item["actions"] for item in items))
                self.assertLessEqual(len(queries), maximum)
            queries.clear()
            approvals.scan(conn, now)
            self.assertLessEqual(len(queries), 3)
            self.assertTrue(all(q.lstrip().startswith("SELECT") for q in queries))
            conn.set_trace_callback(None)
            # No grant or issuer state can survive across transactions in a process cache.
            conn.execute("UPDATE users SET active=0 WHERE id=4")
        self.assertFalse(self.req(7)["grants"])
        self.assertFalse(any("approve" in item["actions"] for item in self.req(7)["items"]))
        self.scan(time.time())
        self.assertEqual(len(self.req(1)["items"]), 100)

    def test_reassigned_executor_cannot_verify_as_delegate(self):
        key = self.submit()
        self.act(3, key, 1, "accept", executor=7)
        self.act(4, key, 2)
        self.act(3, key, 3, "assign", executor=2)
        self.act(2, key, 4, "submit")
        grant = self.req(4, "grants", "POST", dict(uid=7, duty="business", hours=1), 201)
        work = next(row for row in self.req(7)["items"] if row["id"] == key)
        self.assertNotIn("approve", work["actions"])
        self.act(7, key, 5, status=403)
        self.req(4, "grants/" + grant["id"], "DELETE", status=204)
        self.assertEqual(self.act(4, key, 5)["stage"], "done")

    def test_peer_grant_revocation_and_deadline_use_peer_department(self):
        self.req(1, "departments", "PUT", dict(name="财务部", hours=2))
        key = self.submit(peer="财务部", handoff="预算确认")
        self.act(3, key, 1, "accept", executor=2)
        self.act(4, key, 2)
        grant = self.req(1, "grants", "POST", dict(uid=6, duty="business", hours=1), 201)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=5")
        self.scan(time.time())
        peer, = self.req(6)["items"]
        self.assertTrue(peer["peer_view"])
        self.assertEqual(peer["due"] - peer["updated_at"], 7200)
        self.assertNotIn("内部", str(peer))
        self.req(1, "grants/" + grant["id"], "DELETE", status=204)
        self.act(6, key, 3, status=404)
        now = time.time()
        self.scan(now)
        escalated, = self.req(1)["items"]
        self.assertEqual((escalated["revision"], escalated["due"]), (4, now + 7200))

    def test_scan_rolls_back_only_the_failed_queue(self):
        key = self.submit()
        now = time.time() + 86401
        with db.connect() as conn:
            conn.execute("""UPDATE review_tickets SET status='pending',closed_at=NULL,assignee_id=3,
                updated_at='2020-01-01T00:00:00Z' WHERE id='t'""")

        def fail_after_write(conn, _):
            conn.execute("UPDATE org_requests SET revision=99 WHERE id=?", (key,))
            raise RuntimeError("模拟故障")

        with patch.object(approvals, "scan", fail_after_write), self.assertRaises(ExceptionGroup):
            self.scan(now)
        self.assertEqual(self.req(4)["items"][0]["revision"], 1)
        self.assertTrue(self.req(1)["alerts"])
        with patch.object(organization.operations, "scan", fail_after_write), self.assertRaises(ExceptionGroup):
            self.scan(now)
        self.scan(now)
        self.assertEqual(self.req(4)["items"][0]["revision"], 2)
        self.assertEqual(len(self.req(1)["alerts"]), 1)

    def test_approval_does_not_wait_for_vector_io(self):
        key = self.upload()
        with patch.object(main.app.state, "cutover_mode", "new", create=True), ThreadPoolExecutor(1) as pool:
            with rag.index_lock:
                result = pool.submit(self.act, 4, key, 1).result(timeout=5)
            self.assertEqual(result["stage"], "done")
        with db.connect() as conn:
            task, = conn.execute("""SELECT t.state,d.status FROM document_index_tasks t
                JOIN documents d ON d.id=t.document_id WHERE d.kb_id='dept'""")
            self.assertEqual(tuple(task), ("queued", "queued"))

    def test_existing_request_indexes_repaired_without_changing_rows(self):
        key = self.submit()
        with db.connect() as conn:
            conn.execute("DROP INDEX org_peer_due")
            original = tuple(conn.execute("SELECT * FROM org_requests WHERE id=?", (key,)).fetchone())
        db.init()
        db.init()
        with db.connect() as conn:
            for name, columns in org_schema.REQUEST_INDEXES.items():
                actual = [r[2] for r in conn.execute(f"PRAGMA index_info({name})")]
                self.assertEqual(actual, columns.split(","))
            self.assertEqual(tuple(conn.execute("SELECT * FROM org_requests WHERE id=?", (key,)).fetchone()), original)

    def test_live_roles_and_tree(self):
        self.assertFalse(self.req(2)["people"])
        self.assertNotIn("fin_head", str(self.req(4)["people"]))
        self.req(4, "/api/admin/users", status=403)
        self.req(4, "departments", "PUT", {"name":"测试"}, 403)
        parent = self.req(1, "departments", "PUT", {"name":"集团"})["id"]
        child = self.req(1, "departments", "PUT", dict(name="运维部", parent_id=parent, hours=2))["id"]
        self.req(1, "departments", "PUT", dict(name="集团", parent_id=child), 422)
        body = dict(department="运维部", role="department_admin", previous="user")
        self.req(3, "members/2", "PATCH", body, 403)
        self.req(4, "members/2", "PATCH", dict(body, role="department_manager"), 403)
        self.req(4, "members/6", "PATCH", body, 403)
        self.req(4, "members/2", "PATCH", body, 204)
        self.req(2, status=401)
        self.req(1, "members/7", "PATCH", dict(body, role="department_manager", previous="department_admin"), 204)
        db.init()
        self.assertIn("部门负责人", str(self.req(1, "/api/admin/ontology?kb_id=kb")["links"]))

    def test_business_two_departments_execution_verification(self):
        key = self.submit(peer="财务部", handoff="仅核支付条件")
        self.assertFalse(self.req(1)["items"])
        self.act(3, key, 1, "accept", 422, executor=6)
        self.act(3, key, 1, "accept", executor=2)
        self.act(2, key, 2, status=403)
        self.act(3, key, 2, status=403)
        self.act(4, key, 2)
        self.act(4, key, 2, status=409)
        self.assertFalse(self.req(6)["items"])
        peer = self.req(5)["items"]
        self.assertIn("仅核支付条件", str(peer))
        self.assertNotIn("内部", str(peer))
        self.act(5, key, 3)
        self.assertFalse(self.req(5)["items"])
        self.act(2, key, 4, "submit")
        self.act(2, key, 5, status=403)
        self.assertEqual(self.act(4, key, 5)["stage"], "done")
        self.assertEqual(len(self.req(2, "desk?archived=true")["items"][0]["history"]), 6)
        self.req(8, "requests", "POST", dict(title="a", details="b"), 403)

    def test_deadlines_absence_and_critical(self):
        key = self.submit()
        self.scan(time.time() + 86401)
        self.assertEqual(self.req(4)["items"][0]["escalated"], 1)
        self.scan(time.time() + 172803)
        self.scan(time.time() + 172804)
        self.assertEqual(self.req(1)["items"][0]["revision"], 3)
        self.act(1, key, 3, "accept", executor=2)
        self.act(1, key, 4, status=403)
        self.act(4, key, 4)
        self.submit(critical=True)
        self.assertEqual(self.req(1)["items"][0]["escalated"], 2)
        key = self.submit()
        self.act(3, key, 1, "accept", executor=2)
        with db.connect() as c:
            c.execute("UPDATE users SET active=0 WHERE id=4")
        self.scan(time.time())
        self.assertIn(key, str(self.req(1)["items"]))

    def test_policy_and_proxy_live_expiry(self):
        key = self.upload()
        with db.connect() as c:
            self.assertFalse(c.execute("SELECT id FROM documents WHERE kb_id='dept'").fetchone())
        self.act(3, key, 1, status=403)
        self.act(5, key, 1, status=404)
        self.req(5, "grants", "POST", dict(uid=7,duty="policy",hours=1), 403)
        self.req(4, "grants", "POST", dict(uid=7,duty="policy",hours=1), 201)
        self.assertIn("绝密演练正文", self.req(7,"requests/"+key+"/preview")["content"])
        with db.connect() as c:
            c.execute("UPDATE org_grants SET expires=0")
        self.act(7, key, 1, status=403)
        self.req(4, "grants", "POST", dict(uid=7,duty="policy",hours=1), 201)
        self.act(7, key, 1)
        with db.connect() as c:
            self.assertEqual(tuple(c.execute("SELECT status,department FROM documents WHERE kb_id='dept'").fetchone()),
                             ("queued","运维部"))
        self.req(1, "/api/admin/users/7/department", "PATCH", dict(department="财务部"), 204)
        self.assertFalse(self.req(4)["grants"])

    def upload(self):
        r = self.client.post("/api/organization/policies",headers=self.auth(3), data={"kb_id":"dept"},
                             files={"file":("流程.md","绝密演练正文".encode())})
        self.assertEqual(r.status_code,201,r.text)
        return r.json()["id"]

    def test_model_is_reviewed_and_revalidated(self):
        url = "/api/ontology/domain"
        data = dict(kb_id="dept",revision=0,definition={"types":{"项目":{"代号":{"kind":"text"}}}})
        self.req(3,url,"PUT",dict(data,kb_id="kb"),403)
        self.req(2,url,"PUT",data,403)
        self.req(5,url,"PUT",data,403)
        key = self.req(3,url,"PUT",data)["pending"]
        self.assertEqual(self.req(3,url+"?kb_id=dept")["revision"],0)
        self.assertIn("项目", self.req(4,"requests/"+key+"/preview")["content"])
        self.act(4,key,1)
        self.assertEqual(self.req(3,url+"?kb_id=dept")["revision"],1)
        self.req(3,url,"PUT",data,409)
        self.req(3,"/api/ontology/domain/restore","POST",dict(kb_id="dept",revision=1,target=1),403)
        with db.connect() as c:
            c.execute("UPDATE documents SET kb_id='dept',classification='restricted' WHERE id='doc'")
        self.req(3,url+"?kb_id=dept",status=403)

    def test_gap_requires_independent_department_review(self):
        import gaps
        with db.connect() as c:
            c.execute("""UPDATE knowledge_gaps SET rule_version=?,assigned_username='ops_admin'
                         WHERE id='gap'""", (gaps.DEPARTMENT_RULE,))
        url = "/api/admin/knowledge-gaps/gap"
        self.assertTrue(self.req(3,url+"/documents")["needs_manager"])
        for rev in (0,2):
            self.req(3,url,"PATCH",dict(action="submit",note="补充规程",revision=rev,document_id="doc"),204)
            self.assertIn("青禾设备交接指引",str(self.req(4)["gap_reviews"]))
            self.req(3,url,"PATCH",dict(action="approve",revision=rev+1),403)
            self.req(5,url,"PATCH",dict(action="approve",revision=rev+1),404)
            if not rev:
                self.req(4,url,"PATCH",dict(action="return",revision=1,note="请核对"),204)
        with patch("gap_revalidation.evaluate", AsyncMock(return_value=(204,"",[],[],[]))):
            self.req(4,url,"PATCH",dict(action="approve",revision=3,note="按原权限复验"),204)
        self.assertFalse(self.req(4)["gap_reviews"])

    def test_legacy_evaluation_history_stays_private(self):
        url = "/api/ontology/evaluations"
        body = dict(kb_id="dept",name="仅平台",cases=[dict(id="1",text="巡检如何申请")])
        old = self.req(1,url,"POST",body)
        local = self.req(3,url,"POST",dict(body,name="部门评测"))
        self.assertIsNone(local["previous"])
        self.req(4,url+"/"+old["id"]+"?kb_id=dept",status=404)
        self.assertEqual(self.req(4,url+"/"+local["id"]+"?kb_id=dept"),local)
        self.assertEqual(len(self.req(3,url+"?kb_id=dept")["items"]),1)
        self.assertEqual(len(self.req(1,url+"?kb_id=dept")["items"]),2)

    def test_task_dispatch_and_independent_acceptance(self):
        with db.connect() as c:
            business.insert_doc(c,"运维规则",business.RULES[2][1])
        url = "/api/ontology/"
        rule = self.req(4,url+"work?kb_id=kb")["rules"][0]
        args = dict(kb_id="kb",actual="25",case_ref="M-01",rule_id=rule["rule_id"])
        self.req(3,url+"preview","POST",args,403)
        args["confirmation"] = self.req(4,url+"preview","POST",args)["confirmation"]
        task = self.req(4,url+"dispatch","POST",args)["id"]
        path = url+"tasks/"+task+"?kb_id=kb"
        self.req(3,path,"PATCH",dict(revision=1,action="submit",note="核实完毕"))
        self.req(5,path,"PATCH",dict(revision=2,action="accept",note="确认"),404)
        self.req(4,path,"PATCH",dict(revision=2,action="accept",note="确认"))

    def test_ticket_supervision_escalation_and_transfer(self):
        with db.connect() as c:
            c.execute("""UPDATE review_tickets SET status='pending',closed_at=NULL,assignee_id=3,
                updated_at='2020-01-01T00:00:00Z' WHERE id='t'""")
        self.scan(time.time())
        t = self.req(4)["tickets"][0]
        self.assertTrue(self.req(4)["alerts"])
        self.assertFalse(self.req(5)["alerts"])
        self.req(4,"tickets/t","PATCH",dict(uid=6,revision=t["revision"]),422)
        self.req(4,"tickets/t","PATCH",dict(uid=7,revision=t["revision"]),204)
        self.assertFalse(self.req(4)["alerts"])
        self.assertEqual(self.req(4)["tickets"][0]["assignee_id"],7)

    def test_device_primary_backup_recovery(self):
        self.req(1,"devices/sensor","PUT",dict(department="运维部",primary_id=2,backup_id=7),204)
        with db.connect() as c:
            c.execute("""INSERT INTO environment_alarms(id,device_id,metric,opened_at,reading,threshold_value,location,device_name)
                VALUES('b','sensor','temperature',1,37,35,'演示','点位')""")
            c.execute("UPDATE environment_alarms SET recovered_at=2 WHERE id='a'")
            import environment_work_orders as orders
            orders.opened(c, dict(id="sensor",mode="demo"), "b", 10)
        self.scan(27)
        alarm = self.req(4)["alarms"][0]
        self.assertEqual(alarm["owner"],"ops_backup")
        path = "/api/environment/devices/sensor/alarms/b/work-order"
        self.req(5,path,status=404)
        self.req(3,path,"PATCH",dict(revision=2,action="assign",owner_id=6,note="转派"),422)
        self.req(3,path,"PATCH",dict(revision=2,action="assign",owner_id=2,note="转派"))
        self.req(2,path,"PATCH",dict(revision=3,action="submit",note="已修复",cause="风扇故障"))
        self.req(3,path,"PATCH",dict(revision=5,action="verify"),403)
        self.req(4,path,"PATCH",dict(revision=5,action="verify"),409)
        with db.connect() as c:
            c.execute("UPDATE environment_alarms SET recovered_at=3 WHERE id='b'")
            c.execute("INSERT INTO environment_readings VALUES('sensor',4,25,45)")
        self.assertEqual(self.req(4,path,"PATCH",dict(revision=5,action="verify"))["state"],"closed")

