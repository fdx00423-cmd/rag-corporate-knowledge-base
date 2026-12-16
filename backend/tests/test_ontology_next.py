import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import db
from decision_engine import decide
import ontology_conflicts as checker
import ontology_domains as domains
import ontology_drafts as jobs
import ontology_extraction as extraction
from ontology_fusion import combine
import ontology_retrieval as retrieval
import ontology_store
import rag
import test_business_decisions as business
import test_ontology_drafts as drafts


def relation(subject, kind, field, target, other):
    return dict(types={kind: {field: dict(kind="ref", to=other)}, other: {}},
                objects={subject: dict(type=kind, values={field: target}), target: dict(type=other)})


class FusionTests(unittest.TestCase):
    auth = business.BusinessTests.auth
    call = business.BusinessTests.call

    def setUp(self):
        business.BusinessTests.setUp(self)
        self.keys = []
        self.add("培训", drafts.TEXT, drafts.PROPOSAL)
        self.add("公司", "青藤公司隶属于云湾集团。", relation("青藤公司", "企业", "隶属", "云湾集团", "集团"))
        self.add("集团", "云湾集团的服务点为南区站。", relation("云湾集团", "集团", "服务点", "南区站", "站点"))
        self.batch = dict(kb_id="kb", draft_ids=self.keys)

    def add(self, name, text, data):
        with db.connect() as c:
            business.insert_doc(c, name, text)
        key = self.call("domain/drafts", body=dict(kb_id="kb", document_id=name, version=1))["id"]
        with patch.object(rag, "chat_model") as chat:
            chat.return_value.bind.return_value.invoke.return_value = SimpleNamespace(text=json.dumps(data))
            self.assertTrue(jobs.run_one())
        self.keys.append(key)

    def publish(self, data, *, validate=False, status=200, revision=0, batch=None):
        response = self.client.put("/api/ontology/domain", params=dict(validate_only=validate), headers=self.auth(1),
                                   json=dict(batch or self.batch, revision=revision, definition=data))
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_review_with_scope_witness_and_atomic_recheck(self):
        review = self.call("domain/fusion", body=self.batch)
        self.assertEqual(len(review["sources"]), 4)
        self.assertEqual(len(review["alignments"]), 2)
        data = review["definition"]
        table = data["decisions"]["培训住宿复核"]
        table["rules"][0]["priority"] = 10
        report = self.publish(data, validate=True)
        conflict, = report["analysis"]["conflicts"]
        self.assertEqual(conflict["inputs"]["异地培训"], True)
        self.assertTrue(conflict["inputs"]["专项批准"])
        self.publish(data, status=409)
        for entry in ({"kb_id": "kb"}, {"kb_id": "kb", "draft_id": self.keys[0]}):
            candidate = data if "draft_id" not in entry else {"decisions": data["decisions"]}
            self.assertEqual(self.publish(candidate, batch=entry, validate=True)["analysis"], report["analysis"])
            self.assertIn("冲突", self.publish(candidate, batch=entry, status=409)["detail"])
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 0)
        self.assertTrue(all(job["state"] == "ready" for job in self.call("domain/drafts?kb_id=kb")["items"]))
        table["rules"][0]["priority"] = 20
        with patch.object(db, "audit", side_effect=[None, None, RuntimeError("fail")]), self.assertRaises(RuntimeError):
            self.publish(data)
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 0)
        self.assertTrue(all(job["state"] == "ready" for job in self.call("domain/drafts?kb_id=kb")["items"]))
        self.assertEqual(self.publish(data)["revision"], 1)
        self.publish(data, status=409, revision=1)
        query = dict(kb_id="kb", text="星桥学堂的服务点在哪里？")
        edge, = self.call("resolve", 2, query)["links"]
        self.assertEqual(edge["target"], "南区站")
        self.assertEqual([step["predicate"] for step in edge["proof"]], ["运营单位", "隶属", "服务点"])
        self.assertTrue(all("citation" not in step for step in edge["proof"]))
        self.assertFalse(self.call("resolve", 2, dict(query, text="星桥学堂的服务点不在哪里？"))["links"])
        self.assertEqual(self.call("domain?kb_id=kb")["definition"].get("paths"), None)

    def test_invalid_selection_restriction_and_stale_versions(self):
        self.call("domain/fusion", 2, self.batch, 403)
        for keys in ([], [self.keys[0]] * 2, ["bad"], [f"{i:032x}" for i in range(9)]):
            self.call("domain/fusion", body=dict(self.batch, draft_ids=keys), status=422)
        self.call("domain/fusion", body=dict(self.batch, kb_id="other"), status=409)
        data = self.call("domain/fusion", body=self.batch)["definition"]
        self.publish(data, batch=dict(self.batch, draft_id=self.keys[0]), status=422)
        self.publish(data, batch=dict(self.batch, draft_ids=self.keys[1:]), status=409)
        with db.connect() as c:
            c.execute("UPDATE documents SET version=2 WHERE id='公司'")
        self.publish(data, status=409)
        self.call("domain/fusion", body=self.batch, status=409)
        self.assertEqual(self.call("domain?kb_id=kb")["revision"], 0)

    def test_narrow_doc_cannot_be_combined_even_if_definition_edited(self):
        with db.connect() as c:
            c.execute("UPDATE documents SET classification='restricted' WHERE id='集团'")
        key = self.keys.pop()
        self.client.delete("/api/ontology/domain/drafts/"+key+"?kb_id=kb", headers=self.auth(1))
        self.keys.append(self.call("domain/drafts", body=dict(kb_id="kb", document_id="集团", version=1))["id"])
        with patch.object(jobs, "generate", return_value=dict(definition=relation(
                "云湾集团", "集团", "服务点", "南区站", "站点"), notes=[])):
            jobs.run_one()
        self.call("domain/fusion", body=self.batch, status=409)
        proposal = self.call("domain/drafts/"+self.keys[0]+"?kb_id=kb")["definition"]
        self.publish(dict(decisions=proposal["decisions"]), status=409)

    def test_collision_does_not_replace_a_value(self):
        self.add("冲突", "云湾集团的服务点为北区站。", relation("云湾集团", "集团", "服务点", "北区站", "站点"))
        answer = self.call("domain/fusion", body=self.batch, status=409)
        self.assertIn("服务点", answer["detail"])
        self.assertEqual(self.call("domain?kb_id=kb")["definition"], {})

    def test_explicit_alias_rewrites_references_and_ref_constants(self):
        orig = domains.parse({"types":{"企业":{}}, "objects":{"青藤实业":{"type":"企业","aliases":["青藤公司"]}}})
        data = self.call("domain/fusion", body=self.batch)["definition"]
        table = data["decisions"]["培训住宿复核"]
        table["inputs"]["单位"] = dict(kind="ref", to="企业")
        table["applies"] = dict(field="单位", op="in", value=["青藤公司"])
        merged, _ = combine(orig, domains.parse(data))
        self.assertEqual(merged.objects["星桥学堂"].values["运营单位"], "青藤实业")
        self.assertEqual(merged.decisions["培训住宿复核"].applies["value"], ["青藤实业"])
        self.assertFalse(orig.objects["青藤实业"].values)
        data["types"]["企业"]["隶属"]["required"] = True
        with self.assertRaises(HTTPException):
            combine(merged, domains.parse(data))

    def test_model_cannot_invent_alias(self):
        raw = copy.deepcopy(drafts.PROPOSAL)
        raw["objects"]["青藤公司"]["aliases"] = ["原文中没有的公司"]
        source = self.call("domain/drafts/"+self.keys[0]+"?kb_id=kb")["sources"]
        with self.assertRaises(extraction.ExtractionError):
            extraction.decode(json.dumps(raw), source)


