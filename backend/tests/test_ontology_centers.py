import json
import unittest
from unittest.mock import patch

import db
import ontology_evaluation
import ontology_governance
import ontology_store
import sources
import test_business_decisions as business
import test_ontology_domains as domains


class CentersTests(unittest.TestCase):
    auth = business.BusinessTests.auth
    call = business.BusinessTests.call
    update = business.BusinessTests.update
    publish = domains.DomainTests.publish
    case = domains.DomainTests.case
    query = "导轨组件的服务点在哪里？"
    purchase = "采购风险复核，供应商=海棠厂，申请金额=50000元，完成比价=是"

    def setUp(self):
        domains.DomainTests.setUp(self)
        self.definition["types"]["订单"] = {"供应商": {"kind": "ref", "to": "供应商"}}
        self.definition["objects"]["订单甲"] = {"type": "订单", "values": {"供应商": "海棠工业"}}
        self.publish()
        with db.connect() as conn:
            for name, text in (("部件", "导轨组件 | 配套机型 | 云岭甲"), ("机型", "云岭甲 | 服务商 | 海星公司"),
                               ("网点", "海星公司 | 服务点 | 南区站")):
                business.insert_doc(conn, name, text)
        ontology_store.backfill()

    def reason(self, text, actor=1, **params):
        return self.call("agent", actor, dict(kb_id="kb", text=text, **params))

    def scan(self):
        return self.call("governance?kb_id=kb")

    def suite(self):
        return dict(kb_id="kb", name="业务回归", cases=[
            dict(id="关系", text=self.query,
                 expected=dict(status="answered", answers=["南区站"], documents=["部件.md", "机型.md", "网点.md"])),
            dict(id="复核", text=self.purchase, inputs={"专项豁免": False}, expected=dict(status="review")),
            dict(id="未标注", text="上级集团 海棠厂"),
            dict(id="错例", text="差旅住宿费650元超标吗？", expected=dict(status="within")),
        ])

    def test_read_only_subgoal_ask_again_and_scope(self):
        unknown = self.reason(self.purchase)
        self.assertEqual(unknown["status"], "unknown")
        self.assertEqual(unknown["ask"], ["专项豁免"])
        query = self.purchase.replace("海棠厂", "追溯订单甲的供应商")
        result = self.reason(query, inputs={"专项豁免": False})
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["proof"][0]["target"], "海棠工业")
        self.assertEqual(result["decision"]["matched"], ["高风险采购"])
        self.assertEqual(result["evidence"][0]["quote"], domains.TEXT)
        self.assertNotIn("confirmation", result)
        self.assertEqual(self.reason(query + "，专项豁免=是")["status"], "exempt")
        self.assertEqual(self.reason(self.purchase, 2)["status"], "unsupported")
        self.assertNotIn("采购复核.md", str(self.reason("采购风险复核", 4)))
        self.assertFalse(self.call()["items"])
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='采购复核'")
        self.assertEqual(self.reason(query)["status"], "blocked")

    def test_invalid_inputs_are_not_guessed(self):
        for text in (self.purchase + "，完成比价=否", self.purchase.replace("元", "美元"),
                     self.purchase + "，没有字段=是", self.purchase + "，专项豁免=也许"):
            self.assertEqual(self.reason(text)["status"], "invalid")
        self.assertEqual(self.reason("差旅住宿费650元超标吗？", 2)["status"], "breach")
        self.assertEqual(self.reason("差旅住宿费500元超标吗？", 2)["status"], "within")
        self.assertEqual(self.reason("采购报价数量2.5家够吗？")["status"], "blocked")
        self.call("agent", body=dict(kb_id="kb", text=self.query, dispatch=True), status=422)
        self.call("agent", 2, dict(kb_id="other", text=self.query), status=404)
        self.assertFalse(self.call()["items"])

    def test_live_documents_replan_and_hide_restricted_step(self):
        result = self.reason(self.query, 2)
        self.assertEqual(result["answers"], ["南区站"])
        self.assertEqual([r["document_id"] for r in result["evidence"]], ["部件", "机型", "网点"])
        with db.connect() as c:
            c.execute("UPDATE documents SET classification='restricted' WHERE id='机型'")
        self.assertEqual(self.reason(self.query, 2)["evidence"], [])
        self.assertNotIn("海星公司", str(self.reason(self.query, 2)))
        self.assertEqual(self.reason(self.query)["answers"], ["南区站"])
        with db.connect() as c:
            business.insert_doc(c, "直达", "导轨组件 | 服务点 | 西区站")
        ontology_store.backfill()
        self.assertEqual(self.reason(self.query)["answers"], ["西区站"])

    def test_conflicting_model_and_document_and_ambiguity(self):
        route = self.reason("海棠厂 → 所属公司 → 母集团 → 风险评级", 2)
        self.assertEqual(route["answers"], ["高"])
        self.assertEqual(len(route["proof"]), 3)
        self.assertFalse(route["evidence"])
        self.assertEqual(self.reason("海棠工业的风险等级是多少？")["answers"], ["高"])
        with db.connect() as c:
            business.insert_doc(c, "冲突", "云湾集团 | 风险等级 | 低")
            business.insert_doc(c, "另一条", "导轨组件 | 备用机型 | 云岭乙\n\n云岭乙 | 服务商 | 海星公司")
        ontology_store.backfill()
        result = self.reason("云湾集团的风险等级是多少？")
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(result["answers"])
        self.assertEqual(self.reason(self.query)["status"], "ambiguous")
        explicit = self.reason("导轨组件 → 配套机型 → 服务商 → 服务点")
        self.assertEqual(explicit["answers"], ["南区站"])
        self.assertIn("multiple", {i["kind"] for i in self.scan()["issues"]})

    def test_evaluation_history_replay_and_regression(self):
        first = self.call("evaluations", body=self.suite())
        self.assertEqual(first["summary"], dict(name="业务回归", scored=3, passed=2, total=4,
                                                resolved=4, changed=0, regressions=0))
        self.assertIsNone(first["results"][2]["passed"])
        self.assertEqual(first["results"][3]["mismatch"], ["结论状态"])
        self.assertNotIn(domains.TEXT, str(first))
        self.assertEqual(self.call("evaluations/" + first["id"] + "?kb_id=kb"), first)
        self.call("evaluations/" + first["id"] + "?kb_id=other", status=404)
        self.definition["objects"]["云湾集团"]["values"]["风险等级"] = "低"
        self.publish(revision=1)
        second = self.call("evaluations", body=dict(kb_id="kb", **first["suite"]))
        self.assertEqual(second["summary"]["regressions"], 1)
        self.assertEqual(second["previous"], first["id"])
        self.assertEqual(second["revision"], 2)
        self.assertTrue(second["results"][1]["regressed"])
        self.assertEqual(len(self.call("evaluations?kb_id=kb")["items"]), 2)
        self.assertFalse(self.call()["items"])

    def test_scoped_view_and_document_expectation(self):
        suite = self.suite()
        suite.update(view="employee", department="运维部")
        suite["cases"] = suite["cases"][:1]
        suite["cases"][0]["expected"]["documents"] = ["错文件.md"]
        self.assertEqual(self.call("evaluations", body=suite)["results"][0]["mismatch"], ["依据文件"])
        with db.connect() as c:
            c.execute("UPDATE documents SET department='采购部' WHERE id='机型'")
        report = self.call("evaluations", body=suite)
        self.assertEqual(report["results"][0]["status"], "incomplete")
        self.assertNotIn("海星公司", str(report))
        self.call("evaluations", body=dict(suite, kb_id="other"), status=404)
        self.call("evaluations", body=dict(suite, department="不存在的部"), status=422)

    def test_closed_business_inputs_are_not_gold_or_new_tasks(self):
        for args, who in [(self.case(), 4), (business.BusinessTests.payload(self), 3)]:
            token = self.call("preview", body=args)["confirmation"]
            task = self.call("dispatch", body=dict(args, confirmation=token))["id"]
            self.update(task, who, "submit", 1)
            self.update(task, 1, "accept", 2)
        samples = self.call("evaluations/samples?kb_id=kb")
        self.assertNotIn("X-100", str(samples))
        self.assertNotIn("核对单据", str(samples))
        result = self.call("evaluations", body=dict(kb_id="kb", name="结单回放", **samples))
        self.assertEqual(result["summary"]["scored"], 0)
        self.assertEqual({r["status"] for r in result["results"]}, {"breach", "review"})
        self.assertEqual(len(self.call()["items"]), 2)

    def test_admin_only_schema_limits_and_transaction(self):
        for who in (2, 3):
            self.call("evaluations", who, self.suite(), 403)
            for path in ("governance", "evaluations", "evaluations/samples", "evaluations/abc"):
                self.call(path + "?kb_id=kb", who, status=403)
        suite = self.suite()
        for cases in [[], [suite["cases"][0]] * 2, [dict(id=str(i), text="问题") for i in range(31)],
                      [dict(id="1", text="问题", expected={"status": "answered"})]]:
            self.call("evaluations", body=dict(suite, cases=cases), status=422)
        with patch.object(db, "audit", side_effect=RuntimeError("fail")), self.assertRaises(RuntimeError):
            self.call("evaluations", body=suite)
        self.assertFalse(self.call("evaluations?kb_id=kb")["items"])
        with patch.object(ontology_evaluation.domains, "load", side_effect=[
                (1, domains.engine.Domain()), (2, domains.engine.Domain())]):
            self.call("evaluations", body=dict(suite, cases=[dict(id="a", text="其他")]), status=409)
        self.assertFalse(self.call("evaluations?kb_id=kb")["items"])

    def test_governance_stale_task_incomplete_path_and_legacy_conflict(self):
        args = self.case()
        token = self.call("preview", body=args)["confirmation"]
        self.call("dispatch", body=dict(args, confirmation=token))
        # The first sentence in the multi-sentence procurement rule is not independent evidence.
        self.assertEqual([i["kind"] for i in self.scan()["issues"]], ["unverified"])
        self.table["rules"][0]["priority"] = 10
        with db.connect() as c:
            c.execute("UPDATE ontology_models SET definition=? WHERE kb_id='kb'", (json.dumps(self.definition),))
        report = self.scan()
        self.assertEqual({i["kind"] for i in report["issues"]}, {"task", "conflict", "unverified"})
        self.assertTrue(next(i for i in report["issues"] if i["kind"] == "conflict")["inputs"]["专项豁免"])
        self.table["rules"][0]["priority"] = 20
        self.definition["objects"]["青禾公司"]["values"] = {}
        self.publish(revision=1)
        with patch.object(ontology_governance, "MAX_LINKS", 0):
            self.assertEqual({i["kind"] for i in self.scan()["issues"]}, {"task", "path", "partial"})
        self.assertEqual(self.call()["items"][0]["state"], "assigned")

    def test_governance_only_offers_unique_identical_live_rebinding(self):
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='采购复核'")
            c.execute("UPDATE document_chunks SET version=2 WHERE document_id='采购复核'")
        report = self.scan()
        repair, = report["repairs"]
        self.assertEqual(repair["source"]["version"], 2)
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 1)
        with db.connect() as c:
            c.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest)
                         SELECT 'duplicate',document_id,version,locator,excerpt,digest FROM document_chunks
                         WHERE document_id='采购复核'""")
        self.assertFalse(self.scan()["repairs"])
        with db.connect() as c:
            c.execute("DELETE FROM document_chunks WHERE chunk_id='duplicate'")
            c.execute("UPDATE document_chunks SET digest=? WHERE document_id='采购复核'", (sources.digest("新版"),))
        self.assertFalse(self.scan()["repairs"])
        self.table["source"] = {k: repair["source"][k] for k in self.table["source"]}
        self.publish(422, revision=1)
        with db.connect() as c:
            c.execute("UPDATE document_chunks SET digest=? WHERE document_id='采购复核'", (sources.digest(domains.TEXT),))
        self.publish(revision=1)
        self.assertEqual([i["kind"] for i in self.scan()["issues"]], ["unverified"])

    def test_governance_can_follow_up_beyond_first_page(self):
        with patch.object(ontology_governance, "MAX_LINKS", 3):
            page = self.scan()
            self.assertTrue(page["more"])
            total = page["links"]
            for n in range(2, 20):
                page = self.call(f"governance?kb_id=kb&page={n}")
                self.assertEqual(page["page"], n)
                total += page["links"]
                if not page["more"]:
                    break
            self.assertFalse(page["more"])
        self.assertEqual(total, self.scan()["links"])
        self.call("governance?kb_id=kb&page=0", status=422)
