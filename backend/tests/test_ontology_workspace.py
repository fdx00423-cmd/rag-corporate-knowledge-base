import unittest
from unittest.mock import patch

from rdflib import Graph

import access
import citations
import db
import ontology
import ontology_store
import rag
import test_business_decisions as business
import test_ontology


class WorkspaceTests(unittest.TestCase):
    auth = test_ontology.OntologyTests.auth
    get = test_ontology.OntologyTests.get

    def setUp(self):
        business.BusinessTests.setUp(self)
        ontology_store.backfill()

    def read(self, q="", actor=2, kb="kb", status=200):
        r = self.client.get("/api/ontology/objects", params={"kb_id": kb, "q": q}, headers=self.auth(actor))
        self.assertEqual(r.status_code, status, r.text)
        if status == 200:
            self.assertIn("no-store", r.headers["Cache-Control"])
            return r.json()["links"]

    def link(self, s, p, t, actor=1, status=200):
        r = self.client.post("/api/ontology/links", headers=self.auth(actor),
                             json=dict(kb_id="kb", subject=s, predicate=p, target=t))
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    def test_native_graph_without_sources_and_retraction(self):
        with db.connect() as conn:
            conn.execute("DELETE FROM document_chunks")
        self.link("购置单", "所属流程", "采购流程")
        key = self.link("采购流程", "审批方", "采购部")["id"]
        self.assertEqual(self.link("采购流程", "审批方", "采购部"), {"id":key,"reused":True})
        question = "购置单所在流程审批方是谁？"
        row, = self.read(question)
        self.assertEqual(row["target"], "采购部")
        self.assertEqual([s["predicate"] for s in row["proof"]], ["所属流程","审批方"])
        graph = Graph().parse(data=self.get(export="facts").text, format="turtle")
        self.assertIn((ontology.resource("BusinessEntity","kb","购置单"), ontology.KB.processApprover,
                       ontology.resource("BusinessEntity","kb","采购部")), graph)
        url = "/api/ontology/links/" + key + "?kb_id="
        for who, base, code in [(2,"kb",403),(1,"other",404),(1,"kb",200),(1,"kb",404)]:
            self.assertEqual(self.client.delete(url+base, headers=self.auth(who)).status_code, code)
        self.assertFalse(self.read(question))
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_events WHERE target=?", (key,)).fetchone()[0],2)

    def test_only_direct_model_relations_and_current_admin(self):
        self.link("采购流程","审批方","采购部",actor=2,status=403)
        self.link("采购流程","所在流程审批方","采购部",status=422)
        self.link("采购流程","上限","200元",status=422)
        self.link("采购流程","需要","采购流程",status=422)
        self.read(kb="other",status=404)
        with patch.object(db,"audit",side_effect=RuntimeError("audit failed")), self.assertRaises(RuntimeError):
            self.link("采购流程","归口部门","秘书部")
        self.assertFalse(self.read("秘书部"))

    def test_persisted_index_idempotence_scope_staleness_and_rule_identity(self):
        ontology_store.backfill()
        self.assertEqual(len(self.read("保管期限")),1)
        self.assertEqual(len(self.read("采购申请由谁审批？")),1)
        rule, = self.read("差旅住宿费的上限是多少？",actor=1)
        self.assertIn(rule["rule_id"], {r["rule_id"] for r in business.BusinessTests.call(self)["rules"]})
        self.assertNotIn("rule_id", self.read("差旅住宿费的上限是多少？")[0])
        with db.connect() as c:
            c.execute("UPDATE documents SET department='财务部' WHERE id='部门职责'")
        self.assertFalse(self.read("采购申请"))
        self.assertTrue(self.read("采购申请",actor=3))
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='部门职责'")
            c.execute("UPDATE documents SET content=X'00' WHERE id='财务部规则'")
        self.assertFalse(self.read("采购申请",actor=1))
        self.assertFalse(self.read("差旅住宿费",actor=1))

    def test_retrieval_conflicts_and_permission(self):
        scope = access.Scope("user","运维部")
        def hits():
            with db.connect() as c:
                return citations.ontology_hits(c,"kb",scope,"采购申请由谁审批？",set(),.75)
        self.assertEqual(hits()[0]["retrieval_kind"], "ontology_fact")
        with db.connect() as c:
            business.insert_doc(c,"二版","采购申请由行政部审批。")
        ontology_store.backfill()
        self.assertFalse(hits())
        with db.connect() as c:
            c.execute("UPDATE documents SET classification='restricted' WHERE id='二版'")
        self.assertEqual(len(hits()),1)
        with db.connect() as c:
            c.execute("UPDATE documents SET classification='restricted' WHERE id='部门职责'")
        self.assertFalse(hits())

    def test_resolve_uses_live_authored_and_extracted_statements_without_chat_or_vectors(self):
        def resolve(question):
            response = self.client.post("/api/ontology/resolve", headers=self.auth(2),
                                        json=dict(kb_id="kb", text=question))
            self.assertEqual(response.status_code, 200)
            return response.json()
        self.link("采购申请", "审批方", "行政部")
        self.assertFalse(resolve("介绍一下采购")["links"])
        question = "采购申请由谁审批？"
        response = resolve(question)
        self.assertTrue(response["multiple"])
        self.assertEqual({e["origin"] for e in response["links"]}, {"manual","document"})
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='部门职责'")
        current = resolve(question)
        self.assertFalse(current["multiple"])
        self.assertEqual(current["links"][0]["target"], "行政部")
        self.assertNotIn("citation", current["links"][0])

    def test_object_actions_only_expose_the_authorized_queue(self):
        rule, = self.read("差旅住宿费上限是多少？", actor=1)
        payload = dict(kb_id="kb", rule_id=rule["rule_id"], case_ref="CASE-204", actual="650")
        def post(path):
            return self.client.post("/api/ontology/"+path, headers=self.auth(1), json=payload).json()
        payload["confirmation"] = post("preview")["confirmation"]
        task = post("dispatch")["id"]
        for actor in (1,3):
            row, = self.read("差旅住宿费上限是多少？", actor=actor)
            self.assertEqual(row["tasks"], [{"id":task,"case_ref":"CASE-204","state":"已派发"}])
        for actor in (2,4):
            self.assertNotIn("CASE-204",str(self.read(actor=actor)))
        for actor, length in ((3,1),(4,0)):
            response = business.BusinessTests.call(self,"work?kb_id=kb&task_id="+task,actor)
            self.assertEqual(len(response["items"]),length)

    def test_legacy_publish_and_cascade(self):
        with db.connect() as c:
            doc = dict(c.execute("SELECT * FROM documents WHERE id='部门职责'").fetchone())
        with patch.object(rag, "embeddings") as emb, patch.object(rag,"vector_store"):
            emb.return_value.embed_documents.side_effect = lambda texts: [[1.0]] * len(texts)
            rag.index_document(doc)
        self.assertTrue(self.read("采购申请"))
        with db.connect() as c:
            c.execute("DELETE FROM document_chunks WHERE document_id='部门职责'")
            self.assertFalse(c.execute("SELECT 1 FROM ontology_links WHERE subject='采购申请'").fetchone())
