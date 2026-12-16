import json
import os
import unittest
from unittest.mock import patch

import confidence
import db
import rag_features
import test_cache


class FeatureDefaultsTests(unittest.TestCase):
    def test_temporal_applicability_defaults_on_and_explicit_false_restores_guard(self):
        with patch.dict(os.environ,KB_CONFIDENCE_V2_ENABLED='true',
                        KB_FIELD_BINDING_ENABLED='false',
                        KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true',KB_TEMPORAL_AS_OF='2026-12-02'):
            os.environ.pop('KB_TEMPORAL_APPLICABILITY_ENABLED',None)
            default = confidence.Settings.from_env('去年的标准是什么？')
            os.environ['KB_TEMPORAL_APPLICABILITY_ENABLED'] = 'false'
            off = confidence.Settings.from_env('去年的标准是什么？')
        self.assertEqual(default.temporal_anchor['point'],'2025-12-02')
        self.assertEqual(default.rule_version,'confidence-v14-temporal-applicability')
        self.assertEqual(off.publication_policy,'2026-12-02')
        self.assertNotIn('temporal_anchor',off.snapshot())

    def test_new_request_defaults_and_explicit_legacy_checkpoint_are_distinct(self):
        with patch.dict(os.environ):
            # This test freezes the earlier T3/temporal defaults in isolation.
            os.environ['KB_FIELD_BINDING_ENABLED'] = 'false'
            os.environ['KB_SUBJECT_BINDING_ENABLED'] = 'false'
            os.environ['KB_TEMPORAL_APPLICABILITY_ENABLED'] = 'false'
            for name in ['KB_CONFIDENCE_V2_ENABLED','KB_TEMPORAL_PUBLICATION_GUARD_ENABLED',
                         'KB_EVIDENCE_PARAGRAPH_OPTIONS','KB_EVIDENCE_DYNAMIC_BUDGET']:
                os.environ.pop(name,None)
            current=confidence.Settings.from_env()
            self.assertTrue(current.v2_enabled and current.temporal_guard_enabled)
            self.assertEqual(current.rule_version,'confidence-v12-temporal-publication')
            self.assertIsNotNone(current.temporal_as_of)
            self.assertEqual(rag_features.evidence_flags(),dict(KB_EVIDENCE_PARAGRAPH_OPTIONS=True,KB_EVIDENCE_DYNAMIC_BUDGET=True))
        legacy=confidence.Settings(**dict(high=80,medium=60,strategy='refuse',enabled=True))
        self.assertFalse(legacy.v2_enabled or legacy.temporal_guard_enabled)
        self.assertEqual(legacy.rule_version,'confidence-v10-contextual-coverage')


class DefaultTurnTests(unittest.TestCase):
    quote=test_cache.CacheTests.quote
    question=test_cache.CacheTests.question
    setUp=test_cache.CacheTests.setUp
    call=test_cache.CacheTests.call
    ask=test_cache.CacheTests.ask

    def test_default_request_persists_v12_and_reuses_only_its_validated_cache(self):
        with patch.dict(os.environ):
            os.environ.pop('KB_CONFIDENCE_V2_ENABLED',None)
            os.environ.pop('KB_TEMPORAL_PUBLICATION_GUARD_ENABLED',None)
            _,first=self.ask()
            _,second=self.ask()
        self.assertEqual(first['disposition']['type'],'answer')
        self.assertTrue(second['cache']['hit'])
        self.assertEqual(self.model_calls,1)
        with db.connect() as connection:
            row=connection.execute('SELECT rule_version,thresholds FROM confidence_events WHERE message_id=?',(first['id'],)).fetchone()
        self.assertEqual(row['rule_version'],'confidence-v12-temporal-publication')
        self.assertTrue(json.loads(row['thresholds'])['v2_enabled'])
        self.assertTrue(json.loads(row['thresholds'])['temporal_guard_enabled'])
