import unittest

from fastapi import HTTPException

import business_facts
from decision_engine import Property, Rule, Source
from ontology_processes import Process, Step, evaluate, version


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.step = Step(name="核对", topic="验收", check="已核实",
            inputs={"已核实":Property(kind="boolean", required=True),
                    "金额":Property(kind="number", unit="元", required=True)},
            rules=[Rule(name="触发复核", priority=1, effect="review", when={"any":[
                {"field":"已核实","op":"eq","value":False},
                {"field":"金额","op":"gte","value":"500"}]})],
            source=Source(document_id="d", version=1,chunk_id="c",digest="a"*64))

    def test_unanswered_never_passes(self):
        self.assertEqual(evaluate(self.step,{"金额":"500"})["status"],"unknown")
        self.assertEqual(evaluate(self.step,{"已核实":False})["status"],"unknown")

    def test_edge_and_non_approval(self):
        self.assertEqual(evaluate(self.step,{"金额":"500","已核实":True})["status"],"review")
        self.assertEqual(evaluate(self.step,{"金额":"499.9999","已核实":True})["status"],"unmatched")
        self.assertEqual(evaluate(self.step,{"金额":"0","已核实":False})["status"],"review")

    def test_invalid_inputs(self):
        for args in [{"金额":"-1"},{"金额":"2元"},{"金额":False},{"已核实":"是"},{"其他":True}]:
            with self.assertRaises(HTTPException) as caught:
                evaluate(self.step,args)
            self.assertEqual(caught.exception.status_code,422)

    def test_scoped_stamp(self):
        model=Process(name="流程",filename="流程.md",digest="d"*64,department="财务部",
                      steps=[self.step],passages={"c":"a"*64})
        stamp=version("kb","d",1,model)
        self.assertNotEqual(stamp,version("kb","d",2,model))
        self.assertNotEqual(stamp,version("other","d",1,model))
        model.department=None
        self.assertNotEqual(stamp,version("kb","d",1,model))
        model.department="财务部"
        model.steps[0].rules[0].priority=5
        self.assertNotEqual(stamp,version("kb","d",1,model))

    def test_role_names_not_fabricated_as_actions(self):
        for text in ("资产管理员确认库存后通知领取。","业务负责人确认后更新资料。","审批完成后再向供应商发出订单。",
                     "服务交付须比照约定的验收清单逐项确认。"):
            self.assertFalse(business_facts.extract(text), text)
        self.assertEqual(business_facts.extract("财务部复核报销单。")[0].target,"财务部")

    def test_list_context_requires_whole_section_and_matching_subject(self):
        line="## 发布范围\n影响配置的改动都应建立发布单。发布单关联版本、验证记录。"
        fact,=business_facts.extract(line)
        self.assertEqual((fact.subject,fact.predicate,fact.target,fact.quote),("发布单","关联","版本、验证记录",line))
        for other in (line+"但试用版除外。",line.replace("发布单关联","工单关联"),line.replace("配置","已撤销配置")):
            self.assertFalse(any(f.quote==other for f in business_facts.extract(other)))
