from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from summarize_hard_experiment import retention


def run(actions,wrong=0,recall=.5,citation=.8):
    return dict(cases=[dict(id=key,category='multi_topic',action=value) for key,value in actions.items()],
                metrics=dict(out_of_scope_wrong_answers=wrong,recall_at_8=recall,citation_accuracy=citation,p95_ms=100))


class RetentionTests(unittest.TestCase):
    def test_two_same_cases_must_improve_in_both_rounds_without_new_misanswers(self):
        base=[run(dict(a='refuse',b='refuse',c='refuse'))]*2
        good=run(dict(a='answer',b='answer',c='refuse'))
        self.assertTrue(retention(base,[good,good])['default_on'])
        other=run(dict(a='refuse',b='answer',c='answer'))
        self.assertFalse(retention(base,[good,other])['default_on'])
        bad=run(dict(a='answer',b='answer',c='refuse'),wrong=1)
        self.assertFalse(retention(base,[good,bad])['default_on'])

    def test_recall_gain_requires_non_decreasing_citation_accuracy_in_both_rounds(self):
        base=[run(dict(a='answer'))]*2
        improved=run(dict(a='answer'),recall=.6,citation=.8)
        self.assertTrue(retention(base,[improved,improved])['default_on'])
        degraded=run(dict(a='answer'),recall=.6,citation=.7)
        self.assertFalse(retention(base,[improved,degraded])['default_on'])
        self.assertFalse(retention(base,[improved,base[0]])['default_on'])