class SearchTests(unittest.TestCase):
    auth = business.BusinessTests.auth
    call = business.BusinessTests.call
    query = "导轨组件的服务点在哪里？"

    def setUp(self):
        business.BusinessTests.setUp(self)
        self.insert("部件", "导轨组件 | 配套机型 | 云岭甲")
        self.insert("机型", "云岭甲 | 服务商 | 海星公司")
        self.insert("网点", "海星公司 | 服务点 | 南区站")

    def insert(self, name, text):
        with db.connect() as c:
            business.insert_doc(c, name, text)
        ontology_store.backfill()

    def resolve(self, text=None, who=2):
        return self.call("resolve", who, dict(kb_id="kb", text=text or self.query))

    def test_cycle_permissions_and_replanning_on_changed_shortest_path(self):
        self.insert("反向", "海星公司 | 配套 | 导轨组件")
        link, = self.resolve()["links"]
        self.assertEqual([s["citation"]["document_id"] for s in link["proof"]], ["部件","机型","网点"])
        self.assertEqual(self.resolve("追溯导轨组件的服务点")["links"][0]["target"], "南区站")
        with db.connect() as c:
            plan = retrieval.for_query(c, "kb", "admin", self.query)
            chosen = retrieval.attach({i:h for i,h in enumerate(plan.hits(.75), 1)}, plan)
            reports = [dict(valid=True, chunk_ids=[v["chunk_id"]], quote=v["excerpt"]) for v in chosen.values()]
            self.assertEqual(retrieval.recheck(c, "kb", "admin", chosen, reports[:-1]), "incomplete")
            self.assertIsNone(retrieval.recheck(c, "kb", "admin", chosen, reports))
            c.execute("UPDATE documents SET classification='restricted' WHERE id='机型'")
        self.assertFalse(self.resolve()["links"])
        self.assertEqual(self.resolve(who=1)["links"][0]["target"], "南区站")
        self.insert("直接", "导轨组件 | 服务点 | 东区站")
        self.assertEqual(self.resolve()["links"][0]["target"], "东区站")
        with db.connect() as c:
            self.assertEqual(retrieval.recheck(c, "kb", "admin", chosen, reports), "changed")

    def test_no_guessing_on_competing_paths_or_missing_evidence(self):
        self.insert("另一条", "导轨组件 | 备用机型 | 云岭乙\n\n云岭乙 | 服务商 | 海星公司")
        self.assertFalse(self.resolve()["links"])
        self.assertIn("多条", self.resolve()["warning"])
        self.insert("矛盾", "导轨组件 | 配套机型 | 云岭丙")
        self.assertIn("冲突", self.resolve()["warning"])

    def test_overflow_and_no_cross_space_access(self):
        self.insert("过多", "\n\n".join(f"导轨组件 | 部件{i} | 子项{i}" for i in range(16)))
        self.assertIn("超出", self.resolve()["warning"])
        self.assertFalse(self.call("resolve", 1, dict(kb_id="other", text=self.query))["links"])


