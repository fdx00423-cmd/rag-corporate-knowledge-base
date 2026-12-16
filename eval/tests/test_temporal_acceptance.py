from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from evaluate_temporal_guard import acceptance


class TemporalAcceptanceTests(unittest.TestCase):
    def test_all_four_conditions_are_required_independently(self):
        baseline=dict(citation_accuracy=12/14)
        good=dict(answered=12,citation_accuracy=12/14,out_of_scope_wrong_answers=0)
        self.assertTrue(all(acceptance(good,baseline,0).values()))
        for key,value in [('answered',11),('citation_accuracy',25/31),('out_of_scope_wrong_answers',1)]:
            with self.subTest(key=key):
                self.assertFalse(all(acceptance(dict(good,**{key:value}),baseline,0).values()))
        self.assertFalse(all(acceptance(good,baseline,1).values()))
