import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient
from rdflib import Graph, Literal, OWL, RDF, RDFS
from pyshacl import validate

import access
import citations
import db
import gaps
import main
import ontology
import rag
import review_tickets
import sources
from ontology import KB, PAGE_SIZE, resource


def seed(c):
    c.executescript("""
        INSERT INTO users(id,username,password_hash,role,department) VALUES
            (1,'admin','not-a-secret','admin',NULL),(2,'ops','not-a-secret','user','运维部');
        INSERT INTO knowledge_bases(id,name,description,visibility) VALUES
            ('kb','演示资料','','public'),('other','其他库','','admin');
        INSERT INTO documents(id,kb_id,filename,content,status,source_indexed) VALUES
            ('doc','kb','青禾设备交接指引.md',X'00','ready',1),
            ('outside','other','其他库资料',X'00','ready',1);
        INSERT INTO conversations(id,user_id,kb_id) VALUES('room',2,'kb');
        INSERT INTO messages(id,conversation_id,role,content,citation_status) VALUES
            (1,'room','user','不应展示的问题',NULL),(2,'room','assistant','不应展示的回答','verified');
        INSERT INTO knowledge_gaps(id,domain,topic,suggested_type,rule_version,owner_department)
            VALUES('gap','运维','交接资料','manual','1','运维部');
        INSERT INTO gap_occurrences(conversation_id,answer_message_id,question_message_id,gap_id,
            department,sample,triggers,first_seen,last_seen) VALUES('room',2,1,'gap','运维部','','[]','1','1');
        INSERT INTO review_tickets(id,conversation_id,owner_id,question,status,closed_at,assignee_id,department)
            VALUES('t','room',2,'不应展示的工单内容','resolved','2026-12-10',1,'运维部');
        INSERT INTO environment_devices(id,name,location,mode,kb_id,temperature_limit,humidity_limit,hold_seconds)
            VALUES('sensor','一号点位','演示区','simulator','other',35,90,5);
        INSERT INTO environment_alarms(id,device_id,metric,opened_at,reading,threshold_value,location,device_name)
            VALUES('a','sensor','temperature',1,37,35,'演示区','一号点位');
        INSERT INTO environment_alarm_workflows(alarm_id,state,revision,updated_at) VALUES('a','closed',1,2);
        INSERT INTO environment_alarm_review_scopes(alarm_id,kb_id) VALUES('a','kb');
        INSERT INTO closure_reviews(kind,source_id,outcome,document_id,note,reviewer,reviewed_at) VALUES
            ('ticket','t','publish','doc','','admin','1'),('alarm','a','publish','doc','','admin','2');
    """)
    line = "青禾设备交接单的资料保留37天，由运维部值班员归档。"
    c.execute("UPDATE documents SET content=? WHERE id='doc'", (("青禾设备交接指引\n\n项目演示资料\n\n" + line).encode(),))
    locator = '{"kind":"paragraph","paragraph_no":3,"start":0,"end":26}'
    c.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                 VALUES('chunk','doc',1,?,?,?)""", (locator, line, sources.digest(line)))
    c.execute("""INSERT INTO answer_dependencies(answer_message_id,document_id,chunk_id,version,chunk_digest,
                 locator,dependency_type) VALUES(2,'doc','chunk',1,?,?,'generated')""", (sources.digest(line), locator))


class OntologyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET": "d" * 48, "KB_SQL_BACKEND": "sqlite"}))
        self.enterContext(patch.object(db, "DATA", Path(self.enterContext(TemporaryDirectory()))))
        db.init()
        with db.connect() as c:
            seed(c)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def auth(self, user):
        token = jwt.encode({"sub": str(user), "ver": 0, "exp": 4102444800}, os.environ["JWT_SECRET"], algorithm="HS256")
        return {"Authorization": "Bearer " + token}

    def get(self, kb="kb", user=1, **params):
        return self.client.get("/api/admin/ontology", params={"kb_id": kb, **params},
                               headers=self.auth(user))

    def test_live_projection_proofs_and_rdf(self):
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertNotIn("不应展示", response.text)
        self.assertNotIn("其他库", response.text)
        data = response.json()
        self.assertTrue(data["valid"], data["violations"])
        self.assertEqual(data["inferred"], 6)
        self.assertEqual(max(len(edge["proof"]) for edge in data["links"]), 4)
        facts = Graph().parse(data=self.get(export="facts").text, format="turtle")
        model = Graph().parse(data=self.get(export="model").text, format="turtle")
        self.assertTrue(validate(facts, shacl_graph=model, meta_shacl=True)[0])
        self.assertEqual(len(list(model.subjects(RDF.type, OWL.Class))), 20)
        self.assertEqual(len(list(model.subjects(OWL.propertyChainAxiom))), 16)
        for prop, head in model.subject_objects(OWL.propertyChainAxiom):
            domain = model.value(prop, RDFS.domain)
            for step in model.items(head):
                self.assertEqual(domain, model.value(step, RDFS.domain))
                domain = model.value(step, RDFS.range)
            self.assertEqual(domain, model.value(prop, RDFS.range))
        self.assertIn((resource("Device","sensor"), KB.devicePublication, resource("Document","doc")), facts)
        self.assertFalse(list(facts.triples((None, KB.boundTo, None))))
        claim = facts.value(predicate=RDF.type, object=KB.RetentionClaim)
        self.assertEqual(facts.value(claim, KB.days), Literal(37))
        self.assertEqual(str(facts.value(claim, KB.subjectName)), "青禾设备交接单")
        self.assertEqual(str(facts.value(claim, KB.custodian)), "运维部值班员")
        self.assertEqual(len(set(facts.objects(None, RDF.type))), 13)
        other = self.get("other").json()
        self.assertNotIn("报警事件", {n["kind"] for n in other["nodes"]})
        self.assertTrue(any(e["relation"] == "当前绑定" for e in other["links"]))
        self.assertEqual(other["inferred"], 0)

    def test_live_admin_only_and_unavailable_base(self):
        for options in ({}, {"export":"model"}, {"export":"facts"}):
            self.assertEqual(self.get(user=2, **options).status_code, 403)
        with db.connect() as c:
            c.execute("UPDATE users SET department_admin=1 WHERE id=2")
            c.execute("UPDATE knowledge_bases SET deleting=1 WHERE id='kb'")
        self.assertEqual(self.get(user=2).status_code, 403)
        self.assertEqual(self.get().status_code, 404)
        self.assertEqual(self.get(page=0).status_code, 422)
        with db.connect() as c:
            c.execute("UPDATE users SET active=0 WHERE id=1")
        self.assertEqual(self.get().status_code, 401)

    def test_old_versions_and_out_of_scope_links(self):
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='doc'")
            c.execute("UPDATE closure_reviews SET document_id='outside' WHERE kind='ticket'")
            c.execute("UPDATE closure_reviews SET outcome='existing',source_version=1 WHERE kind='alarm'")
        data = self.get().json()
        self.assertEqual(data["inferred"], 1)
        self.assertFalse({"原文片段","保管条款候选","问答记录"} & {n["kind"] for n in data["nodes"]})
        self.assertFalse(any(e["relation"] == "关联已有文档" for e in data["links"]))
        self.assertNotIn("其他库资料", str(data))

    def test_digest_and_omitted_documents(self):
        with db.connect() as c:
            c.execute("UPDATE document_chunks SET excerpt='凭证保留1天，由财务部归档。'")
        data = self.get().json()
        self.assertIn("片段摘要不一致", data["skipped"])
        self.assertEqual(data["inferred"], 4)
        with db.connect() as c:
            c.execute("UPDATE documents SET source_indexed=0")
        self.assertNotIn("青禾", self.get().text)

    def test_bad_shape_suppresses_inference_and_export(self):
        with db.connect() as c:
            c.execute("UPDATE documents SET version=0 WHERE id='doc'")
        data = self.get().json()
        self.assertFalse(data["valid"])
        self.assertEqual(data["inferred"], 0)
        self.assertTrue(data["violations"])
        self.assertEqual(self.get(export="facts").status_code, 409)

    def test_invalid_position_and_stale_original_are_not_evidence(self):
        with db.connect() as c:
            c.execute("""UPDATE document_chunks SET locator='{"kind":"paragraph","paragraph_no":-1,"start":0,"end":0}'""")
        data = self.get().json()
        self.assertIn("片段位置不可用", data["skipped"])
        self.assertFalse({"原文片段","保管条款候选","问答记录"} & {n["kind"] for n in data["nodes"]})
        with db.connect() as c:
            c.execute("UPDATE document_chunks SET locator=(SELECT locator FROM answer_dependencies LIMIT 1)")
            c.execute("UPDATE documents SET content=? WHERE id='doc'", ("已更换正文".encode(),))
        self.assertNotIn("37天", self.get(export="facts").text)

    def test_existing_clause_requires_live_reference_and_never_implies_publication(self):
        with db.connect() as c:
            c.execute("""UPDATE closure_reviews SET outcome='existing',source_version=1,
                         source_chunk_id='chunk' WHERE kind='alarm'""")
        data = self.get().json()
        self.assertTrue(any(e["relation"] == "关联已有文档" for e in data["links"]))
        self.assertFalse(any(e["relation"] == "维修沉淀文档" for e in data["links"]))
        with db.connect() as c:
            c.execute("UPDATE closure_reviews SET source_chunk_id='missing' WHERE kind='alarm'")
        self.assertNotIn("关联已有文档", str(self.get().json()["links"]))

    def test_ambiguous_or_negated_text_is_not_a_claim(self):
        for sentence in ("档案不得保留30天，由财务部归档。", "档案保留30天，由财务部归档。另有例外。"):
            with db.connect() as c:
                c.execute("UPDATE document_chunks SET excerpt=?,digest=?", (sentence, sources.digest(sentence)))
            self.assertNotIn("保管条款候选", {n["kind"] for n in self.get().json()["nodes"]})

    def test_paging(self):
        with db.connect() as c:
            c.executemany("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
                             VALUES(?,'kb',?,X'00','ready',1)""", [(str(i),f"第{i}份") for i in range(PAGE_SIZE+1)])
        self.assertIn("文档", self.get().json()["more"])
        second = self.get(page=2)
        self.assertIn("第0份", second.text)
        self.assertNotIn("第1份", second.text)
        self.assertFalse(second.json()["more"])

    def test_recall_on_vector_miss_and_source_drilldown(self):
        question = "青禾设备交接单要保留多久，由谁归档？"
        line = "青禾设备交接单的资料保留37天，由运维部值班员归档。"
        headers = self.auth(2)
        with db.connect() as conn:
            conn.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('ask',2,'kb')")

        async def embed(query):
            return [0.1]

        async def generate(*args, **kwargs):
            yield SimpleNamespace(text=json.dumps({"segments":[{"text":line,"citations":[1]}]}, ensure_ascii=False))

        with (patch.dict(os.environ, {"KB_CACHE_ENABLED":"false", "KB_FEEDBACK_ENABLED":"true"}),
              patch.object(rag, "embeddings") as embeddings, patch.object(rag, "chat_model") as model,
              patch.object(rag, "search", return_value=[]), patch.object(rag, "vector_store") as store):
            store.return_value.get_chunks.return_value = {"chunk":(line, None)}
            embeddings.return_value.aembed_query.side_effect = embed
            model.return_value.bind.return_value.astream.side_effect = generate
            response = self.client.post("/api/conversations/ask/stream", headers=headers, json={"content":question})
            store.return_value.get_chunks.assert_called_once_with(["chunk"])
        self.assertIn("event: done", response.text, response.text)
        answer = json.loads(response.text.split("event: done\ndata: ")[1].split("\n")[0])
        self.assertEqual(answer["citation_status"], "verified", answer)
        self.assertIn(line, answer["content"])
        url = f'/api/conversations/ask/messages/{answer["id"]}/citations/1'
        detail = self.client.get(url, headers=headers).json()
        self.assertEqual(detail["ontology"]["days"], 37)
        self.assertEqual(detail["ontology"]["steps"], ["依据片段","来源文档"])
        with db.connect() as c:
            dep = c.execute("SELECT chunk_id FROM answer_dependencies WHERE answer_message_id=?", (answer["id"],)).fetchone()
            self.assertEqual(dep[0], "chunk")
            c.execute("UPDATE documents SET classification='restricted' WHERE id='doc'")
        self.assertEqual(self.client.get(url, headers=headers).status_code, 404)

    def test_recall_is_scoped_and_does_not_select_conflicting_or_stale_claims(self):
        question = "青禾设备交接单的保留期限是多少？"
        with db.connect() as c:
            def hits(q=question, scope=access.Scope("user", "运维部"), existing=()):
                return citations.ontology_hits(c, "kb", scope, q, set(existing), .75)
            self.assertEqual(hits()[0]["retrieval_kind"], "ontology_retention")
            self.assertFalse(hits(existing=["chunk"]))
            self.assertFalse(hits("去年青禾设备交接单要保留多久？"))
            self.assertFalse(hits("交接单的保留期限是多少？"))
            self.assertFalse(hits("青禾设备交接单要保留多久，预算多少？"))
            with patch.dict(os.environ, {"KB_ONTOLOGY_RECALL":"false"}):
                self.assertFalse(hits())
            c.execute("UPDATE documents SET department='运维部' WHERE id='doc'")
            self.assertFalse(hits(scope=access.Scope("user", "财务部")))
            c.execute("UPDATE documents SET classification='restricted' WHERE id='doc'")
            self.assertFalse(hits())
            c.execute("UPDATE documents SET classification='shared' WHERE id='doc'")
            line = "青禾设备交接单的资料保留38天，由运维部值班员归档。"
            c.execute("""INSERT INTO documents(id,kb_id,filename,content,status,source_indexed)
                         VALUES('second','kb','另一版本.md',?,'ready',1)""", (line.encode(),))
            loc = json.dumps(dict(kind="paragraph",paragraph_no=1,start=0,end=len(line)))
            c.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                         VALUES('otherchunk','second',1,?,?,?)""", (loc, line, sources.digest(line)))
            self.assertFalse(hits())
            c.execute("UPDATE documents SET version=2")
            self.assertFalse(hits())

    def assigned_question(self, c):
        question = "白榆归档卡的封签颜色是什么？"
        gap_id = gaps.classify(gaps.redact(question))[0]
        c.execute("UPDATE users SET department=NULL WHERE id=2")
        c.execute("""INSERT INTO users(id,username,password_hash,role,department,department_admin)
                     VALUES(3,'lead','unused','user','运维部',1),(4,'chosen','unused','user','运维部',1)""")
        c.execute("UPDATE messages SET content=? WHERE id=1", (question,))
        c.execute("""INSERT INTO knowledge_gaps(id,domain,topic,suggested_type,rule_version,owner_department,
                     assigned_username,revision) VALUES(?,'待分类','封签','manual',?,'运维部','chosen',1)""",
                  (gap_id,gaps.RULE_VERSION))
        c.execute("UPDATE gap_occurrences SET gap_id=? WHERE answer_message_id=2", (gap_id,))
        return question

    def test_dispatch_to_named_lead_reuses_ticket_with_proof_and_audit(self):
        with db.connect() as c:
            q = self.assigned_question(c)
            c.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('new',2,'kb')")
            for i in [3,4]:
                c.execute("INSERT INTO messages(id,conversation_id,role,content) VALUES(?,'new','assistant','')",(i,))
            ticket = review_tickets.create(c,'new',3,2,q,None,department_only=True)
            self.assertEqual((ticket["department"],ticket["assignee"]), ("运维部","chosen"))
            again = review_tickets.create(c,'new',4,2,q,None,department_only=True)
            self.assertEqual(ticket["id"],again["id"])
            audit = list(c.execute("SELECT target FROM audit_events WHERE reason_code='ontology_gap_assignment'"))
            self.assertEqual([item[0] for item in audit], [ticket["id"]])
        report = self.get().json()
        self.assertTrue(report["valid"], report["violations"])
        links = [e for e in report["links"] if e["relation"] == "缺口建议部门"]
        self.assertEqual(len(links), 1)
        self.assertEqual([step["relation"] for step in links[0]["proof"]], ["同题已指派缺口","责任部门"])

    def test_routing_preserves_boundaries_and_explicit_assignments(self):
        with db.connect() as c:
            q = self.assigned_question(c)
            def suggest(question=q):
                return ontology.fallback_assignment(c,'room',2,question)
            self.assertEqual(suggest()["lead_id"],4)
            self.assertIsNone(suggest("请问"+q))
            with patch.dict(os.environ, {"KB_ONTOLOGY_ROUTING":"false"}):
                self.assertIsNone(suggest())
            c.execute("UPDATE users SET active=0 WHERE id=4")
            self.assertIsNone(suggest())
            c.execute("UPDATE users SET active=1 WHERE id=4")
            c.execute("UPDATE knowledge_bases SET visibility='admin' WHERE id='kb'")
            self.assertIsNone(suggest())
            c.execute("UPDATE knowledge_bases SET visibility='public' WHERE id='kb'")
            self.assertIsNone(ontology.fallback_assignment(c,'room',1,q))
            c.execute("UPDATE knowledge_gaps SET status='resolved'")
            self.assertIsNone(suggest())
            c.execute("UPDATE knowledge_gaps SET status='pending'")
            c.execute("UPDATE users SET department='采购部' WHERE id=2")
            ticket = review_tickets.create(c,'room',2,2,q,None,department_only=True)
            self.assertEqual(ticket["department"],"采购部")
            self.assertIsNone(ticket["assignee"])

    def test_manual_request_api_routes_once_and_does_not_copy_gap_sample(self):
        with db.connect() as c:
            self.assigned_question(c)
            c.execute("UPDATE gap_occurrences SET sample='私有示例不应复制'")
        endpoint = "/api/conversations/room/messages/2/review-ticket"
        first = self.client.post(endpoint, headers=self.auth(2))
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["assignee"], "chosen")
        self.assertNotIn("私有示例", first.text)
        self.assertEqual(self.client.post(endpoint, headers=self.auth(2)).json()["id"], first.json()["id"])

    def test_no_cross_base_dispatch_or_disabled_rule(self):
        with db.connect() as c:
            q = self.assigned_question(c)
            c.execute("UPDATE knowledge_bases SET visibility='public' WHERE id='other'")
            c.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('second',2,'other')")
            self.assertIsNone(ontology.fallback_assignment(c, "second", 2, q))
            with patch.dict(os.environ, {"KB_ONTOLOGY_ROUTING":"false"}):
                ticket = review_tickets.create(c, "room", 2, 2, q, None)
                self.assertIsNone(ticket["department"])
                self.assertEqual(ticket["assignee"], "admin")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM audit_events WHERE reason_code='ontology_gap_assignment'").fetchone()[0],0)

    def test_no_supplement_when_section_continues_after_chunk(self):
        with db.connect() as c:
            body = "青禾设备交接指引\n\n项目演示资料\n\n青禾设备交接单的资料保留37天，由运维部值班员归档。仅为已废止示例。"
            c.execute("UPDATE documents SET content=? WHERE id='doc'", (body.encode(),))
            self.assertFalse(citations.ontology_hits(c, "kb", "user", "青禾设备交接单要保留多久？", set(), .75))
