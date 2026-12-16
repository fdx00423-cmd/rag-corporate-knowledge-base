import os
import unittest
from unittest.mock import patch

import confidence
import main
import rag_features
import semantic_cache
import test_cache
import db


class EvidenceFlagTests(unittest.TestCase):
    def test_paragraph_off_restores_original_guard_while_on_is_exact_current(self):
        item=dict(filename='guide.md',excerpt='先登记。再复核。',choices={1:dict(text='先登记。'),
                  2:dict(text='再复核。'),3:dict(text='先登记。再复核。')})
        for flag,expected in [('true',[1,2,3]),('false',[1,2])]:
            with patch.dict(os.environ,KB_EVIDENCE_PARAGRAPH_OPTIONS=flag):
                result=main.generation_evidence({1:item})
                self.assertEqual(list(result[1]['choices']),expected)
                only=dict(item,choices={3:item['choices'][3]})
                self.assertEqual(list(main.generation_evidence({1:only})[1]['choices']),[3])
        self.assertEqual(list(item['choices']),[1,2,3])

    def test_independent_dynamic_flag_preserves_base_and_cap(self):
        with patch.object(confidence,'requested_slots',return_value=['a','b','c','d']):
            for paragraph in ('false','true'):
                with patch.dict(os.environ,KB_EVIDENCE_PARAGRAPH_OPTIONS=paragraph,KB_EVIDENCE_DYNAMIC_BUDGET='false'):
                    self.assertEqual(confidence.evidence_budget('q'),8)
                with patch.dict(os.environ,KB_EVIDENCE_PARAGRAPH_OPTIONS=paragraph,KB_EVIDENCE_DYNAMIC_BUDGET='true'):
                    self.assertEqual(confidence.evidence_budget('q'),12)

    def test_invalid_flags_fail_configuration_validation(self):
        for name in ('KB_EVIDENCE_PARAGRAPH_OPTIONS','KB_EVIDENCE_DYNAMIC_BUDGET'):
            with patch.dict(os.environ,{name:'perhaps'}),self.assertRaises(ValueError):
                rag_features.evidence_flags()


class EvidenceCacheNamespaceTests(unittest.TestCase):
    quote=test_cache.CacheTests.quote
    question=test_cache.CacheTests.question
    setUp=test_cache.CacheTests.setUp

    def test_all_four_combinations_have_distinct_cache_namespaces(self):
        hashes=[]
        with db.connect() as connection:
            args=(connection,'kb',dict(id=1,token_version=0),'user',confidence.Settings(),'prompt',12,dict(configured='1'))
            for paragraph,dynamic in [('false','false'),('true','false'),('false','true'),('true','true')]:
                with patch.dict(os.environ,KB_EVIDENCE_PARAGRAPH_OPTIONS=paragraph,KB_EVIDENCE_DYNAMIC_BUDGET=dynamic):
                    hashes.append(semantic_cache.namespace(*args))
            with patch.dict(os.environ,KB_EVIDENCE_PARAGRAPH_OPTIONS='false',KB_EVIDENCE_DYNAMIC_BUDGET='false'):
                self.assertEqual(semantic_cache.namespace(*args),hashes[0])
        self.assertEqual(len(set(hashes)),4)
