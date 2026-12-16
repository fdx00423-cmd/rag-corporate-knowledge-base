from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import db
import ontology_drafts as jobs
import ontology_rechecks as checks
import rag
import test_business_decisions as business
import test_ontology_domains as domains
import test_ontology_next as fusion


class CycleTests(unittest.TestCase):
    auth = business.BusinessTests.auth
    call = business.BusinessTests.call
    update = business.BusinessTests.update
    publish = domains.DomainTests.publish
    case = domains.DomainTests.case
    setUp = domains.DomainTests.setUp
    text = "请帮我判断采购风险复核，供应商是海棠厂，申请金额为50000元，完成比价是，专项豁免否"

    def restore(self, revision=2, target=1, confirm=False, status=200, actor=1, kb="kb"):
        return self.call("domain/restore", actor,
                         dict(kb_id=kb, revision=revision, target=target, confirm=confirm), status)

    def archive(self):
        request = self.case()
        confirmed = dict(request, confirmation=self.call("preview", body=request)["confirmation"])
        task = self.call("dispatch", body=confirmed)["id"]
        self.update(task, 4, "submit", 1)
        self.update(task, 1, "accept", 2)
        return task

    def test_local_acceptance_recheck_drift_restore_and_redaction(self):
        self.publish()
        self.assertEqual(checks.refresh("kb")["items"], [])
        self.archive()
        self.assertEqual(self.call()["items"][0]["history"][-1]["verification"]["outcome"], "需部门复核")
        report = checks.refresh("kb")
        self.assertEqual(checks.refresh("kb"), report)
        self.assertEqual(report["counts"]["same"], 1)
        for term in ("海棠工业", "X-100", "核对单据", "lead4", "confirmation", domains.TEXT):
            self.assertNotIn(term, json.dumps(report, ensure_ascii=False))
        self.definition["objects"]["云湾集团"]["values"]["风险等级"] = "低"
        self.publish(revision=1)
        self.assertEqual(checks.refresh("kb")["counts"]["changed"], 1)
        preview = self.restore()
        self.assertEqual(preview["changes"]["objects"]["changed"], ["云湾集团"])
        self.assertEqual(preview["revision"], 2)
        self.assertEqual(self.restore(confirm=True)["revision"], 3)
        self.restore(confirm=True, status=409)
        history = self.call("domain/versions?kb_id=kb")["items"]
        self.assertEqual([r["revision"] for r in history], [3, 2, 1])
        self.assertEqual(history[0]["restored_from"], 1)
        self.assertEqual(self.call("rechecks?kb_id=kb", body={})["counts"]["same"], 1)
        self.assertEqual([t["state"] for t in self.call()["items"]], ["closed"])

    def test_block_changed_units_and_access(self):
        self.publish()
        self.archive()
        self.table["inputs"]["申请金额"]["unit"] = "万元"
        self.publish(revision=1)
        self.assertEqual(checks.refresh("kb")["counts"]["blocked"], 1)
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='采购复核'")
        report = checks.refresh("kb")
        self.assertEqual(report["invalid"], ["采购风险复核"])
        self.restore(confirm=True, status=422)
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 2)
        for who in [2, 4]:
            self.call("domain/versions?kb_id=kb", who, status=403)
            self.call("rechecks?kb_id=kb", who, {}, 403)
            self.restore(confirm=True, actor=who, status=403)
        self.restore(kb="other", confirm=True, status=409)
        self.assertFalse(self.call("domain/versions?kb_id=other")["items"])

    def test_atomicity_and_concurrent_restore(self):
        self.publish()
        self.definition["objects"]["云湾集团"]["values"]["风险等级"] = "低"
        self.publish(revision=1)
        with patch.object(db, "audit", side_effect=RuntimeError("error")), self.assertRaises(RuntimeError):
            self.restore(confirm=True)
        self.assertEqual(len(self.call("domain/versions?kb_id=kb")["items"]), 2)
        def run(_):
            return self.client.post("/api/ontology/domain/restore", headers=self.auth(1),
                                    json=dict(kb_id="kb", revision=2, target=1, confirm=True)).status_code
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sorted(pool.map(run, range(5))), [200,409,409,409,409])
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 3)

    def test_replay_stale_snapshot_not_saved(self):
        self.publish()
        with patch.object(checks, "fingerprint", side_effect=["a","b"]):
            self.call("rechecks?kb_id=kb", body={}, status=409)
        with db.connect() as c:
            self.assertFalse(c.execute("SELECT 1 FROM ontology_rechecks").fetchone())

    def test_background_replay_detects_acceptance_and_reuses_unchanged_results(self):
        def tick():
            stop = Mock()
            stop.wait.side_effect = [False, True]
            stop.is_set.return_value = False
            checks.worker(stop)
        self.publish()
        with patch.object(checks, "inspect", wraps=checks.inspect) as inspect:
            tick()
            tick()
            self.assertEqual(inspect.call_count, 1)
            self.archive()
            tick()
            report = self.call("rechecks?kb_id=kb&force=false", body={})
            self.assertEqual(report["counts"]["same"], 1)
            self.assertEqual(inspect.call_count, 2)
            self.call("rechecks?kb_id=kb", body={})
            self.assertEqual(inspect.call_count, 3)

    def test_object_source_change_blocks_new_decisions_and_open_acceptance(self):
        self.publish()
        with db.connect() as c:
            business.insert_doc(c, "集团评级", "云湾集团风险等级为高。")
        proposal = dict(types={"集团": self.definition["types"]["集团"]},
                        objects={"云湾集团": self.definition["objects"]["云湾集团"]})
        key = self.call("domain/drafts", body=dict(kb_id="kb", document_id="集团评级", version=1))["id"]
        with patch.object(rag, "chat_model") as chat:
            chat.return_value.bind.return_value.invoke.return_value = SimpleNamespace(text=json.dumps(proposal))
            self.assertTrue(jobs.run_one())
        result = fusion.FusionTests.publish(self, proposal, revision=1, batch=dict(kb_id="kb",draft_ids=[key]))
        self.assertEqual(result["revision"], 2)
        request = self.case()
        token = self.call("preview", body=request)["confirmation"]
        task = self.call("dispatch", body=dict(request, confirmation=token))["id"]
        self.update(task, 4, "submit", 1)
        with db.connect() as c:
            c.execute("UPDATE documents SET classification='restricted' WHERE id='集团评级'")
        self.assertEqual(checks.refresh("kb")["open_affected"], 1)
        self.assertEqual(self.call("agent", body=dict(kb_id="kb", text=self.text))["status"], "blocked")
        self.call("preview", body=request, status=409)
        self.update(task, 1, "accept", 2, status=409)
        self.assertEqual(self.call()["items"][0]["state"], "submitted")

    def test_natural_question_and_compared_plans_do_not_dispatch(self):
        self.publish()
        args = dict(kb_id="kb", goals=[dict(text=self.text), dict(text=self.text.replace("豁免否","豁免是")),
                                     dict(text=self.text.split("，专项")[0])])
        comparison = self.call("agent/compare", body=args)
        self.assertEqual([r["status"] for r in comparison["results"]], ["review", "exempt", "unknown"])
        self.assertEqual(comparison["departments"], ["采购部"])
        self.assertEqual(comparison["unresolved"], [3])
        first = comparison["results"][0]
        self.assertEqual(first["rule_id"], self.case()["rule_id"])
        self.assertEqual(self.call("agent", body=dict(kb_id="kb", text=self.text.replace("采购风险复核","")))["status"],
                         "review")
        self.assertNotIn("confirmation", str(comparison))
        self.call("agent/compare", 4, args, 403)
        self.call("agent/compare", body=dict(args, goals=args["goals"]*2), status=422)
        self.assertFalse(self.call()["items"])
        self.assertEqual(self.call("agent", body=dict(kb_id="kb", text=self.text+"，还有例外"))["status"],"invalid")

    def test_independent_metrics_include_undecided_without_label_leakage(self):
        self.publish()
        report = self.call("evaluations", body=dict(kb_id="kb", name="独立对照", cases=[
            dict(id="a", text=self.text, expected=dict(status="exempt", documents=["采购复核.md"])),
            dict(id="b", text=self.text.replace("豁免否","豁免是"), expected=dict(status="review")),
            dict(id="c", text=self.text.split("，专项")[0], expected=dict(status="review")),
            dict(id="d", text=self.text, expected=dict(status="review", documents=["其他.md"])),
            dict(id="e", text=self.text)]))
        self.assertEqual(report["metrics"], dict(labelled=4, correct=1, evidence_expected=2, evidence_exact=1,
                                                 false_positive=1, false_negative=1, positives=3, negatives=1,
                                                 undecided=1))

    def test_legacy_conflict_cannot_be_restored(self):
        old = deepcopy(self.definition)
        old["decisions"]["采购风险复核"]["rules"][0]["priority"] = 10
        with db.connect() as c:
            c.execute("INSERT INTO ontology_models VALUES('kb',1,?)", (json.dumps(old),))
        self.publish(revision=1)
        self.assertTrue(self.restore()["analysis"]["conflicts"])
        self.restore(confirm=True, status=409)
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 2)


