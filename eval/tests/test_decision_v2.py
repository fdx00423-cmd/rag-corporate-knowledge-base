import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from decision_v2 import guard_pair,decide_t1


def metric(answered=10,errors=10,complete=2,historical=0,external=0):
    return dict(answered=answered,citation_count=errors+10,correct_citations=10,complete_answers=complete,
                historical_citations=historical,out_of_scope_wrong_answers=external)


class DecisionV2Tests(unittest.TestCase):
    def test_exact_110_percent_boundary_and_no_old_answer_floor(self):
        base=metric();candidate=metric(errors=11)
        self.assertTrue(guard_pair(base,candidate)['passed'])
        self.assertFalse(guard_pair(base,metric(errors=12))['passed'])
        self.assertTrue(guard_pair(metric(answered=1,errors=1,complete=0),metric(answered=1,errors=1,complete=0))['passed'])

    def test_null_denominator_and_each_other_condition_veto(self):
        base=metric()
        for candidate in [metric(answered=0),metric(complete=1),metric(historical=1),metric(external=1)]:
            self.assertFalse(guard_pair(base,candidate)['passed'])
        self.assertFalse(guard_pair(metric(answered=0),metric())['passed'])

    def groups(self):
        return {group:[dict(by_category={c:dict(answered=2,complete_answers=1,gold_in_model=.5) for c in ['long_document','multi_topic']})
                       for _ in range(2)] for group in ('G0','G1','G2','G3')}

    def test_stable_controlled_paragraph_harm_and_single_round_jitter(self):
        groups=self.groups()
        for group in ('G1','G3'):
            for run in groups[group]:run['by_category']['long_document']['gold_in_model']=.4
        result=decide_t1(groups)
        self.assertFalse(result['paragraph_default']);self.assertTrue(result['dynamic_budget_default'])
        groups['G3'][1]['by_category']['long_document']['gold_in_model']=.5
        result=decide_t1(groups)
        self.assertTrue(result['paragraph_default']);self.assertTrue(result['dynamic_budget_default'])

    def test_within_one_case_and_no_stable_advantage_preserves_G3(self):
        groups=self.groups();groups['G1'][0]['by_category']['multi_topic']['answered']=3
        result=decide_t1(groups)
        self.assertEqual(result['conclusion'],'难例集上无法区分（题数口径）')
        self.assertTrue(result['paragraph_default'] and result['dynamic_budget_default'])
