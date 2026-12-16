import copy
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import db
import ontology_drafts as jobs
import ontology_extraction as extraction
import rag
import test_business_decisions as business

real_chat = rag.chat_model

TEXT = """星桥学堂由青藤公司运营。

异地培训的住宿申请适用本条。每晚住宿费超过 600 元，或者没有发票且未登记遗失说明时，由财务部复核。已获专项批准的申请免于本次复核。"""
PROPOSAL = {
    "types": {"培训点":{"运营单位":{"kind":"ref","to":"企业"}}, "企业":{}},
    "objects":{"星桥学堂":{"type":"培训点","values":{"运营单位":"青藤公司"}}, "青藤公司":{"type":"企业"}},
    "decisions":{"培训住宿复核":{
        "source":2, "department":"财务部",
        "inputs":{"异地培训":{"kind":"boolean"},"每晚住宿费":{"kind":"number","unit":"元"},
                  "有发票":{"kind":"boolean"},"已登记遗失说明":{"kind":"boolean"},"专项批准":{"kind":"boolean"}},
        "applies":{"field":"异地培训","op":"eq","value":True},
        "rules":[
            {"name":"专项批准", "priority":20, "effect":"exempt",
             "when":{"field":"专项批准","op":"eq","value":True}},
            {"name":"费用或凭证异常","priority":10, "effect":"review",
             "when":{"any":[{"field":"每晚住宿费","op":"gt","value":"600"},
                            {"all":[{"field":"有发票","op":"eq","value":False},
                                    {"not":{"field":"已登记遗失说明","op":"eq","value":True}}]}]}}
        ]}},
    "notes":["核实专项批准记录"]
}


def model_output():
    return SimpleNamespace(text=json.dumps(PROPOSAL,ensure_ascii=False))


