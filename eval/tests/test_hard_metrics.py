import copy
from pathlib import Path
import sqlite3
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hard_metrics
import run as evaluator


class HardMetricsTests(unittest.TestCase):
    def test_equivalent_overlap_chunks_do_not_expand_gold_denominator(self):
        with sqlite3.connect(':memory:') as connection:
            connection.row_factory = sqlite3.Row
            connection.executescript('''CREATE TABLE documents(id TEXT,version INTEGER);
                CREATE TABLE document_chunks(chunk_id TEXT,document_id TEXT,version INTEGER,excerpt TEXT);
                INSERT INTO documents VALUES('d',1);
                INSERT INTO document_chunks VALUES('one','d',1,'甲规定。乙规定。');
                INSERT INTO document_chunks VALUES('overlap','d',1,'乙规定。丙规定。');''')
            data = dict(cases=[dict(id='q', category='multi_hop', expected_action='answer',
                                   gold_evidence=[dict(document_id='d', supporting_quotes=['甲规定。', '乙规定。'])])])
            fragments = hard_metrics.map_gold_fragments(connection, data)['q']
            self.assertEqual(len(fragments), 2)
            self.assertEqual(fragments[1]['chunk_ids'], ['one', 'overlap'])
            row = dict(trace=dict(recalled=[dict(chunk_id='overlap', rerank_rank=1, in_model=True)]),
                       citation_checks=[], action='refuse')
            hard_metrics.annotate(row, data['cases'][0], fragments)
            self.assertEqual(row['recall_at_8'], .5)
            self.assertEqual(row['gold_in_model'], .5)
            self.assertFalse(row['complete_answer'])
            data['cases'][0]['gold_evidence'][0]['supporting_quotes'] = ['不存在。']
            with self.assertRaisesRegex(ValueError, 'no complete indexed passage'):
                hard_metrics.map_gold_fragments(connection, data)

    def row(self, expected='answer', action='answer', category='multi_topic', recall=.5):
        return dict(expected_action=expected, action=action, category=category, recall_at_5=1 if expected=='answer' else None,
                    recall_at_8=recall if expected=='answer' else None, gold_in_model=recall,
                    answer_point_coverage=.5, complete_answer=False, historical_citation_count=0,
                    elapsed_ms=100, citation_checks=[])

    def test_negatives_are_separate_and_manual_review_excluded(self):
        rows = [self.row(), self.row('refuse','answer','near_miss'), self.row(category='manual_review',recall=0)]
        result = hard_metrics.summary(rows, evaluator.metrics)
        self.assertEqual(result['automatic_cases'], 2)
        self.assertEqual(result['manual_review_count'], 1)
        self.assertEqual(result['out_of_scope_wrong_answers'], 1)
        self.assertEqual(result['recall_at_8'], .5)
        self.assertIsNone(result['by_category']['near_miss']['recall_at_8'])
        self.assertEqual(result['complete_answers'], 0)

    def test_complete_answer_requires_all_gold_fragments_and_answer_action(self):
        units = [dict(document_id='d1', quote='第一事实。', chunk_ids=['a']),
                 dict(document_id='d2', quote='第二事实。', chunk_ids=['b'])]
        row = dict(trace=dict(recalled=[]), action='answer', citation_checks=[
            dict(document_id='d1',excerpt='第一事实。',verified=True)])
        hard_metrics.annotate(row, {}, units)
        self.assertEqual(row['answer_point_coverage'], .5)
        self.assertFalse(row['complete_answer'])
        row['citation_checks'].append(dict(document_id='d2',excerpt='第二事实。',verified=True))
        hard_metrics.annotate(row, {}, units)
        self.assertTrue(row['complete_answer'])

    def test_original_metrics_keys_and_values_are_unchanged(self):
        result = evaluator.metrics([self.row() for _ in range(30)])
        self.assertEqual(set(result), {'recall_at_5','citation_accuracy','refusal_rate','answer_rate','p95_ms',
                                      'answered','refused','errors','pending','correct_citations','citation_count',
                                      'expected_refusals','positive_cases'})
        self.assertEqual((result['answer_rate'], result['recall_at_5'], result['p95_ms']), (1,1,100))
