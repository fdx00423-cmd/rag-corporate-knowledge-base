import json
import os
import unittest
from unittest.mock import patch

import citations
import confidence
import db
import graph_pipeline
import sources
import temporal_evidence
import test_citations as fixtures


class TemporalDeclarationTests(unittest.TestCase):
    def inspect(self, text, as_of='2026-12-02', filename='ordinary-policy.md'):
        return temporal_evidence.inspect(filename,text.encode(),as_of)

    def test_only_explicit_preamble_declarations_can_retire_a_source(self):
        old=self.inspect('# 制度\n\n版本状态：已废止。于2026年10月31日废止。\n\n## 规定\n保留21天。')
        self.assertTrue(old['blocked'])
        self.assertEqual(old['reason'],'expired_source')
        self.assertIn('2026年10月31日',old['source_quote'])
        current=self.inspect('# 制度\n\n版本状态：现行有效。自2026年11月1日起生效，替代2024版。\n\n## 规定\n保留37天。')
        self.assertFalse(current['blocked'])
        self.assertFalse(self.inspect('# 普通制度\n\n没有有效期声明。',filename='policy-2024.md')['blocked'])
        self.assertFalse(self.inspect('# 普通制度\n\n## 培训示例\n版本状态：已废止。')['blocked'])

    def test_effective_and_expiry_boundaries_are_explicit(self):
        self.assertTrue(self.inspect('生效日期：2027-01-01')['blocked'])
        self.assertFalse(self.inspect('生效日期：2026-12-02')['blocked'])
        self.assertFalse(self.inspect('有效期至：2026-12-02')['blocked'])
        self.assertTrue(self.inspect('有效期至：2026-12-01')['blocked'])
        self.assertTrue(self.inspect('废止日期：2026-12-02')['blocked'])
        self.assertFalse(self.inspect('废止日期：2026-12-03')['blocked'])
        self.assertFalse(self.inspect('版本状态：已废止。于2026年10月31日废止。',as_of='2026-10-30')['blocked'])

    def test_supersession_english_and_invalid_dates_have_auditable_reasons(self):
        self.assertEqual(self.inspect('版本状态：已被新的有效制度取代。')['reason'],'superseded_source')
        self.assertEqual(self.inspect('Status: superseded')['reason'],'superseded_source')
        self.assertTrue(self.inspect('Valid until: 2025-12-31')['blocked'])
        self.assertEqual(self.inspect('失效日期：2026-02-31')['reason'],'uncertain_validity_date')

    def test_settings_freeze_date_and_isolate_rule_without_changing_legacy(self):
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='false',KB_CONFIDENCE_V2_ENABLED='true',KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true',KB_TEMPORAL_AS_OF='2026-12-02',
                        KB_TEMPORAL_APPLICABILITY_ENABLED='false',KB_FIELD_BINDING_ENABLED='false'):
            settings=confidence.Settings.from_env()
        self.assertEqual(settings.temporal_policy,'2026-12-02')
        self.assertEqual(settings.rule_version,'confidence-v12-temporal-publication')
        self.assertEqual(confidence.Settings(**settings.snapshot()).temporal_policy,'2026-12-02')
        self.assertEqual(confidence.Settings().rule_version,'confidence-v10-contextual-coverage')
        self.assertEqual(confidence.Settings().snapshot(),dict(high=80,medium=60,strategy='refuse'))


class TemporalPublicationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.CitationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.settings=confidence.Settings(v2_enabled=True,temporal_guard_enabled=True,temporal_as_of='2026-12-02')

    def candidate(self, retired, quote):
        declaration='已废止。于2026年10月31日废止。' if retired else '现行有效。自2026年11月1日起生效。'
        raw=('# 演示制度\n\n版本状态：'+declaration+'\n\n## 备份\n'+quote).encode()
        section=list(sources.sections('policy.md',raw))[-1]
        item=self.fixture.add_document('policy.md',raw,section=section)
        span=next(number for number,choice in item['choices'].items() if choice['text']==quote)
        return item,span

    def test_selected_expired_fragment_is_removed_without_removing_current_fragment(self):
        old,old_span=self.candidate(True,'备份保留21天。')
        new,new_span=self.candidate(False,'备份保留37天。')
        raw=json.dumps(dict(segments=[dict(citations=[1],span=old_span),dict(citations=[2],span=new_span)]))
        with db.connect() as connection:
            legacy=citations.validate(connection,'kb','user',raw,{1:old,2:new})
            guarded=citations.validate(connection,'kb','user',raw,{1:old,2:new},self.settings.temporal_policy)
        self.assertEqual(len(legacy[1]),2)
        content,refs,status,checks,reports=guarded
        self.assertEqual(status,'verified')
        self.assertEqual([item['excerpt'] for item in refs],['备份保留37天。'])
        self.assertEqual(content,'备份保留37天。 [1]')
        self.assertIn('temporal_evidence_expired',[reason for _,_,reason in checks])
        self.assertEqual(reports[0]['temporal_rejections'][0]['document_id'],old['document_id'])
        self.assertEqual(reports[0]['temporal_rejections'][0]['source_quote'],'版本状态：已废止。于2026年10月31日废止。')

    def test_stream_refuses_when_only_temporally_invalid_evidence_remains(self):
        old,span=self.candidate(True,'备份保留21天。')
        with patch.dict(os.environ,RAG_CONFIDENCE_ENABLED='true',KB_CONFIDENCE_V2_ENABLED='true',
                        KB_TEMPORAL_APPLICABILITY_ENABLED='false',
                        KB_FIELD_BINDING_ENABLED='false',
                        KB_SUBJECT_BINDING_ENABLED='false',KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true',KB_TEMPORAL_AS_OF='2026-12-02',KB_CACHE_ENABLED='false'):
            answer,checks,_=self.fixture.run_stream(dict(segments=[dict(citations=[1],span=span)]),candidate=old)
        self.assertEqual(answer['disposition']['type'],'refuse')
        self.assertEqual(answer['citations'],[])
        self.assertIn('temporal_evidence_expired',[item['reason'] for item in checks])
        with db.connect() as connection:
            event=connection.execute('SELECT rule_version,signals FROM confidence_events ORDER BY message_id DESC LIMIT 1').fetchone()
        self.assertEqual(event['rule_version'],'confidence-v12-temporal-publication')
        self.assertTrue(json.loads(event['signals'])['temporal_guard']['rejected'])

    def test_temporal_removal_creating_a_single_gap_is_still_withheld(self):
        candidate=dict(chunk_id='c',document_id='d',excerpt='备份保留30天。',filename='备份.md',
                       distance=.1,retrieval=100,rerank=100,choices={1:dict(text='备份保留30天。')})
        reports=[dict(valid=True,chunk_ids=['c'],quote='备份保留30天。'),
                 dict(valid=False,chunk_ids=[],quote='VPN通过服务台申请。',temporal_rejections=[dict(blocked=True,document_id='old',chunk_id='old')])]
        question='备份保留多久；VPN如何申请？'
        result=graph_pipeline.assess_answer(question,question,False,{1:candidate},reports,'verified',self.settings)
        self.assertEqual(result['signals']['coverage']['covered_slots'],1)
        self.assertEqual(result['signals']['coverage']['requested_slots'],2)
        self.assertEqual(result['level'],'low')
        self.assertEqual(result['score'],59)
        self.assertIn('temporal_coverage_gap',result['signals']['gate_policy']['hard'])
