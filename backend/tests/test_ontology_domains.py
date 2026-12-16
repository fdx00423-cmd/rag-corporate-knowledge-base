import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from pyshacl import validate
from rdflib import Graph

import db
import decision_engine as engine
import ontology
import ontology_store
import test_business_decisions as business

TEXT = "采购部复核下列采购申请。供应商所属集团风险等级为高或极高，且申请金额达到 50000 元或未完成比价。已获得专项豁免的申请免于本次复核。"
EXAMPLE = Path(__file__).resolve().parents[2] / "frontend" / "src" / "domain-example.json"


class DomainTests(unittest.TestCase):
    auth = business.BusinessTests.auth
    get = business.BusinessTests.get
    call = business.BusinessTests.call
    update = business.BusinessTests.update

    def setUp(self):
        business.BusinessTests.setUp(self)
        with db.connect() as conn:
            business.insert_doc(conn, "采购复核", TEXT)
        ontology_store.backfill()
        self.definition = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.table = self.definition["decisions"]["采购风险复核"]
        row, = self.call("domain/sources?kb_id=kb&q=专项豁免")["items"]
        self.table["source"] = {k: row[k] for k in ("document_id", "version", "chunk_id", "digest")}

    def publish(self, status=200, *, user=1, kb="kb", revision=0, check=False):
        response = self.client.put("/api/ontology/domain", params=dict(validate_only=check),
                                   headers=self.auth(user), json=dict(kb_id=kb, revision=revision,
                                                                    definition=self.definition))
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def query(self, text):
        return self.call("resolve", 2, dict(kb_id="kb", text=text))["links"]

    def case(self, **changes):
        rule, = [r for r in self.call()["rules"] if r.get("kind") == "table"]
        values = {"供应商":"海棠工业", "申请金额":"50000.0000", "完成比价":True, "专项豁免":False}
        values.update(changes)
        return dict(kb_id="kb", case_ref="X-100", rule_id=rule["rule_id"],
                    inputs={k:v for k,v in values.items() if v is not None})

    def test_graph_questions_rdf_and_retraction(self):
        self.assertEqual(self.publish(check=True)["revision"], 0)
        self.assertEqual(self.call("domain?kb_id=kb")["definition"], {})
        self.assertEqual(self.publish()["revision"], 1)
        self.assertEqual(self.publish(revision=1)["revision"], 1)
        self.publish(409)
        self.assertFalse(self.call("objects?kb_id=other&q=海棠")["links"])
        for text in ("海棠工业的所属集团", "上级集团 海棠厂", "帮我查一下海棠厂的上级集团是哪个？", "海棠厂 → 上级集团"):
            row, = self.query(text)
            self.assertEqual(row["target"], "云湾集团")
            self.assertEqual([s["predicate"] for s in row["proof"]], ["所属公司", "母集团"])
        self.assertFalse(self.query("海棠厂不属于哪个上级集团？"))
        self.assertTrue(self.call("objects?kb_id=kb&q=海棠厂", 2)["links"])
        self.assertEqual(self.query("云湾集团 风险评级")[0]["target"], "高")
        report = self.get().json()
        self.assertTrue(report["valid"], report["violations"])
        self.assertEqual([n["kind"] for n in report["nodes"] if n["label"]=="海棠工业"], ["供应商"])
        self.assertIn("所属集团", [e["relation"] for e in report["links"] if len(e["proof"]) == 2])
        schema, graph = [Graph().parse(data=self.get(export=key).text, format="turtle")
                         for key in ("model", "facts")]
        self.assertTrue(validate(graph, shacl_graph=schema, meta_shacl=True)[0])
        self.assertIn((ontology.resource("BusinessEntity","kb","海棠工业"),
                       ontology.resource("Property","kb","供应商","所属集团"),
                       ontology.resource("BusinessEntity","kb","云湾集团")), graph)
        self.definition["objects"]["青禾公司"]["values"] = {}
        self.publish(revision=1)
        self.assertFalse(self.query("海棠工业 所属集团"))
        self.assertEqual(self.call("preview", body=self.case())["plan"]["status"], "unknown")

    def test_owner_scope_binding_and_atomicity(self):
        for user in (2, 4):
            self.call("domain?kb_id=kb", user, status=403)
            self.call("domain/sources?kb_id=kb", user, status=403)
            self.publish(403, user=user)
        self.publish(422, kb="other")
        with patch.object(db, "audit", side_effect=RuntimeError("unavailable")), self.assertRaises(RuntimeError):
            self.publish()
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 0)
        self.table["source"]["digest"] = "0"*64
        self.publish(422)
        self.assertFalse(self.query("海棠工业 所属集团"))

    def test_malformed_definitions_are_rejected(self):
        original = copy.deepcopy(self.definition)
        for invalid in (
            lambda d: d["objects"]["云湾集团"]["values"].update(风险等级="非法"),
            lambda d: d["objects"]["青禾公司"]["values"].update(母集团="海棠工业"),
            lambda d: d["objects"]["海棠工业"]["values"].update(所属集团="云湾集团"),
            lambda d: d["objects"]["青禾公司"].update(aliases=["海棠厂"]),
            lambda d: d["paths"]["所属集团"].update(steps=["所属公司", "所属集团"]),
            lambda d: d["decisions"]["采购风险复核"]["rules"][0].update(when={"any":[]}),
            lambda d: d["decisions"]["采购风险复核"]["rules"][0]["when"].update(op="eval"),
            lambda d: d["decisions"]["采购风险复核"]["rules"][0]["when"].update(field="供应商.未知"),
            lambda d: d["decisions"]["采购风险复核"]["rules"][0]["when"].update(value=1),
        ):
            self.definition = copy.deepcopy(original)
            invalid(self.definition)
            self.publish(422)
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 0)

    def test_unknown_exception_boundaries_conflict_and_trace(self):
        self.publish()
        for changes, expected in [
            ({}, "review"), ({"专项豁免":None}, "unknown"), ({"供应商":None}, "unknown"),
            ({"专项豁免":True}, "exempt"), ({"申请金额":"49999.9999"}, "unmatched"),
            ({"申请金额":"0", "完成比价":False}, "review"), ({"完成比价":None}, "review"),
            ({"申请金额":"10", "完成比价":None}, "unknown")
        ]:
            with self.subTest(changes=changes):
                result = self.call("preview", body=self.case(**changes))
                self.assertEqual(result["plan"]["status"], expected)
                self.assertEqual(bool(result["confirmation"]), expected == "review")
        rule = self.table["rules"][0]
        rule["priority"] = 10
        report = self.publish(revision=1, check=True)
        self.assertTrue(report["analysis"]["conflicts"])
        before = self.call("domain?kb_id=kb")
        with patch.object(db, "audit") as audit:
            self.assertIn("冲突", self.publish(409, revision=1)["detail"])
            audit.assert_not_called()
        self.assertEqual(self.call("domain?kb_id=kb"), before)
        # Simulate a model saved before all publication paths enforced conflict checks.
        with db.connect() as conn:
            conn.execute("UPDATE ontology_models SET definition=? WHERE kb_id='kb'",
                         (json.dumps(self.definition),))
        self.publish(409, revision=1)
        response = self.call("preview", body=self.case(专项豁免=True))
        self.assertEqual(response["plan"]["status"], "conflict")
        self.assertIsNone(response["confirmation"])
        for changes in ({"供应商":"青禾公司"}, {"申请金额":"1e3"}, {"完成比价":"false"}, {"虚构":"0"}):
            self.call("preview", body=self.case(**changes), status=422)
        self.call("preview", body=dict(self.case(), actual="0"), status=422)

    def test_signed_plan_lifecycle_scope_and_changed_objects(self):
        self.publish()
        case = self.case()
        result = self.call("preview", body=case)
        proof = result["plan"]["trace"][1]["condition"]["children"][0]["proof"]
        self.assertEqual([s["target"] for s in proof], ["青禾公司", "云湾集团", "高"])
        request = dict(case, confirmation=result["confirmation"])
        self.call("dispatch", body=dict(request, inputs=self.case(申请金额="60000")["inputs"]), status=409)
        task = self.call("dispatch", body=request)["id"]
        self.assertTrue(self.call("dispatch", body=request)["reused"])
        self.assertFalse(self.call(actor=3)["items"])
        self.assertFalse(self.call(actor=4)["rules"])
        self.update(task,4,"submit",1)
        self.assertIn("任务责任部门", [e["relation"] for e in self.get().json()["links"]])
        self.definition["objects"]["云湾集团"]["values"]["风险等级"] = "极高"
        self.publish(revision=1)
        self.call("dispatch", body=request, status=409)
        self.update(task,1,"accept",2,409)
        self.update(task,1,"cancel",2)

    def test_closed_loop_and_live_source_checks(self):
        self.publish()
        case = self.case()
        request = dict(case, confirmation=self.call("preview", body=case)["confirmation"])
        task = self.call("dispatch", body=request)["id"]
        self.update(task,4,"submit",1)
        self.update(task,1,"accept",2)
        self.assertEqual(self.call(actor=4)["items"][0]["state"], "closed")
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='restricted' WHERE id='采购复核'")
        self.assertFalse(self.call(actor=4)["items"])
        self.call("preview", body=case, status=409)
        with db.connect() as conn:
            conn.execute("UPDATE documents SET classification='shared',version=2 WHERE id='采购复核'")
        self.call("dispatch", body=request, status=409)
        self.publish(422, revision=1)

    def test_dates_units_ranges_depth_and_field_comparison(self):
        inputs = {"日期":engine.Property(kind="date"), "预算":engine.Property(kind="number", unit="元"),
                  "实际":engine.Property(kind="number", unit="元")}
        clause = {"all":[{"field":"日期", "op":"between", "value":["2026-01-01","2026-12-31"]},
                         {"field":"实际","op":"gt","other":"预算"}]}
        def run(node):
            rule = engine.Rule(name="比较", priority=1, effect="review", when=node)
            return engine.decide(engine.Domain(), inputs, [rule], {"日期":"2026-12-31", "实际":"0.1001", "预算":"0.1"})
        self.assertTrue(run(clause)["breach"])
        inputs["预算"].unit = "万元"
        with self.assertRaises(ValueError):
            run(clause)
        nested = clause["all"][0]
        for _ in range(8):
            nested = {"not":nested}
        with self.assertRaises(ValueError):
            run(nested)

    def test_new_domain_compares_input_to_an_objects_typed_attribute(self):
        with db.connect() as conn:
            business.insert_doc(conn, "冷藏库", "冷藏区启用监测期间，读数超出库区设定温度的记录交运维部核查。")
        row, = self.call("domain/sources?kb_id=kb&q=冷藏区")["items"]
        binding = {k: row[k] for k in ("document_id", "version", "chunk_id", "digest")}
        degrees = {"kind":"number", "unit":"℃"}
        self.definition = {
            "types":{"库区":{"设定温度":degrees, "监测中":{"kind":"boolean"}, "启用日":{"kind":"date"}}},
            "objects":{"冷藏甲":{"type":"库区", "values":{"设定温度":"-5.25","监测中":True,"启用日":"2026-01-01"}}},
            "decisions":{"温控检查":{
                "source":binding, "department":"运维部",
                "inputs":{"库房":{"kind":"ref","to":"库区"}, "读数":degrees, "采集日":{"kind":"date"}},
                "rules":[{"name":"温度偏高", "priority":1, "effect":"review", "when":{"all":[
                    {"field":"库房.监测中", "op":"eq", "value":True},
                    {"field":"采集日", "op":"gte", "other":"库房.启用日"},
                    {"field":"读数", "op":"gt", "other":"库房.设定温度"}]}}]}}
        }
        self.publish()
        self.assertTrue(self.get().json()["valid"])
        self.assertEqual(self.query("冷藏甲的设定温度是多少？")[0]["target"], "-5.25℃")
        rule, = [r for r in self.call()["rules"] if r.get("kind") == "table"]
        case = dict(kb_id="kb", rule_id=rule["rule_id"], case_ref="T-01",
                    inputs={"库房":"冷藏甲", "采集日":"2026-01-01", "读数":"-5.25"})
        self.assertIsNone(self.call("preview", body=case)["confirmation"])
        case["inputs"]["读数"] = "-5.2499"
        result = self.call("preview", body=case)
        self.assertEqual(result["plan"]["status"], "review")
        task = self.call("dispatch", body=dict(case, confirmation=result["confirmation"]))["id"]
        self.update(task, 5, "submit", 1)
        self.update(task, 1, "accept", 2)

    def test_collision_with_limit_and_retracted_table_block_confirmation(self):
        self.publish()
        case = self.case()
        confirmed = dict(case, confirmation=self.call("preview", body=case)["confirmation"])
        self.definition["decisions"] = {"差旅住宿费":self.table}
        self.publish(revision=1)
        self.call("dispatch", body=confirmed, status=409)
        choices = [r for r in self.call()["rules"] if r["subject"]=="差旅住宿费"]
        self.assertEqual(len(choices), 2)
        self.assertTrue(all(r["blocked"] for r in choices))
        self.definition = {}
        self.publish(revision=2)
        self.call("preview", body=case, status=409)
        self.assertFalse(self.query("海棠工业 所属集团"))
        self.assertTrue(all(not r["blocked"] for r in self.call()["rules"]))
