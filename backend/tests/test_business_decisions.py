import io
import json
import unittest

from openpyxl import Workbook
from rdflib import Graph, RDF, OWL
from owlrl import DeductiveClosure, OWLRL_Semantics
from pyshacl import validate

import business_facts
import db
import ontology
import rag
import test_ontology

RULES = [
    ("财务部","差旅住宿费上限为500元，由财务部复核。","500","535.5"),
    ("采购部","采购报价数量下限为3家，由采购部复核。","3","2"),
    ("运维部","设备巡检间隔不得超过24小时，由运维部处理。","24","25"),
    ("客户服务部","客户投诉响应应在2小时内完成，由客户服务部跟进。","2","3"),
]


def insert_doc(conn, key, content, ext=".md"):
    raw = content.encode() if isinstance(content, str) else content
    name = key + ext
    conn.execute("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
                    VALUES(?,'kb',?,?,'ready',1)""", (key,name,raw))
    for part in rag.document_parts(dict(id=key,filename=name,content=raw,version=1)):
        conn.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                        VALUES(?,?,1,?,?,?)""", (part[0],key,*part[1:4]))


def seed_business(conn):
    for i,(dept,line,*_) in enumerate(RULES,3):
        conn.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                        VALUES(?,?,'unused','user',?,1)""", (i,"lead"+str(i),dept))
        insert_doc(conn,dept+"规则",line)
    insert_doc(conn,"部门职责","采购申请由采购部审批。\n\n运维部负责设备巡检。\n\n设备巡检 | 需要 | 巡检记录表")


class BusinessTests(unittest.TestCase):
    auth = test_ontology.OntologyTests.auth
    get = test_ontology.OntologyTests.get

    def setUp(self):
        test_ontology.OntologyTests.setUp(self)
        with db.connect() as conn:
            seed_business(conn)

    def call(self, path="work?kb_id=kb", actor=1, body=None, status=200):
        method = "GET" if body is None else "PATCH" if path.startswith("tasks/") else "POST"
        response = self.client.request(method,"/api/ontology/"+path,headers=self.auth(actor),json=body)
        self.assertEqual(response.status_code,status,response.text)
        return response.json()

    def payload(self, department="财务部",actual="650",ref="CASE-01"):
        rule = next(r for r in self.call()["rules"] if r["department"]==department)
        return dict(case_ref=ref,actual=actual,kb_id="kb",rule_id=rule["rule_id"])

    def confirmed(self, **kwargs):
        args = self.payload(**kwargs)
        return {**args,"confirmation":self.call("preview",body=args)["confirmation"]}

    def update(self, task, user, action, rev, status=200):
        return self.call(f"tasks/{task}?kb_id=kb",user,dict(action=action,revision=rev,note="核对单据并登记"),status)

    def test_four_domains_thresholds_and_no_dispatch_on_pass(self):
        self.assertEqual(len(self.call()["rules"]),4)
        for dept,_,limit,actual in RULES:
            with self.subTest(dept=dept):
                args=self.payload(dept,limit)
                good=self.call("preview",body=args)
                self.assertFalse(good["plan"]["breach"])
                self.assertIsNone(good["confirmation"])
                self.call("dispatch",body=dict(args,confirmation="a"*64),status=409)
                args["actual"]=actual
                plan=self.call("preview",body=args)["plan"]
                self.assertTrue(plan["breach"])
                self.assertEqual(plan["department"],dept)
                self.assertEqual(plan["steps"],["适用规则","异常处理部门"])
        self.assertEqual(self.call()["items"],[])
        self.call("preview",body=self.payload("采购部","1.5"),status=422)

    def test_dispatch_once_submit_return_accept_and_history(self):
        args=self.confirmed()
        new=self.call("dispatch",body=args)
        self.assertFalse(new["reused"])
        self.assertTrue(self.call("dispatch",body=args)["reused"])
        self.call("dispatch",body=self.confirmed(actual="620"),status=409)
        task=new["id"]
        self.assertEqual(self.call(actor=3)["items"][0]["plan"]["difference"],"150")
        self.assertEqual(self.call(actor=4)["items"],[])
        self.update(task,4,"submit",1,404)
        self.update(task,1,"submit",1,403)
        self.update(task,1,"accept",1,409)
        self.update(task,3,"submit",1)
        self.update(task,3,"submit",1,409)
        self.update(task,3,"accept",2,403)
        self.update(task,1,"return",2)
        self.update(task,3,"submit",3)
        self.update(task,1,"accept",4)
        self.update(task,1,"cancel",5,409)
        db.init()
        item=self.call()["items"][0]
        self.assertEqual([e["state"] for e in item["history"]],["assigned","submitted","returned","submitted","closed"])
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_events WHERE target=?", (task,)).fetchone()[0],5)

    def test_scope_and_forged_requests(self):
        args=self.confirmed()
        self.call(actor=2,status=403)
        self.call("dispatch",actor=3,body=args,status=403)
        self.call("dispatch",body=dict(args,actual="800"),status=409)
        self.call("dispatch",body=dict(args,department="采购部"),status=422)
        self.call("dispatch",body=dict(args,kb_id="other"),status=409)
        self.assertFalse(self.call()["items"])
        task=self.call("dispatch",body=args)["id"]
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='财务部规则'")
        self.assertFalse(self.call(actor=3)["items"])
        self.update(task,3,"submit",1,404)
        self.update(task,1,"cancel",1)

    def test_conflict_blocks_old_confirmation_and_acceptance(self):
        args=self.confirmed()
        task=self.call("dispatch",body=args)["id"]
        self.update(task,3,"submit",1)
        second=self.confirmed(ref="CASE-02")
        with db.connect() as conn:
            insert_doc(conn,"新限额","差旅住宿费上限为400元，由财务部复核。")
        self.call("dispatch",body=second,status=409)
        self.update(task,1,"accept",2,409)
        self.assertEqual(len([r for r in self.call()["rules"] if r["blocked"]]),2)
        self.update(task,1,"cancel",2)

    def test_missing_lead_or_changed_source_fails_closed(self):
        args=self.confirmed()
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=0 WHERE id=3")
        self.call("dispatch",body=args,status=409)
        with db.connect() as conn:
            conn.execute("UPDATE users SET active=1 WHERE id=3")
            conn.execute("UPDATE documents SET content=? WHERE id='财务部规则'",("新正文".encode(),))
        self.call("dispatch",body=args,status=409)

    def test_graph_proof_and_spreadsheet(self):
        workbook=Workbook()
        workbook.active.append(["主体","关系","客体"])
        workbook.active.append(["设备巡检","归口部门","运维部"])
        buf=io.BytesIO()
        workbook.save(buf)
        with db.connect() as conn:
            insert_doc(conn,"业务关系清单",buf.getvalue(),".xlsx")
        self.call("dispatch",body=self.confirmed())
        report=self.get().json()
        self.assertTrue(report["valid"], report["violations"])
        self.assertTrue(any("归口部门" in n["label"] for n in report["nodes"]))
        self.assertEqual(sum(n["label"]=="设备巡检" for n in report["nodes"]),1)
        self.assertTrue(any(e["relation"]=="任务责任部门" and len(e["proof"])==2 for e in report["links"]))
        graph=Graph().parse(data=self.get(export="facts").text,format="turtle")
        model=Graph().parse(data=self.get(export="model").text,format="turtle")
        self.assertTrue(validate(graph,shacl_graph=model,meta_shacl=True)[0])
        expected={(s,p,t) for p in model.subjects(OWL.propertyChainAxiom) for s,t in graph.subject_objects(p)}
        combined=model+graph
        for triple in expected:
            combined.remove(triple)
        DeductiveClosure(OWLRL_Semantics).expand(combined)
        self.assertTrue(expected.issubset(set(combined)))
        self.assertEqual(len(set(graph.objects(None,RDF.type))),16)

    def test_expired_future_and_partial_rules_do_not_dispatch(self):
        with db.connect() as conn:
            insert_doc(conn,"旧版","有效期至：2020-01-01\n\n差旅住宿费上限为300元，由财务部复核。")
            insert_doc(conn,"未来版","生效日期：2099-01-01\n\n差旅住宿费上限为600元，由财务部复核。")
            insert_doc(conn,"例外","租车费上限为500元，由财务部复核。高峰期除外。")
        choices=self.call()["rules"]
        self.assertEqual(len(choices),4)
        self.assertFalse(any(r["blocked"] for r in choices))
        self.call("dispatch",body=self.confirmed())

    def test_transaction_rolls_back_when_audit_fails(self):
        from unittest.mock import patch
        args=self.confirmed()
        with patch.object(db,"audit",side_effect=RuntimeError("audit unavailable")):
            with self.assertRaises(RuntimeError):
                self.call("dispatch",body=args)
        self.assertFalse(self.call()["items"])

    def test_extraction_negation_custom_and_evidence(self):
        for text in ["设备不由采购部管理。","报销由谁审批？","假设住宿上限为10元，由财务部处理。","已废止的报销上限为10元，由财务部处理。"]:
            self.assertIsNone(business_facts.policy(text))
        self.assertEqual(business_facts.extract("设备不由采购部管理。"),[])
        self.assertEqual(business_facts.extract("零件甲 | 装配于 | 主机一")[0].predicate,"装配于")
        self.assertEqual(business_facts.extract("采购申请由采购部审批。")[0].target,"采购部")
        self.assertEqual(business_facts.extract("员工应在费用发生后10个工作日内提交报销。")[0].subject,"报销")
