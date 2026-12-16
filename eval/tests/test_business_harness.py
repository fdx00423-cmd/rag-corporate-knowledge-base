"""Guard the no-gold boundary, immutable inputs and legacy citation rubric."""
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run_business as business


class BusinessHarnessTests(unittest.TestCase):
    def dataset(self, case):
        return dict(id='test', corpus_sha256='a' * 64, cases=[dict(id='Q1', question='问题？', department=None, **case)])

    def test_hash_is_root_independent_and_changes_with_bytes_and_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp) / 'a', Path(tmp) / 'b'
            left.mkdir(); right.mkdir()
            for directory in (left, right):
                (directory / 'z.md').write_bytes(b'abc')
                (directory / 'a.md').write_bytes(b'def')
            before = business.corpus_inventory(left)[0]
            self.assertEqual(before, business.corpus_inventory(right)[0])
            (right / 'z.md').write_bytes(b'abd')
            self.assertNotEqual(before, business.corpus_inventory(right)[0])
            (right / 'z.md').write_bytes(b'abc')
            (right / 'z.md').rename(right / 'y.md')
            self.assertNotEqual(before, business.corpus_inventory(right)[0])

    def test_unknown_department_and_ambiguous_quotes_fail_before_ingest(self):
        inventory = [dict(path='a.md')]
        data = self.dataset({})
        data['cases'][0]['department'] = '不存在的部门'
        with self.assertRaisesRegex(ValueError, 'Unknown department'):
            business.normalize_dataset(data, inventory, business.DEFAULT_ACCOUNTS)
        data['cases'][0]['department'] = None
        data['cases'][0]['supporting_quotes'] = ['逐字支持句']
        with self.assertRaisesRegex(ValueError, 'one expected document'):
            business.normalize_dataset(data, inventory, business.DEFAULT_ACCOUNTS)

    def test_expected_answer_alone_is_not_gold_and_reports_no_accuracy(self):
        data = self.dataset(dict(expected_action='answer', expected_doc_ids=['a.md'], expected_answer_points=['要点']))
        _, cases = business.normalize_dataset(data, [dict(path='a.md')], business.DEFAULT_ACCOUNTS)
        self.assertEqual(cases[0]['group'], 'no_gold')
        row = dict(id='Q1', question='问题？', action='answer', answer={'citations': [dict(number=1)]},
                   trace={}, elapsed_ms=10, citation_verifications=[])
        business.score_row(row, cases[0], {'a.md': 'sql-id'})
        self.assertNotIn('citation_checks', row)
        self.assertNotIn('recall_at_5', row)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            business.report(output, [row], data)
            result = json.loads((output / 'results.json').read_text(encoding='utf-8'))
            for metrics in [result['metrics'], *result['groups']]:
                self.assertNotIn('citation_accuracy', metrics)
                self.assertNotIn('correct_citations', metrics)
                self.assertNotIn('recall_at_5', metrics)
            with (output / 'summary.csv').open(encoding='utf-8-sig', newline='') as stream:
                self.assertTrue(all(r['citation_accuracy'] == '' for r in csv.DictReader(stream)))
            self.assertEqual(len((output / 'citation-audit.csv').read_text(encoding='utf-8-sig').splitlines()), 1)
            self.assertIn(business.NOTICE, (output / 'README.md').read_text(encoding='utf-8'))

    def test_gold_uses_original_source_and_literal_match_rules(self):
        data = self.dataset(dict(expected_doc_ids=['a.md'], supporting_quotes=['标准500元。']))
        _, cases = business.normalize_dataset(data, [dict(path='a.md')], business.DEFAULT_ACCOUNTS)
        for verified, excerpt, correct in [(True, '标准500元。', True), (False, '标准500元。', False),
                                            (True, '标准350元。', False)]:
            row = dict(action='answer', answer={'citations': [dict(number=1)]}, trace={}, elapsed_ms=10,
                       citation_verifications=[dict(document_id='sql-id', excerpt=excerpt, verified=verified)])
            business.score_row(row, cases[0], {'a.md': 'sql-id'})
            self.assertEqual(row['citation_checks'][0]['correct'], correct)
            self.assertEqual(business.measured([row])['citation_accuracy'], float(correct))

    def test_mixed_overall_excludes_accuracy_even_when_gold_subset_has_it(self):
        gold = dict(group='gold', expected_action='answer', recall_at_5=1, citation_checks=[{'correct': True}],
                    action='answer', elapsed_ms=1, answer={'citations': [{}]})
        unknown = dict(group='no_gold', action='answer', elapsed_ms=2, answer={'citations': [{}]})
        self.assertNotIn('citation_accuracy', business.measured([gold, unknown]))
        self.assertEqual(business.measured([gold])['citation_accuracy'], 1)

    def test_queued_or_missing_documents_timeout_instead_of_skipping(self):
        server = Mock()
        server.poll.return_value = None
        for states in ([], [dict(id='d', status='queued', source_indexed=0)]):
            with patch.object(business, 'sql', return_value=states):
                with self.assertRaisesRegex(TimeoutError, 'Documents not ready'):
                    business.wait_documents(Path('unused'), 'kb', 1, 0, server)
        failed = [dict(id='d', status='failed', error='bad source', source_indexed=0)]
        with patch.object(business, 'sql', return_value=failed):
            with self.assertRaisesRegex(RuntimeError, 'Documents failed indexing'):
                business.wait_documents(Path('unused'), 'kb', 1, 0, server)

    def test_mixed_all_category_rows_also_leave_accuracy_blank(self):
        gold = dict(id='G', question='有gold', department=None, category='literal', group='gold',
                    expected_action='answer', recall_at_5=1, citation_checks=[{'correct': True}],
                    action='answer', elapsed_ms=1, answer={'citations': [{}]})
        unknown = dict(id='U', question='无gold', department=None, category='unknown', group='no_gold',
                       action='answer', elapsed_ms=2, answer={'citations': [{}]})
        with tempfile.TemporaryDirectory() as tmp:
            business.report(Path(tmp), [gold, unknown], {'id': 'mixed'})
            result = json.loads((Path(tmp) / 'results.json').read_bytes())
            self.assertTrue(all('citation_accuracy' not in g for g in result['groups'] if g['group'] == 'all'))


if __name__ == '__main__':
    unittest.main()