class OriginTests(unittest.TestCase):
    setUp = fusion.FusionTests.setUp
    auth = fusion.FusionTests.auth
    call = fusion.FusionTests.call
    add = fusion.FusionTests.add
    publish = fusion.FusionTests.publish

    def test_lineage_tracks_approved_fusion_and_blocks_obsolete_restore(self):
        original = self.call("domain/fusion", body=self.batch)["definition"]
        self.publish(original)
        self.assertEqual(checks.refresh("kb")["impacted_sources"], 0)
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='集团'")
        report = checks.refresh("kb")
        self.assertEqual(report["impacted_sources"], 1)
        self.assertNotIn("星桥学堂", json.dumps(report, ensure_ascii=False))
        affected, = [i["impact"] for i in self.call("governance?kb_id=kb")["issues"] if i["kind"] == "origin"]
        self.assertEqual(affected["filename"], "集团.md")
        self.assertIn("星桥学堂", affected["objects"])
        self.assertIn("青藤公司.隶属", affected["links"])
        self.assertIn("origin", {i["kind"] for i in self.call("governance?kb_id=kb")["issues"]})
        self.publish({}, revision=1, batch={"kb_id":"kb"})
        self.call("domain/restore", body=dict(kb_id="kb",revision=2,target=1,confirm=True), status=409)
        self.assertEqual(self.call("domain?kb_id=kb")["definition"], {})

    def test_reapproval_updates_only_the_changed_source_even_with_identical_values(self):
        self.publish(self.call("domain/fusion", body=self.batch)["definition"])
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='集团'")
            c.execute("UPDATE document_chunks SET version=2 WHERE document_id='集团'")
        self.assertEqual(checks.refresh("kb")["impacted_sources"], 1)
        proposal = fusion.relation("云湾集团", "集团", "服务点", "南区站", "站点")
        key = self.call("domain/drafts", body=dict(kb_id="kb", document_id="集团", version=2))["id"]
        with patch.object(rag, "chat_model") as chat:
            chat.return_value.bind.return_value.invoke.return_value = SimpleNamespace(text=json.dumps(proposal))
            self.assertTrue(jobs.run_one())
        result = self.publish(proposal, revision=1, batch=dict(kb_id="kb",draft_ids=[key]))
        self.assertEqual(result["revision"], 2)
        self.assertEqual(checks.refresh("kb")["impacted_sources"], 0)
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='公司'")
        self.assertEqual(checks.refresh("kb")["impacted_sources"], 1)