class ConflictTests(unittest.TestCase):
    def model(self, spec, first, second, **extra):
        return domains.parse(dict(decisions={"试算":dict(
            source=dict(document_id="D",version=1,chunk_id="C",digest="a"*64), department="某部",
            inputs={"输入":spec}, rules=[
                dict(name="检查", priority=10, effect="review", when=first),
                dict(name="例外", priority=10, effect="exempt", when=second)], **extra)}))

    def test_interval_witness_decimal_date_integer_and_negation(self):
        for kind, low, high, expected in [("number","1","1.0002","1.0001"),("integer","1","2",None),
                                         ("date","2026-12-30","2027-01-01","2026-12-31")]:
            model = self.model(dict(kind=kind), dict(field="输入",op="gt",value=low),
                               {"not":dict(field="输入",op="gte",value=high)})
            found = checker.analyze(model)["conflicts"]
            if expected is None:
                self.assertFalse(found)
                continue
            self.assertEqual(found[0]["inputs"]["输入"], expected)
            table = model.decisions["试算"]
            self.assertEqual(decide(model,table.inputs,table.rules,found[0]["inputs"])["status"],"conflict")

    def test_shadow_scope_and_budget(self):
        leaf = dict(field="输入",op="eq",value=True)
        model = self.model(dict(kind="boolean"), leaf, leaf, applies={"not":leaf})
        self.assertFalse(checker.analyze(model)["conflicts"])
        table = model.decisions["试算"]
        table.applies = None
        table.rules.append(table.rules[0].model_copy(update={"name":"优先","priority":20}))
        self.assertFalse(checker.analyze(model)["conflicts"])
        with patch.object(checker, "MAX_CASES", 1):
            self.assertEqual(checker.analyze(model)["partial"], ["试算"])

    def test_partial_analysis_is_independent_of_json_key_order(self):
        leaf = dict(field="输入", op="eq", value=True)
        model = self.model(dict(kind="boolean"), leaf, leaf)
        model.decisions["A"] = model.decisions["试算"].model_copy(deep=True)
        with patch.object(checker, "MAX_CASES", 1):
            report = checker.analyze(model)
            self.assertEqual(report["conflicts"][0]["subject"], "A")
            model.decisions = dict(reversed(list(model.decisions.items())))
            self.assertEqual(checker.analyze(model), report)