class DraftTests(unittest.TestCase):
    auth = business.BusinessTests.auth
    call = business.BusinessTests.call
    update = business.BusinessTests.update

    def setUp(self):
        business.BusinessTests.setUp(self)
        with db.connect() as conn:
            business.insert_doc(conn, "培训", TEXT)
        self.args = dict(kb_id="kb", document_id="培训", version=1)
        self.chat = self.enterContext(patch.object(rag,"chat_model"))
        self.invoke = self.chat.return_value.bind.return_value.invoke
        self.invoke.return_value = model_output()

    def enqueue(self, **kwargs):
        return self.call("domain/drafts",body=self.args,**kwargs)["id"]

    def inspect(self, key, status=200):
        return self.call("domain/drafts/"+key+"?kb_id=kb",status=status)

    def process(self):
        key = self.enqueue()
        self.assertTrue(jobs.run_one())
        return key, self.inspect(key)

    def publish(self,key,definition,revision=0,status=200,check=False):
        r = self.client.put("/api/ontology/domain",headers=self.auth(1),params=dict(validate_only=check),
                            json=dict(kb_id="kb",revision=revision,definition=definition,draft_id=key))
        self.assertEqual(r.status_code,status,r.text)
        return r.json()

    def test_opt_in_upload_waits_for_index_and_deduplicates(self):
        files = {"files":("制度.md",TEXT.encode())}
        data = {"file_access":"[{}]"}
        def upload():
            r = self.client.post("/api/kbs/kb/documents/batch",headers=self.auth(1),data=data,files=files)
            self.assertEqual(r.status_code,202,r.text)
            return r.json()[0]["id"]
        doc = upload()
        self.assertFalse(self.call("domain/drafts?kb_id=kb")["items"])
        data["build_model"]="true"
        self.assertEqual(upload(),doc)
        self.assertEqual(upload(),doc)
        self.assertFalse(jobs.run_one())
        job, = self.call("domain/drafts?kb_id=kb")["items"]
        self.assertEqual(job["state"], "queued")
        with db.connect() as conn:
            record = dict(conn.execute("SELECT * FROM documents WHERE id=?", (doc,)).fetchone())
        with patch.object(rag,"embeddings") as emb, patch.object(rag,"vector_store"):
            emb.return_value.embed_documents.side_effect = lambda texts: [[1.0]] * len(texts)
            rag.index_document(record)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET status='ready',source_indexed=1 WHERE id=?", (doc,))
        self.assertTrue(jobs.run_one())
        self.assertEqual(self.inspect(job["id"])["sources"][1]["document_id"],doc)
        self.assertFalse(jobs.run_one())
        self.invoke.assert_called_once()

    def test_draft_isolated_edit_scope_and_approval(self):
        key, draft = self.process()
        definition = draft["definition"]
        self.assertEqual(draft["sources"][1]["quote"], TEXT.split("\n\n")[1])
        self.assertEqual(definition["decisions"]["培训住宿复核"]["source"]["document_id"],"培训")
        self.assertNotIn("财务部规则", str(self.invoke.call_args))
        self.assertEqual(self.call("domain?kb_id=kb")["revision"],0)
        self.assertFalse(self.call("resolve",2,dict(kb_id="kb",text="星桥学堂 运营单位"))["links"])
        self.assertFalse(any(r.get("kind")=="table" for r in self.call()["rules"]))
        definition["decisions"]["培训住宿复核"]["rules"][0]["priority"]=30
        self.assertEqual(self.publish(key,definition,check=True)["revision"],0)
        self.assertEqual(self.publish(key,definition)["revision"],1)
        self.publish(key,definition,status=409)
        self.assertEqual(self.call("domain/drafts?kb_id=kb")["items"][0]["state"],"approved")
        self.assertEqual(self.call("resolve",2,dict(kb_id="kb",text="星桥学堂 运营单位"))["links"][0]["target"],"青藤公司")
        table, = [r for r in self.call()["rules"] if r.get("kind")=="table"]
        self.assertEqual(table["rules"][0]["priority"],30)
        case = dict(kb_id="kb",rule_id=table["rule_id"],case_ref="PX-01")
        for inputs,expected in [
            ({"异地培训":False},"outside"), ({"专项批准":True},"unknown"),
            ({"异地培训":True,"专项批准":True},"exempt"),
            ({"异地培训":True,"每晚住宿费":"601"},"unknown"),
            ({"异地培训":True,"专项批准":False,"每晚住宿费":"600","有发票":True},"unmatched"),
            ({"异地培训":True,"专项批准":False,"每晚住宿费":"500","有发票":False,"已登记遗失说明":False},"review")
        ]:
            result = self.call("preview", body=dict(case,inputs=inputs))
            self.assertEqual(result["plan"]["status"],expected)
            self.assertEqual(result["plan"]["scope_trace"]["result"],inputs.get("异地培训"))
            self.assertEqual(bool(result["confirmation"]), expected=="review")
        task = self.call("dispatch",body=dict(case,inputs=inputs,confirmation=result["confirmation"]))["id"]
        self.update(task,3,"submit",1)
        self.update(task,1,"accept",2)

    def test_scope_source_change_and_review_rollback(self):
        self.call("domain/drafts",2,self.args,403)
        self.call("domain/drafts",1,dict(self.args,kb_id="other"),409)
        key, draft = self.process()
        self.call("domain/drafts?kb_id=kb",3,status=403)
        self.call("domain/drafts/"+key+"?kb_id=other",status=409)
        with patch.object(db,"audit",side_effect=RuntimeError("audit")), self.assertRaises(RuntimeError):
            self.publish(key,draft["definition"])
        self.assertEqual(self.call("domain?kb_id=kb")["revision"],0)
        self.inspect(key)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET version=2 WHERE id='培训'")
        self.inspect(key,409)
        self.publish(key,draft["definition"],status=409)

    def test_stale_actor_and_mid_generation_changes(self):
        self.enqueue()
        with db.connect() as conn:
            conn.execute("UPDATE users SET token_version=1 WHERE id=1")
        self.assertTrue(jobs.run_one())
        self.invoke.assert_not_called()
        with db.connect() as conn:
            conn.execute("UPDATE users SET token_version=0 WHERE id=1")
        key = self.enqueue()
        def change(*_):
            with db.connect() as conn:
                conn.execute("UPDATE documents SET classification='restricted' WHERE id='培训'")
            return model_output()
        self.invoke.side_effect = change
        self.assertTrue(jobs.run_one())
        self.inspect(key,409)
        self.assertEqual(self.call("domain/drafts?kb_id=kb")["items"][0]["state"], "failed")

    def test_discard_and_conflicting_model(self):
        key,draft = self.process()
        self.publish(None,{"types":{"培训点":{}}})
        self.publish(key,draft["definition"],revision=1,status=409)
        for user, expected in ((2,403),(1,200),(1,409)):
            reply = self.client.delete("/api/ontology/domain/drafts/"+key+"?kb_id=kb",headers=self.auth(user))
            self.assertEqual(reply.status_code,expected)
        self.inspect(key,409)
        self.assertEqual(self.call("domain?kb_id=kb")["definition"],{"types":{"培训点":{}}})

    def test_tampering_invalid_generations_and_provider_failure(self):
        with db.connect() as conn:
            rows = jobs.snapshot(conn,self.args)["sources"]
        for modify in [
            lambda m: m.update(source=0), lambda m: m.update(source={"chunk_id":"forged"}),
            lambda m: m.update(department="采购部"), lambda m: m.update(applies={"eval":"run"}),
            lambda m: m["rules"][1]["when"]["any"][0].update(value="60"),
        ]:
            bad = copy.deepcopy(PROPOSAL)
            modify(bad["decisions"]["培训住宿复核"])
            with self.assertRaises(extraction.ExtractionError):
                extraction.decode(json.dumps(bad),rows)
        for raw in ['{"types":{},"types":{}}','not JSON','{"objects":{"伪造":{"type":"企业"}},"types":{"企业":{}}}']:
            with self.assertRaises(extraction.ExtractionError):
                extraction.decode(raw,rows)
        self.invoke.side_effect = RuntimeError("sensitive text")
        key = self.enqueue()
        self.assertTrue(jobs.run_one())
        report = self.call("domain/drafts?kb_id=kb")
        self.assertNotIn("sensitive text",str(report))
        self.assertEqual(report["items"][0]["state"],"failed")
        self.assertNotEqual(key,self.enqueue())

    def test_private_objects_and_cross_source_edits_blocked(self):
        with db.connect() as conn:
            conn.execute("UPDATE documents SET department='财务部' WHERE id='培训'")
        key,draft = self.process()
        self.assertTrue(draft["narrow"])
        self.publish(key,draft["definition"],status=409)
        definition = dict(decisions=draft["definition"]["decisions"])
        self.publish(key,definition,check=True)
        definition["decisions"]["培训住宿复核"]["source"]["digest"]="f"*64
        self.publish(key,definition,status=409)

    def test_chat_transport_uses_only_the_requested_document(self):
        received = []

        class FakeProvider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                data = {"id":"local","model":"local","created":1,"object":"chat.completion",
                        "choices":[{"index":0,"finish_reason":"stop",
                                    "message":{"role":"assistant","content":model_output().text}}]}
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1",0), FakeProvider) as provider:
            worker = Thread(target=provider.serve_forever,daemon=True)
            worker.start()
            config = {"CHAT_BASE_URL":f"http://127.0.0.1:{provider.server_port}/v1",
                      "CHAT_API_KEY":"local-only","CHAT_MODEL":"local","NO_PROXY":"127.0.0.1"}
            try:
                real_chat.cache_clear()
                with patch.dict(os.environ,config), patch.object(rag,"chat_model",real_chat):
                    self.process()
            finally:
                real_chat.cache_clear()
                provider.shutdown()
                worker.join()
        request, = received
        self.assertEqual(request["response_format"],{"type":"json_object"})
        system, user = request["messages"]
        self.assertEqual(system["role"],"system")
        self.assertEqual([row["原文"] for row in json.loads(user["content"])], TEXT.split("\n\n"))

    def test_cancel_in_flight_and_preserve_unrelated_model(self):
        key=self.enqueue()
        def cancel(*_):
            response=self.client.delete("/api/ontology/domain/drafts/"+key+"?kb_id=kb",headers=self.auth(1))
            self.assertEqual(response.status_code,200)
            return model_output()
        self.invoke.side_effect=cancel
        self.assertTrue(jobs.run_one())
        self.assertEqual(self.call("domain/drafts?kb_id=kb")["items"][0]["state"],"discarded")
        self.invoke.side_effect=None
        self.publish(None,{"types":{"旧类型":{}}})
        key,draft=self.process()
        self.publish(key,draft["definition"],revision=1)
        self.assertIn("旧类型", self.call("domain?kb_id=kb")["definition"]["types"])
