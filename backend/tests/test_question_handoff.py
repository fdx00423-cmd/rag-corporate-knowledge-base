"""End-to-end unanswered questions, with isolated model and retrieval transports."""
import os
import unittest
from unittest.mock import patch

import access
import db
import test_cache


class QuestionHandoffTests(unittest.TestCase):
    quote = "仓库样本保留 30 天。"
    question = "青舟展台样品换领需要什么证明？"
    call = test_cache.CacheTests.call
    ask = test_cache.CacheTests.ask

    def setUp(self):
        test_cache.CacheTests.setUp(self)
        self.raw = '{"segments":[]}'
        with db.connect() as c:
            for index, name in enumerate(access.DEFAULT_DEPARTMENTS, 10):
                c.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                           VALUES(?,?,'unused','user',?,1)""",(index, "operator"+str(index), name))

    def unanswered(self):
        room,answer=self.ask()
        ticket=answer["disposition"]["ticket"]
        self.assertEqual((ticket["department"],ticket["assignee"],ticket["status"]),(None,None,"pending"))
        return room,ticket

    def test_auto_transfer_all_departments(self):
        for index, name in enumerate(access.DEFAULT_DEPARTMENTS,10):
            with self.subTest(name=name):
                with db.connect() as c:
                    c.execute("UPDATE users SET department=? WHERE id=1",(name,))
                room, answer=self.ask()
                ticket=answer["disposition"]["ticket"]
                self.assertEqual((ticket["department"],ticket["assignee"]),(name,"operator"+str(index)))
                work="/api/admin/review-tickets/"+ticket["id"]
                self.call("PATCH",work,user=index,status=204,json={"action":"resolve","revision":0,"result":"核实完成"})
                current=self.call("GET",f"/api/conversations/{room}/messages").json()[-1]["disposition"]["ticket"]
                self.assertEqual((current["result"],current["status"]),("核实完成","resolved"))
                closed=self.call("PATCH","/api/review-tickets/"+ticket["id"],json={"action":"close","revision":1}).json()
                self.assertEqual(closed["status"],"closed")

    def test_missing_department_choose_once_dedup_return_and_close(self):
        room,ticket=self.unanswered()
        tid=ticket["id"]
        path="/api/review-tickets/"+tid
        options=path+"/department"
        self.call("GET",options,user=2,status=404)
        req={"department":"采购部","revision":0}
        self.call("PUT",options,user=2,status=404,json=req)
        self.call("PUT",options,status=422,json=dict(req,department="不存在的部门"))
        self.call("PUT",options,status=409,json=dict(req,revision=1))
        self.assertEqual(set(self.call("GET",options).json()["departments"]),set(access.DEFAULT_DEPARTMENTS))
        assigned=self.call("PUT",options,json=req).json()
        self.assertEqual((assigned["department"],assigned["assignee"]),("采购部","operator16"))
        self.call("PUT",options,status=409,json=req)
        self.call("PUT",options,status=409,json={"department":"财务部","revision":1})
        work="/api/admin/review-tickets/"+tid
        self.call("PATCH",work,user=11,status=404,json={"action":"accept","revision":1})
        self.call("PATCH",work,user=16,status=204,json={"action":"accept","revision":1})
        another,second=self.ask()
        self.assertEqual(second["disposition"]["ticket_id"],tid)
        self.call("PATCH",work,user=16,status=204,json={"action":"resolve","revision":2,"result":"请携带登记表。"})
        res=self.call("PATCH",path,json={"action":"return","revision":3,"note":"还需要原件吗？"}).json()
        self.assertEqual((res["status"],res["handler"]),("in_progress","operator16"))
        self.call("PATCH",work,user=16,status=204,json={"action":"resolve","revision":4,"result":"请携带登记表原件。"})
        for conversation in (room,another):
            history=self.call("GET",f"/api/conversations/{conversation}/messages").json()
            self.assertEqual(history[-1]["disposition"]["ticket"]["result"],"请携带登记表原件。")
        self.call("PATCH",path,status=409,json={"action":"close","revision":3})
        closed=self.call("PATCH",path,json={"action":"close","revision":5}).json()
        self.assertEqual((closed["status"],closed["knowledge_stage"]),("closed","supplement"))
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM review_tickets").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM audit_events WHERE reason_code='ticket_owner_route'").fetchone()[0],1)

    def test_home_and_restricted_permissions_checked_again(self):
        _,ticket=self.unanswered()
        url="/api/review-tickets/"+ticket["id"]+"/department"
        req={"department":"采购部","revision":0}
        with db.connect() as c:
            c.execute("UPDATE users SET active=0 WHERE id=16")
        self.assertNotIn("采购部",self.call("GET",url).json()["departments"])
        self.call("PUT",url,json=req,status=422)
        with db.connect() as c:
            c.execute("UPDATE users SET department='财务部' WHERE id=1")
        self.call("PUT",url,json=req,status=403)
        with db.connect() as c:
            c.execute("UPDATE knowledge_bases SET visibility='admin'")
        self.call("GET",url,status=404)
        self.call("PUT",url,json=req,status=404)

    def test_topic_and_ambiguity(self):
        with patch.dict(os.environ,{"RAG_CONFIDENCE_ENABLED":"false"}):
            _,answer=self.ask("报销凭证缺失后补交需要几天？")
        self.assertEqual(answer["disposition"]["ticket"]["department"],"财务部")
        _,answer=self.ask("那这个呢？")
        self.assertEqual(answer["disposition"]["type"],"clarify")
        self.assertNotIn("ticket",answer["disposition"])
