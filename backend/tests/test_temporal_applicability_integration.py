"""Request-to-publication tests for temporal policy, with only model/vector IO stubbed."""
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

import citations
import confidence
import db
import main
import rag
import request_timing
import semantic_cache
import sources
import test_citations as fixtures


class TemporalRequestTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CitationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.enterContext(patch.dict(os.environ, KB_TEMPORAL_APPLICABILITY_ENABLED='true',
            KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true', KB_CONFIDENCE_V2_ENABLED='true',
            RAG_CONFIDENCE_ENABLED='true', KB_TEMPORAL_AS_OF='2030-05-04', KB_CACHE_ENABLED='false'))
        self.old = self.document('first.md', '2020-01-01', '2029-12-31', '备份材料须保留21天。')
        self.current = self.document('second.md', '2030-01-01', '2035-12-31', '备份材料须保留37天。')
        self.search = self.enterContext(patch.object(rag, 'search', return_value=[
            dict(chunk_id=c['chunk_id'], excerpt=c['excerpt'], distance=.05,
                 metadata=dict(document_id=c['document_id'], kb_id='kb', version=1)) for c in (self.current, self.old)]))
        embed = self.enterContext(patch.object(rag, 'embeddings'))
        embed.return_value.aembed_query = AsyncMock(return_value=[1.0])

    def document(self, filename, start, end, quote):
        declaration = '版本状态：已废止。\n' if filename == 'first.md' else ''
        raw = (f'# 备份制度\n\n制度名称：备份制度\n{declaration}生效日期：{start}\n有效期至：{end}\n'
               f'\n## 备份材料\n{quote}').encode()
        return self.fixture.add_document(filename, raw, section=list(sources.sections(filename, raw))[-1])

    def ask(self, question, graph=False):
        room = self.fixture.client.post('/api/conversations', headers=self.fixture.auth(), json={'kb_id':'kb'}).json()['id']
        url = '/api/conversations/' + room + ('/graph/stream' if graph else '/stream')
        response = self.fixture.client.post(url, headers=self.fixture.auth(), json={'content':question})
        self.assertEqual(response.status_code, 200, response.text)
        terminal = next((part for part in response.text.split('\n\n') if part.startswith('event: done\n')), None)
        self.assertIsNotNone(terminal, response.text)
        return json.loads(terminal.split('\ndata: ', 1)[1])

    def test_historical_document_published_by_stream_and_graph(self):
        for graph in (False, True):
            with self.subTest(graph=graph):
                async def model(prompt, candidates, **kwargs):
                    self.assertEqual({item['document_id'] for item in candidates.values()}, {self.old['document_id']})
                    number, item = next(iter(candidates.items()))
                    choice = next(i for i,c in item['choices'].items() if c['text'] == '备份材料须保留21天。')
                    return json.dumps({'segments':[{'citations':[number], 'span':choice}]}), None
                with patch.object(main, 'stream_evidence_model', model):
                    result = self.ask('2027年，备份材料须保留几天？', graph=graph)
                self.assertEqual(result['disposition']['type'], 'answer')
                self.assertEqual([ref['document_id'] for ref in result['citations']], [self.old['document_id']])
                with db.connect() as c:
                    event = c.execute('SELECT thresholds,signals FROM confidence_events WHERE message_id=?',(result['id'],)).fetchone()
                self.assertEqual(json.loads(event['thresholds'])['temporal_anchor']['point'], '2027-05-04')
                self.assertEqual(json.loads(event['signals'])['temporal_applicability']['selected_points'], ['2027-05-04'])

    def test_absent_history_refuses_with_all_low_confidence_strategies(self):
        for strategy in ('refuse','clarify','handoff'):
            with self.subTest(strategy=strategy), patch.dict(os.environ, RAG_LOW_CONFIDENCE_ACTION=strategy):
                with patch.object(main, 'stream_evidence_model', side_effect=AssertionError('No valid historical source')):
                    result = self.ask('2016年，备份材料须保留几天？')
                self.assertEqual(result['disposition']['type'], 'refuse')
                self.assertEqual(result['citations'], [])

    def test_publication_rechecks_sql_even_if_candidate_carried_a_historical_point(self):
        settings = confidence.Settings.from_env('去年，备份材料须保留多久？')
        item = {**self.current, '_temporal_point':'2029-05-04'}
        span = next(n for n,choice in item['choices'].items() if choice['text'] == '备份材料须保留37天。')
        with db.connect() as c:
            _,refs,_,_,reports=citations.validate(c,'kb','user',json.dumps({'segments':[{'citations':[1],'span':span}]}),
                                                  {1:item},settings.publication_policy)
        self.assertEqual(refs, [])
        self.assertEqual(reports[0]['temporal_rejections'][0]['reason'], 'not_yet_effective_source')

    def test_cache_namespace_and_revalidation_use_requested_point(self):
        present = confidence.Settings.from_env('目前，备份材料须保留多久？')
        past = confidence.Settings.from_env('去年，备份材料须保留多久？')
        with patch.dict(os.environ, KB_TEMPORAL_APPLICABILITY_ENABLED='false'):
            off = confidence.Settings.from_env('去年，备份材料须保留多久？')
        with db.connect() as c:
            def partition(settings):
                return semantic_cache.namespace(c,'kb',dict(id=1,token_version=0),'user',settings,'test',12,{})
            self.assertEqual(len({partition(s) for s in (present,past,off)}),3)
            saved = dict(assessment=dict(level='high'), citations=[self.old])
            self.assertIsNotNone(semantic_cache.validate_snapshot(c,'kb','user',saved,past))
            self.assertIsNone(semantic_cache.validate_snapshot(c,'kb','user',saved,present))
        self.assertNotIn('temporal_anchor',off.snapshot())
        self.assertEqual(confidence.Settings(**past.snapshot()).publication_policy, past.publication_policy)

    def test_request_timing_preserves_selection_and_publication(self):
        question = '2027年，备份材料须保留几天？'
        policy = confidence.Settings.from_env(question)
        options = policy.retrieval_options(question)
        user = {'id':1, 'role':'user', 'department':None, 'token_version':0}

        def select_and_publish():
            candidates, _ = main.retrieve('kb',user,[1.0],query=question,**options)
            chosen, item = next(iter(candidates.items()))
            span = next(n for n,c in item['choices'].items() if c['text']=='备份材料须保留21天。')
            answer = json.dumps({'segments':[{'citations':[chosen], 'span':span}]})
            with db.connect() as conn:
                return candidates, citations.validate(conn,'kb','user',answer,candidates,policy.publication_policy)

        without_timing = select_and_publish()
        timings = {}
        token = request_timing.current.set(timings)
        try:
            with_timing = select_and_publish()
        finally:
            request_timing.current.reset(token)
        self.assertEqual(without_timing, with_timing)
        self.assertEqual([ref['document_id'] for ref in with_timing[1][1]], [self.old['document_id']])
        for phase in ('temporal_filter_ms','temporal_publication_ms'):
            self.assertGreater(timings[phase], 0)
