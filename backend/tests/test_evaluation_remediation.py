import unittest
from datetime import datetime, timedelta, timezone

import quality_weekly
from threading import Event
from unittest.mock import patch

import db
import evaluation_remediation as remediation
import main
import test_evaluation_history as history


class RemediationTests(unittest.TestCase):
    fixture = history.EvaluationHistoryTests
    setUp = fixture.setUp
    call = fixture.call
    ref = fixture.ref
    sample = fixture.sample
    model = fixture.model
    run_sample = fixture.run_sample

    def failed(self):
        sample = self.sample()
        with patch.object(main, "has_ready_docs", return_value=False):
            self.run_sample(sample)
            self.run_sample(sample)
        return sample, "/api/closure/remediations/"+sample

    def test_assign_submit_failed_retest_repair_and_accept(self):
        sample, base = self.failed()
        def change(action, rev, user=3, status=200, **extra):
            return self.call("POST", base+"/"+action, user=user, status=status,
                             json={"revision":rev,"note":"核实并修正资料","owner_id":1,**extra})
        self.assertEqual(len(self.call("GET",base+"/events",user=3).json()),1)
        change("assign",1)
        self.assertEqual(self.call("GET","/api/closure/remediations",user=2).json(),[])
        self.call("GET",base+"/events",user=2,status=404)
        inbox=self.call("GET","/api/closure/deadlines",user=1).json()
        self.assertTrue(any(x["id"]==sample and x["stage"]=="待整改" for x in inbox))
        change("submit",1,user=1,status=409)
        change("submit",2,user=3,status=403)
        change("submit",2,user=1)
        change("accept",3,status=409)
        with patch.object(main,"has_ready_docs",return_value=False):
            result=change("retest",3).json()
            self.assertTrue(result["failure_reasons"])
        change("submit",4,user=1)
        with self.model(side_effect=RuntimeError("offline")):
            change("retest",5,status=502)
        with self.model():
            result=change("retest",5).json()
            self.assertEqual(result["failure_reasons"],[])
        self.assertEqual(result["sample_id"],sample)
        change("accept",6)
        change("accept",6,status=409)
        events=self.call("GET",base+"/events",user=3).json()
        self.assertEqual([e["stage"] for e in events],["dispatch","assigned","submitted","assigned","submitted","review","closed"])
        self.assertEqual(events[-1]["run_id"],result["run_id"])
        with patch.object(main,"has_ready_docs",return_value=False):
            self.run_sample(sample)
        self.assertEqual(self.call("GET",base+"/events",user=3).json()[-1]["stage"],"dispatch")

    def test_revision_retires_submitted_task_and_preserves_owner_and_events(self):
        sample, base = self.failed()
        self.call("POST", base+"/assign", user=3, json={"revision": 1, "note": "核实", "owner_id": 1})
        self.call("POST", base+"/submit", user=1, json={"revision": 2, "note": "修复完成"})
        revised = self.call("POST", "/api/admin/evaluation-set/"+sample+"/revise", user=3, json={
            "question": "借用期限是多少天？", "expected_action": "answer", "expected_answer": self.quote,
            "citations": [self.ref()], "correction_version": 1,
        }).json()
        self.assertEqual(revised["version"], 2)
        with patch.object(main, "run_system_retest") as retest:
            remediation.run_submitted(Event(), retest)
            retest.assert_not_called()
        self.call("POST", base+"/retest", user=3, json={"revision": 3}, status=409)
        with db.connect() as conn:
            remediation.backfill(conn)
            row = remediation.task(conn, sample)
            self.assertEqual((row["stage"], row["owner_id"], row["submitted_by"]), ("retired", 1, 1))
        events = self.call("GET", base+"/events", user=1).json()
        self.assertEqual([e["stage"] for e in events], ["dispatch", "assigned", "submitted", "retired"])
        self.assertIn("版本 2", events[-1]["note"])
        self.assertEqual(events[-1]["actor"], "系统自动归档")
        inbox = self.call("GET", "/api/closure/deadlines", user=3).json()
        self.assertFalse(any(item["id"] == sample for item in inbox))

    def test_correction_pauses_submitted_task_once_and_notifies_reviewer(self):
        sample, base = self.failed()
        self.call("POST", base+"/assign", user=3, json={"revision":1, "owner_id":2, "note":"核对"})
        self.call("POST", base+"/submit", user=2, json={"revision":2, "note":"已处理"})
        for _ in range(2):
            self.call("PUT", self.path+"/correction", json={"answer":"补充新纠错", "citations":[self.ref()]})
        with db.connect() as conn:
            remediation.backfill(conn)
        events = self.call("GET", base+"/events", user=3).json()
        self.assertEqual([e["stage"] for e in events], ["dispatch","assigned","submitted","paused"])
        self.call("POST", base+"/submit", user=2, json={"revision":4, "note":"已处理"}, status=409)
        with patch.object(main, "run_system_retest") as retest:
            remediation.run_submitted(Event(), retest)
            retest.assert_not_called()
        inbox = self.call("GET", "/api/closure/deadlines", user=3).json()
        self.assertEqual([r["stage"] for r in inbox if r["id"] == sample], ["纠错待复核"])
        case = self.call("GET", "/api/admin/badcases", user=3).json()["items"][0]
        self.call("POST", "/api/admin/badcases/"+case["id"]+"/evaluation", user=3, json={
            "review":{"status":"attributed","cause":"generation_error","expected_updated_at":case["updated_at"]},
            "question":"更新后借用多久？","expected_action":"answer","expected_answer":self.quote,"correction_version":2})
        self.assertEqual(self.call("GET", base+"/events", user=3).json()[-1]["stage"], "retired")
        self.assertFalse(any(r["id"] == sample for r in self.call("GET", "/api/closure/deadlines", user=3).json()))

    def test_weekly_recommendations_compare_valid_weeks_and_count_repairs_not_transfers(self):
        sample = self.sample()
        with self.model():
            self.run_sample(sample)
        with db.connect() as conn:
            conn.execute("UPDATE evaluation_runs SET run_at='2026-12-06T15:59:59.000Z'")
        with patch.object(main, "has_ready_docs", return_value=False):
            self.run_sample(sample)
        with db.connect() as conn:
            start = "2026-12-06T16:00:00.000Z"
            conn.execute("UPDATE evaluation_runs SET run_at=? WHERE run_at<>'2026-12-06T15:59:59.000Z'", (start,))
            for rev, stage in enumerate(["assigned","assigned","submitted","assigned"], 2):
                remediation.event(conn, sample, rev, stage, "admin", "核实")
            conn.execute("UPDATE evaluation_remediation_events SET created_at=?", (start,))
            for i, (topic, rule) in enumerate([("借用期限","v"), ("隐私问题",quality_weekly.gaps.DEPARTMENT_RULE)]):
                conn.execute("""INSERT INTO knowledge_gaps(id,domain,topic,suggested_type,rule_version)
                              VALUES(?,'d',?,'t',?)""", (str(i),topic,rule))
                for msg in range(3+i*3, 6+i*3):
                    conn.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(?,'room','assistant','测试')",(msg,))
                    conn.execute("""INSERT INTO gap_occurrences(conversation_id,answer_message_id,question_message_id,
                        gap_id,department,sample,triggers,first_seen,last_seen)
                        VALUES('room',?,1,?,'财务部','原题内容','[]',?,?)""", (msg,str(i),start,start))
        now = datetime(2026, 12, 13, 16, tzinfo=timezone.utc)
        quality_weekly.generate(now)
        quality_weekly.generate(now)
        report, = self.call("GET","/api/admin/quality-weekly",user=3).json()
        suggestions = report["suggestions"]
        self.assertEqual([s["kind"] for s in suggestions], ["decline","frequent","frequent","repair"])
        self.assertIn("100.0%", suggestions[0]["evidence"])
        self.assertIn("借用期限", suggestions[1]["title"])
        self.assertNotIn("隐私问题", str(report))
        self.assertNotIn("原题内容", str(report))
        self.assertIn("共 2 次", suggestions[-1]["evidence"])

    def test_weekly_report_beijing_boundary_catchup_and_counts(self):
        sample, _ = self.failed()
        with db.connect() as conn:
            conn.execute("UPDATE evaluation_runs SET run_at='2026-12-06T16:00:00.000Z'")
            conn.execute("UPDATE evaluation_remediation_events SET created_at='2026-12-06T16:00:00.000Z'")
            conn.execute("""INSERT INTO knowledge_gaps(id,domain,topic,suggested_type,rule_version)
                VALUES('example','d','example','t','v')""")
            conn.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(3,'room','assistant','资料不足')")
            for msg in (2, 3):
                conn.execute("""INSERT INTO gap_occurrences(conversation_id,answer_message_id,question_message_id,
                    gap_id,department,sample,triggers,first_seen,last_seen)
                    VALUES('room',?,1,'example','财务部','脱敏问题','[]','2026-12-06T16:00:00.000Z','2026-12-07')""", (msg,))
            for who in ("first", "second"):
                conn.execute("""INSERT INTO closure_alerts(kind,source_id,stage,due,recipient,level,created_at)
                    VALUES('评估整改',?,'待派工','100',?,'overdue','2026-12-10T12:00:00Z')""", (sample, who))
        midnight = datetime(2026, 12, 13, 16, tzinfo=timezone.utc)
        quality_weekly.generate(midnight - timedelta(seconds=1))
        quality_weekly.generate(midnight)
        quality_weekly.generate(midnight)
        quality_weekly.generate(midnight + timedelta(days=14))
        path = "/api/admin/quality-weekly"
        self.call("GET", path, user=1, status=403)
        reports = self.call("GET", path, user=3).json()
        self.assertEqual([item["week_start"] for item in reports],
                         ["2026-12-21", "2026-12-14", "2026-12-07", "2026-11-30"])
        week = reports[2]
        self.assertEqual((week["new_gaps"], week["repeated"], week["overdue"]), (1, 1, 1))
        self.assertEqual((week["evaluated"], week["passed"], week["tasks"], week["closed"]), (2, 0, 1, 0))
        self.assertEqual(reports[3]["evaluated"], 0)
        self.assertEqual(week["suggestions"], [])

    def test_grouped_dispatch_and_submission_are_atomic_and_retested_per_sample(self):
        ids = [self.sample(), self.sample(4)]
        with patch.object(main, "has_ready_docs", return_value=False):
            main.run_initial_evaluations(Event())
        base = "/api/closure/remediations"
        group, = self.call("GET", base+"/groups", user=3).json()
        self.assertEqual({item["sample_id"] for item in group["items"]}, set(ids))
        payload = {"items": group["items"], "owner_id": 2, "note": "核对借用制度"}
        self.call("POST", base+"/batch", user=1, status=403, json=payload)
        self.call("POST", base+"/batch", user=3, json=payload)
        self.call("POST", base+"/batch", user=3, status=409, json=payload)
        group, = self.call("GET", base+"/groups", user=2).json()
        self.assertTrue(all(not item["task_title"] for item in group["items"]))
        body = {"items": group["items"], "note": "核对完成"}
        self.call("POST", base+"/batch", user=1, status=403, json=body)
        body["items"][1]["revision"] = 1
        self.call("POST", base+"/batch", user=2, status=409, json=body)
        body["items"][1]["revision"] = 2
        with db.connect() as conn:
            conn.execute("UPDATE evaluation_samples SET cause='citation_error' WHERE id=?", (ids[0],))
        self.call("POST", base+"/batch", user=2, status=409, json=body)
        with db.connect() as conn:
            conn.execute("UPDATE evaluation_samples SET cause='generation_error' WHERE id=?", (ids[0],))
        self.call("POST", base+"/batch", user=2, json=body)
        with self.model() as invoke:
            remediation.run_submitted(Event(), main.run_system_retest)
            self.assertEqual(invoke.call_count, 2)
        self.assertEqual([row["stage"] for row in self.call("GET", base, user=3).json()], ["review", "review"])

    def test_backfill_retires_existing_duplicate_only_once(self):
        sample, base = self.failed()
        with db.connect() as conn:
            conn.execute("""INSERT INTO evaluation_samples(id,badcase_id,version,fingerprint,question,
                expected_action,expected_answer,citations,cause,reviewed_by)
                SELECT 'new',badcase_id,2,'new',question,expected_action,expected_answer,citations,cause,reviewed_by
                FROM evaluation_samples WHERE id=?""", (sample,))
            remediation.backfill(conn)
            remediation.backfill(conn)
        events = self.call("GET", base+"/events", user=3).json()
        self.assertEqual([e["stage"] for e in events], ["dispatch", "retired"])

    def test_unique_department_manager_auto_assignment_and_history_redaction(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id IN (1,2)")
            conn.execute("UPDATE users SET department_admin=1 WHERE id=2")
            conn.execute("UPDATE documents SET department='财务部' WHERE id='public'")
            conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin,active)
                VALUES(4,'inactive','unused','user','财务部',1,0),(5,'other_team','unused','user','销售部',1,1)""")
        sample, base = self.failed()
        with db.connect() as conn:
            remediation.assign_pending(conn)
            owner = remediation.task(conn, sample)
            self.assertEqual((owner["owner_id"], owner["stage"], owner["revision"]), (2, "assigned", 2))
        events = self.call("GET", base+"/events", user=2).json()
        self.assertEqual(events[-1]["actor"], "系统自动派工")
        self.assertIn("public.txt", events[-1]["note"])
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='销售部' WHERE id=2")
        self.assertNotIn("public.txt", self.call("GET", base+"/events", user=2).json()[-1]["note"])

    def test_reassign_disabled_owner_then_escalate_when_last_manager_loses_access(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id IN (1,2)")
            conn.execute("UPDATE users SET department_admin=1 WHERE id=2")
            conn.execute("UPDATE documents SET department='财务部' WHERE id='public'")
        sample, base = self.failed()
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=2")
            conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(4,'backup','unused','user','财务部',1)""")
        remediation.refresh_assignments(Event())
        with db.connect() as conn:
            self.assertEqual(remediation.task(conn, sample)["owner_id"], 4)
            conn.execute("UPDATE users SET department='销售部' WHERE id=4")
        remediation.refresh_assignments(Event())
        remediation.refresh_assignments(Event())
        events = self.call("GET", base+"/events", user=3).json()
        self.assertEqual([item["stage"] for item in events], ["dispatch","assigned","assigned","dispatch"])
        alerts = self.call("GET", "/api/closure/deadlines", user=3).json()
        self.assertTrue(any(item["id"] == sample and item["escalated"] for item in alerts))

    def test_multiple_eligible_people_rank_successful_history_without_dispatching(self):
        sample, base = self.failed()
        self.call("POST", base+"/assign", user=3, json={"revision":1, "owner_id":2, "note":"核对"})
        self.call("POST", base+"/submit", user=2, json={"revision":2, "note":"已处理"})
        with self.model():
            self.call("POST", base+"/retest", user=3, json={"revision":3})
        self.call("POST", base+"/accept", user=3, json={"revision":4, "note":"通过"})
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id IN (1,2)")
            conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(4,'another','unused','user','财务部',1)""")
        new = self.sample(4)
        with patch.object(main, "has_ready_docs", return_value=False):
            main.run_initial_evaluations(Event())
        brief = self.call("GET", "/api/closure/remediations/"+new+"/brief", user=3).json()
        self.assertEqual([person["id"] for person in brief["candidates"]], [2, 4])
        self.assertIn("已验收", brief["candidates"][0]["reason"])
        with db.connect() as conn:
            self.assertEqual(remediation.task(conn, new)["stage"], "dispatch")
            conn.execute("UPDATE users SET active=0 WHERE id=4")
        remediation.refresh_assignments(Event())
        remediation.refresh_assignments(Event())
        with db.connect() as conn:
            assigned = remediation.task(conn, new)
            self.assertEqual((assigned["owner_id"], assigned["revision"]), (2, 2))

    def test_assignment_brief_and_comparison_use_recorded_evidence(self):
        sample, base = self.failed()
        self.call("GET", base+"/brief", user=1, status=403)
        draft = self.call("GET", base+"/brief", user=3).json()
        self.assertIn("设备借用期限", draft["assignment"])
        self.assertEqual(draft["before"]["missing_cited"], ["public.txt · 第 1 段"])
        self.assertEqual(draft["after"], None)
        self.call("POST", base+"/assign", user=3, json={"revision":1,"note":draft["assignment"],"owner_id":2,"uses_brief":True})
        self.assertNotIn("public.txt", self.call("GET",base+"/events",user=2).json()[-1]["note"])
        self.call("POST", base+"/submit", user=2, json={"revision":2,"note":"已更新"})
        with self.model():
            self.call("POST", base+"/retest", user=3, json={"revision":3})
        review = self.call("GET", base+"/brief", user=3).json()
        self.assertEqual(review["after"]["missing_cited"], [])
        self.assertIn("指定证据引用：0/1 → 1/1", review["comparison"])
        self.assertIn("处置：拒答 → 回答", review["acceptance"])
        self.assertEqual(self.call("GET",base+"/events",user=3).json()[-1]["stage"], "review")
        legacy = remediation.result_brief({"expected_count":2,"cited_count":1,"retrieved_count":0,
                                          "expected_action":"answer","actual_action":"refuse"})
        self.assertIn("历史记录", legacy["missing_cited"][0])

    def test_retire_unrunnable_sample_after_requester_disabled(self):
        sample, base = self.failed()
        note = "已核实原提问账号停用"
        self.call("POST",base+"/assign",user=3,json={"revision":1,"owner_id":2,"note":"转交整改"})
        self.call("POST",base+"/submit",user=2,json={"revision":2,"note":"已提交"})
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=1")
        self.call("POST",base+"/retest",user=3,status=409,json={"revision":3})
        self.call("POST",base+"/retire",user=2,status=403,json={"revision":3,"note":note})
        self.call("POST",base+"/retire",user=3,json={"revision":3,"note":note})
        self.call("POST",base+"/retire",user=3,status=409,json={"revision":3,"note":note})
        event = self.call("GET",base+"/events",user=3).json()[-1]
        self.assertEqual((event["stage"],event["note"]),("retired",note))
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=1")
        with patch.object(main,"has_ready_docs",return_value=False):
            self.run_sample(sample)
        self.assertEqual(self.call("GET",base+"/events",user=3).json()[-1]["stage"],"dispatch")

    def test_background_retest_failure_retry_success_and_independent_acceptance(self):
        sample, base = self.failed()
        def change(action, revision, user=3, status=200):
            return self.call("POST", base+"/"+action, user=user, status=status,
                             json={"revision":revision,"note":"核对整改","owner_id":3})
        change("assign",1)
        change("submit",2)
        with patch.object(main,"has_ready_docs",return_value=False):
            remediation.run_submitted(Event(), main.run_system_retest)
        change("submit",4)
        with self.model(side_effect=RuntimeError("offline")) as offline:
            for now in (100, 120, 160, 280):
                with patch.object(remediation, "time", return_value=now):
                    remediation.run_submitted(Event(), main.run_system_retest)
            self.assertEqual(offline.call_count, 3)
        alerts = self.call("GET", "/api/closure/deadlines", user=3).json()
        self.assertTrue(any(item["id"] == sample and item["stage"] == "复测服务异常" for item in alerts))
        with self.model() as model, patch.object(remediation, "time", return_value=520):
            remediation.run_submitted(Event(), main.run_system_retest)
            remediation.run_submitted(Event(), main.run_system_retest)
            self.assertEqual(model.call_count,1)
        events=self.call("GET",base+"/events",user=3).json()
        self.assertEqual([(e["stage"], e["actor"]) for e in events if e["actor"]=="系统自动复测"],
                         [("assigned","系统自动复测"),("review","系统自动复测")])
        change("accept",6,status=403)
        change("return",6,status=403)
        def stages(user):
            rows = self.call("GET", "/api/closure/deadlines", user=user).json()
            return [r["stage"] for r in rows if r["id"] == sample]
        self.assertEqual(stages(3), ["缺少独立验收人"])
        with db.connect() as conn:
            conn.execute("UPDATE users SET role='admin' WHERE id=2")
        self.assertEqual(stages(3), [])
        self.assertEqual(stages(2), ["待验收"])
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=2")
        self.assertEqual(stages(3), ["缺少独立验收人"])
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=2")
        change("accept",6,user=2)
        self.assertEqual(self.call("GET",base+"/events",user=3).json()[-1]["stage"],"closed")

    def test_background_retest_drops_result_after_concurrent_return(self):
        sample, base = self.failed()
        def change(action, revision, user=3):
            self.call("POST",base+"/"+action,user=user,json={"revision":revision,"note":"核实","owner_id":1})
        change("assign",1)
        change("submit",2,1)
        original = main.prepare_evaluation
        def intervene(*args):
            prepared = original(*args)
            change("return",3)
            return prepared
        with self.model(), patch.object(main,"prepare_evaluation",side_effect=intervene):
            remediation.run_submitted(Event(), main.run_system_retest)
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM evaluation_runs WHERE run_by='系统自动复测'").fetchone()[0],0)
            self.assertEqual(remediation.task(conn,sample)["stage"],"assigned")

    def test_self_review_rejected_and_backfill_idempotent(self):
        sample, base=self.failed()
        with db.connect() as conn:
            conn.execute("DELETE FROM evaluation_remediation_events")
            conn.execute("DELETE FROM evaluation_remediations")
            remediation.backfill(conn)
            remediation.backfill(conn)
            self.assertEqual(conn.execute("SELECT count(*) FROM evaluation_remediation_events").fetchone()[0],1)
        for action,rev,status in (("assign",1,200),("submit",2,200),("retest",3,403),("retire",3,409)):
            self.call("POST",base+"/"+action,user=3,status=status,json={"revision":rev,"owner_id":3,"note":"已处理"})
        with db.connect() as conn:
            conn.execute("DELETE FROM conversations WHERE id='room'")
        self.call("POST",base+"/retire",user=3,json={"revision":3,"note":"原样本已删除"})
        self.assertEqual(self.call("GET",base+"/events",user=3).json()[-1]["stage"],"retired")

