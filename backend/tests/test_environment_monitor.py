import os
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

import db
import environment_analysis
import environment_monitor
import environment_notices
import environment_work_orders
import main
from env_test_support import signed_request


ROOT = "/api/environment/devices"


class EnvironmentMonitorTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db, "DATA", Path(directory)))
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET": "t" * 48, "KB_SQL_BACKEND": "sqlite"}))
        self.now = time.time()
        self.enterContext(patch.object(environment_monitor, "time", SimpleNamespace(time=lambda: self.now)))
        db.init()
        with db.connect() as connection:
            connection.executemany("INSERT INTO users(id,username,password_hash,role) VALUES(?,?,?,?)", [
                (1, "admin", "unused", "admin"), (2, "staff", "unused", "user"),
            ])
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('ops','环境处理','')")
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def headers(self, user=1):
        token = jwt.encode({"sub": str(user), "exp": int(time.time() + 600)}, os.environ["JWT_SECRET"], algorithm="HS256")
        return {"Authorization": "Bearer " + token}

    def register(self, mode="demo", **settings):
        payload = {"name": "办公室", "location": "演示桌面", "mode": mode, "kb_id": "ops",
                   "temperature_limit": 25, "humidity_limit": 70, "hold_seconds": 4, **settings}
        response = self.client.post(ROOT, headers=self.headers(), json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def sample(self, device_id, temperature=26, humidity=55, key=None):
        suffix = "/telemetry" if key is not None else "/simulate"
        if key is not None:
            return signed_request(self.client,'POST',f'{ROOT}/{device_id}{suffix}',key,device_id,
                                  {'temperature':temperature,'humidity':humidity})
        headers = self.headers()
        return self.client.post(f"{ROOT}/{device_id}{suffix}", headers=headers,
                                json={"temperature": temperature, "humidity": humidity})

    def view(self, device):
        response = self.client.get(f"{ROOT}/{device}", headers=self.headers())
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_live_snapshot_follows_new_device_samples(self):
        device = self.register("live")
        url = f"{ROOT}/{device['id']}"
        def sample(temp):
            result = self.sample(device["id"], temperature=temp, key=device["device_key"])
            self.assertEqual(result.status_code, 200, result.text)

        sample(21)
        first = self.view(device["id"])
        params = {"since_sample": first["device"]["last_seen"]}
        unchanged = self.client.get(url, headers=self.headers(), params=params)
        self.assertEqual((unchanged.status_code, unchanged.content), (204, b""))
        self.assertEqual(self.client.get(url, headers=self.headers(2), params=params).status_code, 403)
        self.now += 3.15
        sample(22)
        updated = self.client.get(url, headers=self.headers(), params=params)
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["readings"][-1]["temperature"], 22)
        self.assertEqual(updated.json()["device"]["last_seen"], self.now)

    def work_order(self, device, alarm, user=1):
        response = self.client.get(f"{ROOT}/{device}/alarms/{alarm}/work-order", headers=self.headers(user))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def transition(self, device, alarm, action, user=1, *, revision=None, **payload):
        if revision is None:
            revision = self.work_order(device, alarm, user)["revision"]
        return self.client.patch(f"{ROOT}/{device}/alarms/{alarm}/work-order", headers=self.headers(user),
                                 json={"action": action, "revision": revision, **payload})

    def test_simulation_deduplicates_alarms_then_resolves_and_recovers(self):
        device = self.register()["id"]
        for seconds in (0, 2):
            self.now += seconds
            self.assertEqual(self.sample(device, humidity=75).json()["alarm_ids"], [])
        self.now += 2
        ids = self.sample(device, humidity=75).json()["alarm_ids"]
        self.assertEqual(len(ids), 2)
        self.now += 2
        self.assertEqual(self.sample(device, humidity=75).json()["alarm_ids"], ids)
        alarm = next(a for a in self.view(device)["alarms"] if a["metric"] == "temperature")
        self.assertEqual(alarm["threshold_value"], 25)
        path = f"{ROOT}/{device}/alarms/{alarm['id']}/resolve"
        dispatched = self.transition(device, alarm["id"], "assign", owner_id=2, note="联系行政检查空调")
        self.assertEqual(dispatched.status_code, 200, dispatched.text)
        self.assertEqual(self.transition(device, alarm["id"], "accept", 2).status_code, 200)
        response = self.client.post(path, headers=self.headers(2), json={"note": "已清洁滤网", "cause": "积灰"})
        self.assertEqual(response.status_code, 200, response.text)
        resolved = response.json()
        self.assertIsNotNone(resolved["resolved_at"])
        self.assertIsNone(resolved["recovered_at"])
        self.assertEqual(resolved["state"], "pending_verification")
        self.assertEqual(self.client.post(path, headers=self.headers(2), json={"note": "另一条"}).status_code, 409)
        self.now += 2
        self.assertEqual(self.sample(device, temperature=25).json()["alarm_ids"], [])
        view = self.view(device)
        self.assertEqual(len(view["alarms"]), 2)
        self.assertTrue(all(a["recovered_at"] == self.now for a in view["alarms"]))
        self.assertEqual(len(view["readings"]), 5)
        self.assertFalse(view["device"]["online"])

    def test_department_inbox_history_independent_read_and_owner_actions(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='运维部' WHERE id=2")
            conn.executemany("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(?,?,'unused','user',?,?)""", [(3,'lead','运维部',1),(4,'otherlead','财务部',1),
                                                     (5,'colleague','运维部',0)])
        device = self.register(hold_seconds=0)["id"]
        alarm = self.sample(device).json()["alarm_ids"][0]
        self.assertEqual(self.transition(device, alarm, "assign", owner_id=2, note="部门派工").status_code, 200)
        path = "/api/environment/notifications"
        def count(user):
            return self.client.get(path+"/unread",headers=self.headers(user)).json()["count"]
        self.assertEqual(self.inbox(3)[0]["owner"], "staff")
        self.assertFalse(self.inbox(3)[0]["mine"])
        self.assertEqual(self.inbox(4), [])
        self.assertEqual(self.inbox(5), [])
        self.assertEqual(self.work_order(device,alarm,3)["actions"], [])
        self.assertEqual(self.transition(device,alarm,"accept",3).status_code,404)
        self.assertEqual(self.client.post(path+"/"+alarm+"/read",headers=self.headers(4)).status_code,404)
        self.assertEqual((count(3),count(2)), (1,1))
        for _ in range(2):
            self.assertEqual(self.client.post(path+"/"+alarm+"/read",headers=self.headers(3)).status_code,204)
        self.assertEqual((count(3),count(2)), (0,1))
        self.assertIsNone(self.inbox(2)[0]["read_at"])
        self.assertEqual(self.transition(device,alarm,"assign",owner_id=5,note="重新派工").status_code, 200)
        self.assertEqual((count(3),count(2)), (1,0))
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='财务部' WHERE id=3")
        self.assertEqual(self.inbox(3), [])
        self.assertEqual(count(3), 0)

    def test_owner_actions_acknowledge_only_current_work_order_notices(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='运维部' WHERE id=2")
            conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                VALUES(3,'lead','unused','user','运维部',1)""")
        device = self.register(hold_seconds=0)["id"]
        self.configure_notifications(device, None)
        alarm = self.sample(device).json()["alarm_ids"][0]

        def check(user, unread):
            rows = self.inbox(user)
            self.assertEqual({row["kind"] for row in rows if row["read_at"] is None}, unread)
            count = self.client.get("/api/environment/notifications/unread", headers=self.headers(user))
            self.assertEqual(count.json(), {"count": len(unread)})

        check(2, {"opened"})
        self.assertEqual(self.transition(device, alarm, "accept", 2).status_code, 200)
        check(2, set())
        self.now += 16
        with db.connect() as conn:
            environment_notices.create_reminders(conn, self.now)
        check(2, {"reminder"})
        submit = {"cause": "回风口堵塞", "note": "已清洁并复测"}
        self.assertEqual(self.transition(device, alarm, "submit", 2, **submit).status_code, 200)
        check(2, set())
        check(3, {"opened", "reminder"})
        self.assertEqual(self.transition(device, alarm, "return", note="请补充测量结果").status_code, 200)
        check(2, {"opened"})
        self.assertEqual(self.transition(device, alarm, "submit", 2, revision=0, **submit).status_code, 409)
        check(2, {"opened"})
        self.assertEqual(self.transition(device, alarm, "submit", 2, **submit).status_code, 200)
        with db.connect() as conn:
            self.assertIsNotNone(conn.execute("SELECT read_at FROM environment_notices WHERE alarm_id=?", (alarm,)).fetchone()[0])
            # Simulate a return notification left unread by an older release.
            conn.execute("UPDATE environment_notices SET read_at=NULL WHERE alarm_id=?", (alarm,))
        check(2, set())
        check(3, {"opened"})

    def test_returned_order_can_be_handed_to_an_active_manager_in_owners_department(self):
        with db.connect() as connection:
            connection.execute("UPDATE users SET department='运维部' WHERE id=2")
            connection.executemany("""INSERT INTO users(id,username,password_hash,role,department,department_admin,active)
                VALUES(?,?,'unused','user',?,?,?)""", [
                (3, 'ops_lead', '运维部', 1, 1), (4, 'finance_lead', '财务部', 1, 1),
                (5, 'ops_staff', '运维部', 0, 1), (6, 'former_lead', '运维部', 1, 0),
            ])
        device = self.register(hold_seconds=0)["id"]
        self.configure_notifications(device)
        alarm = self.sample(device).json()["alarm_ids"][0]
        self.transition(device, alarm, "accept", 2)
        def handoff(owner):
            return self.transition(device, alarm, "handoff_department", 2, owner_id=owner)
        self.assertEqual(handoff(3).status_code, 409)
        self.transition(device, alarm, "submit", 2, cause="待复测", note="已处理")
        self.transition(device, alarm, "return", note="请复测")
        detail = self.work_order(device, alarm, 2)
        self.assertEqual(set(detail["actions"]), {"submit", "handoff_department"})
        self.assertEqual([person["id"] for person in detail["department_managers"]], [3])
        for target in (1, 2, 4, 5, 6):
            self.assertEqual(handoff(target).status_code, 422)
        self.assertEqual(self.work_order(device, alarm, 2)["revision"], detail["revision"])
        result = handoff(3)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["events"][-1]["action"], "handoff_department")
        self.assertEqual(self.inbox(2), [])
        notice = self.inbox(3)[0]
        self.assertEqual((notice["owner"], notice["state"], notice["read_at"]), ("ops_lead", "assigned", None))
        self.assertEqual(self.transition(device, alarm, "accept", 3).status_code, 200)
        self.assertEqual(self.transition(device, alarm, "submit", 3, cause="已排查", note="已复测").status_code, 200)

    def test_work_order_dispatch_handoff_repair_and_verified_closure(self):
        device = self.register(hold_seconds=0)["id"]
        alarm = self.sample(device).json()["alarm_ids"][0]
        queue = "/api/environment/work-orders"
        detail = f"{ROOT}/{device}/alarms/{alarm}/work-order"
        self.assertEqual(self.client.get(queue, headers=self.headers(2)).status_code, 403)
        self.assertEqual(self.client.get(detail, headers=self.headers(2)).status_code, 404)
        self.assertEqual(self.client.get(queue, params={"mode": "live"}, headers=self.headers()).json()["items"], [])
        items = self.client.get(queue, params={"mode": "demo", "attention": True}, headers=self.headers()).json()["items"]
        self.assertEqual([(item["id"], item["state"]) for item in items], [(alarm, "pending_dispatch")])

        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(3,'repair-backup','unused','user')")
        response = self.transition(device, alarm, "assign", owner_id=2, note="分派给维修值班人员")
        self.assertEqual(response.status_code, 200, response.text)
        assigned = response.json()
        self.assertEqual(assigned["state"], "assigned")
        def deadline_times():
            entry, = self.client.get("/api/closure/deadlines", headers=self.headers(2)).json()
            return entry["stage"], entry["started_at"], entry["due"]

        self.assertEqual(deadline_times(), ("待接单", self.now, assigned["deadline_at"]))
        self.assertEqual([item["id"] for item in self.inbox(2)], [alarm])
        self.now += 16
        self.assertTrue(self.work_order(device, alarm)["overdue"])
        self.assertEqual(self.transition(device, alarm, "submit", 2, note="缺少故障原因").status_code, 422)
        self.assertEqual(self.transition(device, alarm, "accept", 2).status_code, 200)
        self.assertEqual(self.transition(device, alarm, "accept", 2, revision=assigned["revision"]).status_code, 409)
        self.assertEqual(deadline_times(), ("待维修", self.now, self.now + 15))
        self.assertEqual(self.inbox(2)[0]["current_action"], "accept")
        self.assertEqual(self.transition(device, alarm, "submit", 2, note="缺少原因").status_code, 422)
        next_order = self.transition(device, alarm, "submit", 2, cause="回风口积灰", note="检查并清洁").json()
        self.assertEqual(next_order["state"], "pending_verification")
        self.assertTrue(next_order["verification_block"])
        self.assertEqual(self.transition(device, alarm, "verify", 2, note="试图验收").status_code, 403)
        self.assertEqual(self.transition(device, alarm, "verify", note="环境仍异常").status_code, 409)
        returned = self.transition(device, alarm, "return", note="排查温控器").json()
        self.assertEqual(returned["state"], "in_progress")
        self.assertEqual(self.inbox(2)[0]["current_action"], "return")
        self.assertIsNone(returned["resolved_at"])
        self.assertEqual(self.inbox(2)[0]["read_at"], None)

        reassigned = self.transition(device, alarm, "assign", owner_id=3, note="原值班已交班").json()
        self.assertEqual(reassigned["state"], "assigned")
        self.assertEqual(self.inbox(2), [])
        self.assertEqual(self.client.get(detail, headers=self.headers(2)).status_code, 404)
        self.assertEqual(self.transition(device, alarm, "accept", 2, revision=reassigned["revision"]).status_code, 404)
        self.assertEqual([item["id"] for item in self.inbox(3)], [alarm])
        self.assertEqual(self.transition(device, alarm, "accept", 3).status_code, 200)
        self.assertEqual(self.transition(device, alarm, "submit", 3, cause="温控器设定异常", note="调整后复测").status_code, 200)
        self.assertEqual(self.inbox(3)[0]["current_action"], "submit")
        report = self.client.get("/api/environment/analysis/repeats", params={"mode": "demo", "min_count": 1},
                                 headers=self.headers()).json()
        self.assertEqual(report["groups"][0]["unresolved_count"], 1)
        self.now += 2
        self.assertEqual(self.sample(device, temperature=24).json()["alarm_ids"], [])
        result = self.transition(device, alarm, "verify", note="恢复读数及现场检查通过")
        self.assertEqual(result.status_code, 200, result.text)
        closed = result.json()
        self.assertEqual(closed["state"], "closed")
        self.assertEqual([event["action"] for event in closed["events"]],
                         ["queue", "assign", "accept", "submit", "return", "assign", "accept", "submit", "verify"])
        self.assertEqual(closed["events"][-1]["measured_value"], 24)
        self.assertEqual(closed["events"][-1]["actor"], "admin")
        self.assertEqual(self.inbox(3)[0]["state"], "closed")
        review_url = "/api/closure/reviews/alarm/" + alarm
        decision = {"outcome": "individual", "note": "验收已记录，本次仅涉及该点位。"}
        self.assertEqual(self.client.post(review_url, headers=self.headers(3), json=decision).status_code, 403)
        self.assertEqual(self.client.post(review_url, headers=self.headers(), json=decision).status_code, 200)
        history = self.client.get("/api/closure/reviews", headers=self.headers()).json()
        self.assertEqual([(r["id"], r["outcome"]) for r in history], [(alarm, "individual")])
        self.assertEqual(self.client.post(review_url, headers=self.headers(), json=decision).status_code, 409)
        self.assertEqual(self.transition(device, alarm, "assign", owner_id=2, note="关闭后禁止重派").status_code, 409)
        report = self.client.get("/api/environment/analysis/repeats", params={"mode": "demo", "min_count": 1},
                                 headers=self.headers()).json()
        self.assertEqual(report["groups"][0]["unresolved_count"], 0)

    def test_waiting_order_is_dispatched_once_and_can_be_submitted_directly(self):
        device = self.register(hold_seconds=0)["id"]
        alarm, = self.sample(device).json()["alarm_ids"]
        self.assertEqual(self.work_order(device, alarm)["state"], "pending_dispatch")
        other_device = self.register(hold_seconds=0)["id"]
        other_alarm, = self.sample(other_device).json()["alarm_ids"]
        self.configure_notifications(device)
        self.configure_notifications(device)
        self.assertEqual(self.work_order(other_device, other_alarm)["state"], "pending_dispatch")
        order = self.work_order(device, alarm, 2)
        self.assertEqual([event["action"] for event in order["events"]], ["queue", "auto_assign"])
        self.assertEqual([item["id"] for item in self.inbox(2)], [alarm])
        args = dict(cause="回风口积灰", note="已清洁回风口")
        self.assertEqual(self.transition(device, alarm, "submit", 1, **args).status_code, 403)
        reply = self.transition(device, alarm, "submit", 2, **args)
        self.assertEqual(reply.status_code, 200, reply.text)
        submitted = reply.json()
        self.assertEqual(submitted["state"], "pending_verification")
        self.assertEqual([e["action"] for e in submitted["events"]][-2:], ["accept", "submit"])
        self.assertEqual(submitted["revision"], order["revision"] + 2)
        self.assertEqual(self.transition(device, alarm, "submit", 2, revision=order["revision"], **args).status_code, 409)
        self.assertEqual(self.transition(device, alarm, "verify").status_code, 409)
        self.now += 2
        self.sample(device, temperature=24)
        closed = self.transition(device, alarm, "verify").json()
        self.assertEqual(closed["state"], "closed")
        evidence = closed["events"][-1]
        self.assertEqual((evidence["actor"], evidence["measured_value"], evidence["measured_at"]), ("admin", 24, self.now))

    def test_recover_only_unaccepted_automatic_orders_with_same_department_owner(self):
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='运维部' WHERE id=2")
            conn.execute("INSERT INTO users(id,username,password_hash,role,department) VALUES(3,'next','unused','user','财务部')")
        device = self.register(hold_seconds=0)["id"]
        self.configure_notifications(device)
        pending, = self.sample(device).json()["alarm_ids"]
        self.now += 2
        self.sample(device, temperature=22)
        self.now += 2
        accepted, = self.sample(device).json()["alarm_ids"]
        self.assertEqual(self.transition(device, accepted, "accept", 2).status_code, 200)
        self.now += 2
        self.sample(device, temperature=22)
        self.now += 2
        manual, = self.sample(device).json()["alarm_ids"]
        self.assertEqual(self.transition(device, manual, "assign", owner_id=3, note="轮班").status_code, 200)
        self.assertEqual(self.transition(device, manual, "assign", owner_id=2, note="指定维修").status_code, 200)
        url = f"{ROOT}/{device}/notification-settings"
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=2")
        self.assertEqual(self.client.put(url, headers=self.headers(), json={"owner_id": 3}).status_code, 200)
        self.assertEqual(self.work_order(device, pending)["owner_id"], 2)
        with db.connect() as conn:
            conn.execute("UPDATE users SET department='运维部' WHERE id=3")
            environment_work_orders.dispatch_waiting(conn, self.now)
            environment_work_orders.dispatch_waiting(conn, self.now)
        order = self.work_order(device, pending)
        self.assertEqual((order["owner_id"], order["revision"]), (3, 2))
        self.assertIn("停用", order["events"][-1]["note"])
        self.assertEqual([item["id"] for item in self.inbox(3)], [pending])
        for alarm in (accepted, manual):
            self.assertEqual(self.work_order(device, alarm)["owner_id"], 2)

    def test_reenabled_configured_owner_collects_waiting_order(self):
        device = self.register(hold_seconds=0)["id"]
        self.configure_notifications(device)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=2")
        alarm, = self.sample(device).json()["alarm_ids"]
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            environment_work_orders.dispatch_waiting(conn, self.now)
            self.assertIsNone(environment_work_orders.order_row(conn, alarm)["owner_id"])
            conn.execute("UPDATE users SET active=1 WHERE id=2")
            environment_work_orders.dispatch_waiting(conn, self.now)
            environment_work_orders.dispatch_waiting(conn, self.now)
        self.assertEqual(self.work_order(device, alarm, 2)["revision"], 2)
        self.assertEqual([item["id"] for item in self.inbox(2)], [alarm])

    def test_alarm_review_keeps_kb_at_closure_and_migrates_prior_evidence(self):
        device = self.register(hold_seconds=0)["id"]
        alarm, = self.sample(device).json()["alarm_ids"]
        for action, user, values in [
            ("assign",1,{"owner_id":2,"note":"派工"}), ("accept",2,{}),
            ("submit",2,{"cause":"温度过高","note":"已恢复"})]:
            result = self.transition(device, alarm, action, user, **values)
            self.assertEqual(result.status_code, 200, result.text)
        self.now += 1
        self.sample(device, temperature=24)
        result = self.transition(device, alarm, "verify", note="复测通过")
        self.assertEqual(result.status_code, 200, result.text)
        with db.connect() as conn:
            conn.execute("UPDATE environment_devices SET kb_id=NULL WHERE id=?", (device,))
            conn.execute("INSERT INTO documents(id,kb_id,filename,content,status,source_indexed) VALUES('proof','ops','依据.md',?,'ready',1)",(b'test',))
        path = "/api/closure/reviews/alarm/"+alarm
        payload = {"outcome":"existing","document_id":"proof","note":"已核实"}
        result = self.client.post(path,headers=self.headers(),json=payload)
        self.assertEqual(result.status_code, 200, result.text)
        with db.connect() as conn:
            conn.execute("DELETE FROM environment_alarm_review_scopes WHERE alarm_id=?", (alarm,))
        db.init()
        db.init()
        row, = self.client.get("/api/closure/reviews",headers=self.headers()).json()
        self.assertEqual((row["kb_id"],row["document_id"],row["review_state"]),("ops","proof","complete"))

    def test_repairer_cannot_verify_own_submission_even_with_admin_role(self):
        device = self.register(hold_seconds=0)["id"]
        alarm = self.sample(device).json()["alarm_ids"][0]
        self.assertEqual(self.transition(device, alarm, "assign", owner_id=1, note="管理员临时代班").status_code, 200)
        self.assertEqual(self.transition(device, alarm, "accept").status_code, 200)
        self.assertEqual(self.transition(device, alarm, "submit", cause="风口受阻", note="已清除遮挡").status_code, 200)
        self.now += 2
        self.sample(device, temperature=24)
        self.assertEqual(self.transition(device, alarm, "verify", note="尝试自己验收").status_code, 403)
        self.assertIn("另一名总管理员", self.work_order(device, alarm)["verification_block"])

    def test_gap_or_threshold_change_resets_hold_timer(self):
        device = self.register()["id"]
        self.assertEqual(self.sample(device).json()["alarm_ids"], [])
        self.now += 20
        self.assertEqual(self.sample(device).json()["alarm_ids"], [])
        settings = {"name": "办公室", "location": "演示桌面", "temperature_limit": 24, "hold_seconds": 4}
        self.now += 3
        response = self.client.put(f"{ROOT}/{device}", headers=self.headers(), json=settings)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.sample(device).json()["alarm_ids"], [])
        self.now += 4
        self.assertEqual(len(self.sample(device).json()["alarm_ids"]), 1)

    def test_bound_temperature_rule_tracks_document_revisions(self):
        catalog = "/api/environment/temperature-rules"
        upload = self.client.post(catalog + "/example", headers=self.headers(), json={"kb_id": "ops"})
        self.assertEqual(upload.status_code, 202)
        rules = self.client.get(catalog, params={"kb_id": "ops"}, headers=self.headers()).json()
        rule = next(r for r in rules if not r["demo_only"])
        doc_id = rule["document_id"]
        point = self.register(mode="live", temperature_rule={"document_id": doc_id, "id": rule["id"]})

        def publish(text, version):
            raw = text.encode()
            with db.connect() as connection:
                connection.execute("UPDATE documents SET version=?,content=?,content_digest=? WHERE id=?",
                                   (version, raw, environment_monitor.digest(text), doc_id))

        def report(temp):
            result = self.sample(point["id"], temperature=temp, key=point["device_key"])
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()["alarm_ids"]

        self.assertEqual(report(32), [])
        self.now += 5
        changed = f"规则名称：{rule['name']}\n温度报警上限：31 ℃\n持续超限时间：3 秒"
        publish(changed, 2)
        updated = self.view(point["id"])["device"]["temperature_rule"]
        self.assertEqual((updated["threshold"], updated["hold_seconds"], updated["version"], updated["stale"]),
                         (31, 3, 2, False))
        self.assertEqual(report(32), [])  # A new threshold starts a fresh timing interval.
        self.now += 3
        self.assertEqual(len(report(32)), 1)
        publish(changed.replace("31 ℃", "35 ℃"), 3)
        self.now += 3
        self.assertEqual(report(32), [])
        snapshot = self.view(point["id"])
        self.assertEqual(snapshot["device"]["temperature_rule"]["threshold"], 35)
        self.assertEqual(snapshot["alarms"][0]["temperature_rule"]["threshold"], 31)
        publish(changed + "\n\n" + changed.replace("31 ℃", "37 ℃"), 4)
        fallback = self.view(point["id"])["device"]["temperature_rule"]
        self.assertTrue(fallback["stale"])
        self.assertEqual(fallback["threshold"], 35)

    def test_example_rules_drive_temperature_only_and_manual_can_be_restored(self):
        catalog = "/api/environment/temperature-rules"
        self.assertEqual(self.client.get(catalog, params={"kb_id": "ops"}, headers=self.headers()).json(), [])
        self.assertEqual(self.client.get(catalog, params={"kb_id": "ops"}, headers=self.headers(2)).status_code, 403)
        self.assertEqual(self.client.post(catalog + "/example", headers=self.headers(2),
                                          json={"kb_id": "ops"}).status_code, 403)
        upload = self.client.post(catalog + "/example", headers=self.headers(), json={"kb_id": "ops"})
        self.assertEqual(upload.status_code, 202, upload.text)
        duplicate = self.client.post(catalog + "/example", headers=self.headers(), json={"kb_id": "ops"})
        self.assertTrue(duplicate.json()["reused"])
        self.assertEqual(duplicate.json()["id"], upload.json()["id"])
        rules = self.client.get(catalog, params={"kb_id": "ops"}, headers=self.headers()).json()
        rule = next(rule for rule in rules if rule["demo_only"])
        self.assertEqual((rule["threshold"], rule["hold_seconds"]), (26, 5))
        self.assertTrue(rule["excerpt"])
        self.assertTrue(rule["location"])
        choice = {key: rule[key] for key in ("id", "document_id")}
        with db.connect() as connection:
            connection.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('other','另一知识库','')")
        device = self.register(temperature_rule=choice)
        self.assertEqual(device["temperature_limit"], 25)
        self.assertEqual(device["temperature_rule"]["id"], rule["id"])
        settings = {"name": "办公室", "location": "演示桌面", "kb_id": "ops", "temperature_limit": 25,
                    "humidity_limit": 70, "hold_seconds": 4, "temperature_rule": choice}
        wrong_book = self.client.put(f"{ROOT}/{device['id']}", headers=self.headers(),
                                     json={**settings, "kb_id": "other"})
        self.assertEqual(wrong_book.status_code, 409, wrong_book.text)
        live = self.client.post(ROOT, headers=self.headers(), json={**settings, "mode": "live"})
        self.assertEqual(live.status_code, 422, live.text)

        device_id = device["id"]
        self.assertEqual(self.sample(device_id, temperature=26, humidity=55).json()["alarm_ids"], [])
        self.now += 2
        self.assertEqual(self.sample(device_id, temperature=29, humidity=75).json()["alarm_ids"], [])
        self.now += 4
        self.assertEqual(len(self.sample(device_id, temperature=29, humidity=75).json()["alarm_ids"]), 1)
        self.now += 1
        self.assertEqual(len(self.sample(device_id, temperature=29, humidity=75).json()["alarm_ids"]), 2)
        alarm = next(a for a in self.view(device_id)["alarms"] if a["metric"] == "temperature")
        self.assertEqual(alarm["threshold_value"], 26)
        self.assertEqual(alarm["temperature_rule"]["id"], rule["id"])

        with db.connect() as connection:
            connection.execute("UPDATE documents SET status='deleting' WHERE id=?", (rule["document_id"],))
        self.assertTrue(self.view(device_id)["device"]["temperature_rule"]["stale"])
        stale = self.client.post(ROOT, headers=self.headers(), json={**settings, "mode": "demo"})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.now += 1
        self.assertEqual(self.sample(device_id, temperature=26, humidity=55).json()["alarm_ids"], [])

        manual = self.client.put(f"{ROOT}/{device_id}", headers=self.headers(), json={**settings, "temperature_rule": None})
        self.assertEqual(manual.status_code, 200, manual.text)
        self.assertIsNone(manual.json()["temperature_rule"])
        self.assertEqual(manual.json()["temperature_limit"], 25)
        self.now += 1
        self.assertEqual(self.sample(device_id, temperature=26).json()["alarm_ids"], [])
        self.now += 4
        self.assertEqual(len(self.sample(device_id, temperature=26).json()["alarm_ids"]), 1)
        alarms = self.view(device_id)["alarms"]
        self.assertEqual(alarms[0]["threshold_value"], 25)
        self.assertIsNone(alarms[0]["temperature_rule"])
        self.assertTrue(any(a["temperature_rule"] and a["temperature_rule"]["id"] == rule["id"] for a in alarms))

    def test_rules_require_an_explicit_threshold_and_duration(self):
        from environment_temperature_rules import parse_rules

        rules = list(parse_rules("推荐设定为 26 ℃。\n室内温度超过 28.5 ℃，持续 2 分钟后报警。\n"
                                 "温度高于 30 ℃ 暂不报警。\n温度超过 85 ℃ 持续 5 秒报警。"))
        self.assertEqual([(rule["threshold"], rule["hold_seconds"]) for rule in rules], [(28.5, 120)])

    def test_real_and_demo_credentials_do_not_cross(self):
        live, other, demo = self.register("live"), self.register("live"), self.register()
        self.assertIsNone(demo["device_key"])
        self.assertEqual(self.client.get(ROOT, headers=self.headers(2)).status_code, 403)
        self.assertEqual(self.sample(live["id"]).status_code, 409)
        self.assertEqual(self.sample(other["id"], key=live["device_key"]).status_code, 401)
        self.assertEqual(self.sample(demo["id"], key=live["device_key"]).status_code, 401)
        self.assertEqual(self.sample(live["id"], key=live["device_key"]).status_code, 200)
        self.assertTrue(self.view(live["id"])["device"]["online"])
        self.assertNotIn("secret_hash", self.view(live["id"])["device"])
        self.assertEqual(self.sample(live["id"], key=live["device_key"]).status_code, 429)
        self.now += 16
        self.assertFalse(self.view(live["id"])["device"]["online"])
        rotated = self.client.post(f"{ROOT}/{live['id']}/key", headers=self.headers())
        self.assertEqual(rotated.headers["Cache-Control"], "no-store")
        self.assertEqual(self.sample(live["id"], key=live["device_key"]).status_code, 401)
        self.assertEqual(self.sample(live["id"], key=rotated.json()["device_key"]).status_code, 200)

    def test_guidance_uses_alarm_snapshot_and_current_book_permissions(self):
        device = self.register(hold_seconds=0)["id"]
        alarm = self.sample(device).json()["alarm_ids"][0]

        async def events(*_):
            yield main.sse("done", {
                "id": 8, "content": "先检查是否有空调故障。",
                "citations": [{"number": 1, "filename": "空调报修.md", "location": "检查"}],
                "citation_status": "verified",
            })

        path = f"{ROOT}/{device}/alarms/{alarm}/guidance"
        with patch.object(main, "begin_answer_turn", return_value={"conversation_id": "turn"}) as begin, \
                patch.object(main, "answer_events", events):
            response = self.client.post(path, headers=self.headers())
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["citations"][0]["filename"], "空调报修.md")
            question = begin.call_args.args[1].content
            self.assertIn("模拟演示", question)
            self.assertIn("演示桌面", question)
            self.assertIn("26℃", question)

        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET deleting=1 WHERE id='ops'")
        self.assertEqual(self.client.post(path, headers=self.headers()).status_code, 404)

    def test_general_guidance_after_withheld_answer_reuses_conversation(self):
        device = self.register(hold_seconds=0)["id"]
        alarm = self.sample(device).json()["alarm_ids"][0]
        path = f"{ROOT}/{device}/alarms/{alarm}/guidance"
        for status, citations in (("verified", [{"number": 1, "filename": "模拟手册.md", "location": "第3段"}]),
                                  ("withheld", [])):
            questions = []

            async def events(turn, actor):
                initial = len(questions) == 1
                yield main.sse("done", {
                    "id": len(questions), "content": "暂无依据" if initial else "查询处理步骤",
                    "citation_status": "withheld" if initial else status,
                    "disposition": {"type": "refuse" if initial or not citations else "answer"},
                    "citations": [] if initial else citations,
                })

            def begin(conversation, payload, actor):
                questions.append((conversation, payload.content))
                return {"conversation_id": conversation}

            with patch.object(main, "begin_answer_turn", begin), patch.object(main, "answer_events", events):
                result = self.client.post(path, headers=self.headers())
            self.assertEqual(result.status_code, 200, result.text)
            data = result.json()
            self.assertEqual(len(questions), 2)
            self.assertEqual(questions[1], (questions[0][0], "模拟点位温度超限后应如何处理？"))
            self.assertEqual(data["citation_status"], status)
            self.assertEqual(data.get("general_guidance", False), bool(citations))
            self.assertEqual(data["message_id"], 2 if citations else 1)

    def configure_notifications(self, device_id, email=None):
        response = self.client.put(f"{ROOT}/{device_id}/notification-settings", headers=self.headers(),
                                   json={"owner_id": 2, "recipient_email": email, "reminder_seconds": 15})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def inbox(self, user):
        response = self.client.get("/api/environment/notifications", headers=self.headers(user))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_demo_assigns_one_owner_and_stops_reminding_when_processed(self):
        device = self.register(hold_seconds=0)["id"]
        self.assertIsNone(self.configure_notifications(device, "demo@example.test")["recipient_email"])
        alarm = self.sample(device).json()["alarm_ids"][0]
        self.assertEqual(self.inbox(1), [])
        self.assertEqual([(item["id"], item["kind"]) for item in self.inbox(2)], [(alarm, "opened")])
        self.now += 16
        config = environment_notices.MailConfig("smtp.example.test", 587, "noreply@example.test", "", "", "starttls", "")
        with patch.object(environment_notices, "send_email") as send:
            for _ in range(3):
                environment_notices.notification_tick(environment_monitor.connection_for_environment, self.now, config)
            send.assert_not_called()
        self.assertEqual({item["kind"] for item in self.inbox(2)}, {"opened", "reminder"})
        headers = self.headers(2)
        self.assertEqual(self.client.post(f"/api/environment/notifications/{alarm}/read", headers=headers).status_code, 204)
        self.assertEqual(self.client.get("/api/environment/notifications/unread", headers=headers).json(), {"count": 0})

        path = f"{ROOT}/{device}/alarms/{alarm}/resolve"
        with db.connect() as connection:
            connection.execute("INSERT INTO users(id,username,password_hash,role) VALUES(3,'other','unused','user')")
        self.assertEqual(self.client.post(path, headers=self.headers(3), json={"note": "无权"}).status_code, 404)
        self.assertEqual(self.transition(device, alarm, "accept", 2).status_code, 200)
        repaired = self.client.post(path, headers=headers, json={"note": "已检查柜门", "cause": "柜门未关闭"})
        self.assertEqual(repaired.status_code, 200, repaired.text)

        self.now += 2
        self.sample(device, temperature=24)
        self.now += 2
        second = self.sample(device).json()["alarm_ids"][0]
        self.assertEqual(self.transition(device, second, "accept", 2).status_code, 200)
        response = self.transition(device, second, "submit", 2, note="已除湿", cause="房间持续潮湿")
        self.assertEqual(response.status_code, 200, response.text)
        self.now += 16
        environment_notices.notification_tick(environment_monitor.connection_for_environment, self.now)
        self.assertEqual([item["kind"] for item in self.inbox(2) if item["id"] == second], ["opened"])

    def test_recovered_alarm_does_not_create_reminder(self):
        device = self.register(hold_seconds=0)["id"]
        self.configure_notifications(device)
        alarm = self.sample(device).json()["alarm_ids"][0]
        self.now += 2
        self.sample(device, temperature=24)
        self.now += 16
        environment_notices.notification_tick(environment_monitor.connection_for_environment, self.now)
        self.assertEqual([(item["id"], item["kind"]) for item in self.inbox(2)], [(alarm, "opened")])

    def test_real_alarm_retries_email_without_creating_duplicate_inbox_items(self):
        live = self.register("live", hold_seconds=0)
        self.configure_notifications(live["id"], "duty@example.test")
        alarm = self.sample(live["id"], key=live["device_key"]).json()["alarm_ids"][0]
        config = environment_notices.MailConfig("smtp.example.test", 587, "noreply@example.test", "", "",
                                                "starttls", "https://kb.example.test/")
        with patch.object(environment_notices, "send_email", side_effect=[OSError("temporary"), None, None]) as send:
            tick = lambda: environment_notices.notification_tick(environment_monitor.connection_for_environment, self.now, config)
            tick()
            tick()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[1]["recipient_email"], "duty@example.test")
            self.now += 15
            tick()
            self.assertEqual(send.call_count, 1)
            self.now += 120
            tick()
            self.assertEqual(send.call_args.args[1]["kind"], "opened")
            tick()
            self.assertEqual(send.call_args.args[1]["kind"], "reminder")
            tick()
            self.assertEqual(send.call_count, 3)
        self.assertEqual(len(self.inbox(2)), 2)
        result = self.view(live["id"])
        row = next(item for item in result["alarms"] if item["id"] == alarm)
        self.assertEqual(row["notification"]["events"], {"opened": "sent", "reminder": "sent"})

    def test_assigned_user_still_needs_knowledge_base_permission(self):
        device = self.register(hold_seconds=0)["id"]
        self.configure_notifications(device)
        with db.connect() as connection:
            connection.execute("UPDATE knowledge_bases SET visibility='admin' WHERE id='ops'")
        alarm = self.sample(device).json()["alarm_ids"][0]
        path = f"{ROOT}/{device}/alarms/{alarm}/guidance"
        self.assertEqual(self.client.post(path, headers=self.headers(2)).status_code, 404)

    def test_repeat_analysis_separates_locations_metrics_and_demo_data(self):
        live, demo = self.register("live"), self.register()
        # Beijing local time is 21:00 UTC+8 and the report ends at 23:00.
        opened = datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc).timestamp()
        self.now = opened + 7200
        rows = [
            ("older", live["id"], "档案柜", "humidity", self.now - 8 * 86400, self.now - 7 * 86400, None),
            ("evening", live["id"], "档案柜", "humidity", opened, opened + 600, opened + 800),
            ("second", live["id"], "档案柜", "humidity", opened + 3600, None, None),
            ("different-metric", live["id"], "档案柜", "temperature", opened, opened + 120, None),
            ("old-location", live["id"], "库房", "humidity", opened, opened + 180, None),
            ("demo", demo["id"], "档案柜", "humidity", opened, None, None),
        ]
        with db.connect() as connection:
            connection.executemany("""
                INSERT INTO environment_alarms(id,device_id,location,metric,opened_at,recovered_at,resolved_at,
                                               reading,threshold_value,device_name,resolved_by,resolution)
                VALUES(?,?,?,?,?,?,?,76,70,'档案柜监测','admin','已检查通风')
            """, rows)
        path = "/api/environment/analysis/repeats"
        self.assertEqual(self.client.get(path, headers=self.headers(2)).status_code, 403)
        self.assertEqual(self.client.get(path + "?days=0", headers=self.headers()).status_code, 422)
        with patch.object(environment_analysis, "BATCH_SIZE", 2):
            response = self.client.get(path + "?mode=live&days=7", headers=self.headers())
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["total_count"], 4)
        group = result["groups"][0]
        self.assertEqual((group["location"], group["metric"], group["count"]), ("档案柜", "humidity", 2))
        self.assertEqual((group["active_count"], group["unresolved_count"]), (1, 1))
        self.assertEqual(group["period_counts"], [0, 0, 0, 2])
        self.assertAlmostEqual(group["total_duration_seconds"], 4200)
        self.assertAlmostEqual(group["longest_duration_seconds"], 3600)
        self.assertEqual(self.client.get(path + "?mode=demo", headers=self.headers()).json()["total_count"], 1)
        self.assertEqual(self.client.get(path + "?days=14", headers=self.headers()).json()["total_count"], 5)

        self.now += 200
        detail_path = f"{path}/{live['id']}"
        params = {"metric": "humidity", "location": "档案柜", "mode": "live", "as_of": result["end_at"]}
        details = self.client.get(detail_path, headers=self.headers(), params=params).json()
        self.assertEqual([item["id"] for item in details["items"]], ["second", "evening"])
        self.assertAlmostEqual(details["items"][0]["duration_seconds"], 3600)
        self.assertEqual(details["items"][1]["resolution"], "已检查通风")
        self.assertIsNone(details["next_offset"])
        self.assertEqual(self.client.get(detail_path, headers=self.headers(2), params=params).status_code, 403)
        self.assertEqual(self.client.get(detail_path, headers=self.headers(), params={**params, "mode": "demo"}).status_code, 404)

    def test_repeat_details_page_and_snapshot_ignore_later_events(self):
        device = self.register("live")["id"]
        end = self.now
        rows = [(str(i), device, end - 100 + i, end + 1, end + 2) for i in range(22)]
        rows.append(("future", device, end + 1, None, None))
        with db.connect() as connection:
            connection.executemany("""
                INSERT INTO environment_alarms(id,device_id,opened_at,recovered_at,resolved_at,location,metric,
                    reading,threshold_value,device_name,resolved_by,resolution)
                VALUES(?,?,?,?,?,'档案柜','humidity',76,70,'档案柜监测','admin','迟到的处理记录')
            """, rows)
        self.now += 100
        path = f"/api/environment/analysis/repeats/{device}"
        params = {"metric": "humidity", "location": "档案柜", "as_of": end}
        first = self.client.get(path, headers=self.headers(), params=params).json()
        second = self.client.get(path, headers=self.headers(), params={**params, "offset": first["next_offset"]}).json()
        self.assertEqual(first["next_offset"], 20)
        self.assertIsNone(second["next_offset"])
        self.assertEqual([item["id"] for item in first["items"] + second["items"]], [str(i) for i in reversed(range(22))])
        newest = first["items"][0]
        self.assertIsNone(newest["recovered_at"])
        self.assertIsNone(newest["resolution"])
        self.assertAlmostEqual(newest["duration_seconds"], 79)

