import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dataset_support

REPO = Path(__file__).resolve().parents[2]


class DatasetSupportTests(unittest.TestCase):
    def setUp(self):
        self.hard = json.loads((REPO / 'eval/cases/eval_cases_hard_v1.json').read_text(encoding='utf-8'))

    def test_original_dataset_still_validates_as_30_cases_and_111_documents(self):
        data = dataset_support.load_dataset()
        summary = dataset_support.validate_dataset(data, REPO)
        self.assertEqual(summary['case_count'], 30)
        self.assertEqual(summary['source_documents'], 111)

    def test_all_six_categories_have_five_cases_with_literal_gold(self):
        summary = dataset_support.validate_dataset(self.hard, REPO)
        self.assertEqual(summary['case_count'], 30)
        self.assertEqual(summary['source_documents'], 113)
        self.assertEqual(summary['manual_review'], [])
        self.assertEqual(summary['categories'], {name: 5 for name in dataset_support.HARD_CATEGORIES})

    def test_nonliteral_support_or_modified_source_sha_is_rejected(self):
        for field, value in [('source_sha256', '0' * 64), ('supporting_quotes', ['人为改写，原文不存在。'])]:
            with self.subTest(field=field):
                data = copy.deepcopy(self.hard)
                data['cases'][0]['gold_evidence'][0][field] = value
                with self.assertRaises(ValueError):
                    dataset_support.validate_dataset(data, REPO)

    def test_document_identity_and_source_traversal_are_rejected(self):
        data = copy.deepcopy(self.hard)
        data['cases'][0]['gold_evidence'][0]['document_id'] = 'unrelated-doc'
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            dataset_support.validate_dataset(data, REPO)
        with self.assertRaises(ValueError):
            dataset_support.source_path(REPO / 'backend/example_documents', '../../.env')
