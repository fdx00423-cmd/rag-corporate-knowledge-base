from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from temporal_pairing import latency_summary, pair_rows, v2_round, v3_round


class TemporalPairingTests(unittest.TestCase):
    def setUp(self):
        old_rows = [{'id': f'R{index}', 'expected_action': 'refuse', 'action': 'refuse'} for index in range(5)]
        self.rounds = {('O0', 1): {'cases': old_rows}, ('O1', 1): {'cases': old_rows}}
        self.totals = {(arm, 1): {'p95_ms': 1000} for arm in ('T0','T1','H0','H1','O0','O1')}
        self.totals['T1', 1].update(complete_answers=18, answered=18, temporal_mismatches=0,
                                    historical_answered=4, current_old_source=0)
        self.totals['O1', 1].update(answered=25, citation_count=39, correct_citations=37)
        self.refs = {arm: {'rounds': [{'published_differences': []}]} for arm in ('T0','H0','O0')}

    def score(self, pairs=()):
        return v2_round(self.rounds,self.totals,1,pairs,self.refs)

    def test_negative_p95_boundary_applies_to_every_group(self):
        self.totals['O1',1]['p95_ms'] = 700
        self.assertTrue(self.score()['passed'])
        self.totals['O1',1]['p95_ms'] = 699.999
        self.assertFalse(self.score()['gates']['p95'])

    def test_hard_gate_compares_fragment_and_completeness(self):
        citation = dict(document_id='doc', chunk_id='a', locator={'start':0}, excerpt='quoted text')
        before = dict(id='H01', question='question', action='answer', complete_answer=True,
                      answer=dict(content='before', citations=[citation]))
        after = dict(before, answer=dict(before['answer'],content='after'))
        def paired():
            return list(pair_rows('H0->H1',1,{'cases':[before]},{'cases':[after]}))
        self.assertTrue(self.score(paired())['gates']['hard_zero_difference'])
        after['answer']['citations'] = [dict(citation,chunk_id='b')]
        self.assertEqual(self.score(paired())['h_differing_cases'], ['H01'])
        after['answer']['citations'] = [citation]
        after['complete_answer'] = False
        self.assertFalse(self.score(paired())['gates']['hard_zero_difference'])

    def test_false_reference_is_required_for_admission(self):
        self.refs['H0']['rounds'][0]['published_differences'] = [{'id':'H01'}]
        self.assertFalse(self.score()['passed'])

    def test_elapsed_delta_uses_unrounded_matched_request_times(self):
        before = dict(id='T01', question='question', action='answer', complete_answer=True,
                      elapsed_ms=100.000002, answer=dict(content='same'))
        after = dict(before, elapsed_ms=400.000003)
        pair, = pair_rows('T0->T1',1,{'cases':[before]},{'cases':[after]},include_latency=True)
        self.assertEqual(pair['delta_ms'],'300.000001')
        self.assertEqual(pair['changed_fields'],[])

    def latency_rows(self, group, deltas):
        return [dict(pair=f'{group}0->{group}1', repeat=1, case_id=f'{group}{index}', delta_ms=str(delta))
                for index,delta in enumerate(deltas)]

    def test_v3_positive_latency_boundaries_and_maximum_ties(self):
        rows = self.latency_rows('T', [200]*17 + [300,'300.000001','300.000001'])
        summary = latency_summary(rows,'T',1)
        self.assertEqual(summary['p90_ms'],'300')
        self.assertEqual(summary['max_case_ids'],['T18','T19'])
        self.assertEqual(summary['over_300ms_fraction'],'2/20')
        self.assertTrue(summary['passed'])
        rows[17]['delta_ms'] = '300.000001'
        self.assertFalse(latency_summary(rows,'T',1)['passed'])
        values = self.latency_rows('T', [200]*10 + ['200.000001']*10)
        self.assertFalse(latency_summary(values,'T',1)['passed'])

    def test_v3_hard_and_old_latency_are_monitored_only(self):
        rows = (self.latency_rows('T', [-900]*20) +
                self.latency_rows('H', [2000]*30) + self.latency_rows('O', [2000]*30))
        for row in rows:
            row['changed_fields'] = []
        score = v3_round(self.rounds,self.totals,1,rows,self.refs)
        self.assertTrue(score['passed'])
        self.assertEqual([c['passed'] for c in score['paired_latency']],[True,None,None])
