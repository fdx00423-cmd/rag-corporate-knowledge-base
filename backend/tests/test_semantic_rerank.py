import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

import confidence
import request_timing
import semantic_rerank


class SemanticRerankTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'KB_SEMANTIC_RERANK_ENABLED': 'true'}))
        self.items = {
            1: dict(chunk_id='lexical', document_id='a', filename='backup.txt', excerpt='backup retention', distance=.2),
            2: dict(chunk_id='synonym', document_id='b', filename='manual.txt', excerpt='restore points expire monthly', distance=.3),
        }

    def lexical(self):
        with patch.dict(os.environ, {'KB_SEMANTIC_RERANK_ENABLED': 'false'}):
            return confidence.rerank(self.items, 'backup retention', .75)

    def test_disabled_is_identical_to_original_scores_order_and_fields(self):
        with patch.dict(os.environ, {'KB_SEMANTIC_RERANK_ENABLED': 'false'}), patch.object(semantic_rerank, 'score') as score:
            ranked = confidence.rerank(self.items, 'backup retention', .75)
        score.assert_not_called()
        self.assertEqual([item['chunk_id'] for item in ranked.values()], ['lexical', 'synonym'])
        self.assertEqual([item['rerank'] for item in ranked.values()], [100, 0])
        self.assertEqual([item['retrieval'] for item in ranked.values()],
                         [100 * (1 - .2/.75), 100 * (1 - .3/.75)])
        self.assertEqual(set(ranked[1]), set(self.items[1]) | {'retrieval', 'rerank', 'number'})

    def test_success_fuses_into_gate_field_and_preserves_lexical_support(self):
        original = json.dumps(self.items, sort_keys=True)
        with patch.object(semantic_rerank, 'provider_scores', return_value=[10, 90]):
            ranked = confidence.rerank(self.items, 'backup retention', .75)
        self.assertEqual([item['rerank'] for item in ranked.values()], [100, 45])
        self.assertEqual([item['semantic_rerank'] for item in ranked.values()], [10, 90])
        self.assertEqual([item['lexical_rerank'] for item in ranked.values()], [100, 0])
        self.assertEqual(len(confidence.select_evidence(ranked)), 2)
        self.assertEqual(json.dumps(self.items, sort_keys=True), original)

    def test_all_provider_failures_return_exact_lexical_result(self):
        for error in (TimeoutError(), ValueError('bad JSON'), RuntimeError('provider unavailable'), KeyError('choices')):
            with self.subTest(error=type(error)), patch.object(semantic_rerank, 'provider_scores', side_effect=error):
                self.assertEqual(confidence.rerank(self.items, 'backup retention', .75), self.lexical())

    def test_timeout_and_busy_are_bounded_without_spawning_more_provider_work(self):
        release, started, exited = threading.Event(), threading.Event(), threading.Event()
        def blocked(*args):
            started.set()
            try:
                release.wait(1)
                return [100, 100]
            finally:
                exited.set()
        with patch.object(semantic_rerank, 'TIMEOUT_SECONDS', .03), patch.object(semantic_rerank, 'provider_scores', side_effect=blocked) as provider:
            try:
                begin = time.monotonic()
                self.assertEqual(confidence.rerank(self.items, 'backup retention', .75), self.lexical())
                self.assertLess(time.monotonic() - begin, .25)
                self.assertTrue(started.is_set())
                self.assertEqual(confidence.rerank(self.items, 'backup retention', .75), self.lexical())
                self.assertEqual(provider.call_count, 1)
            finally:
                release.set()
                self.assertTrue(exited.wait(1))
        # Ensure the timed-out result is never applied to a later request.
        with patch.object(semantic_rerank, 'provider_scores', return_value=[0, 0]):
            ranked = confidence.rerank(self.items, 'backup retention', .75)
        self.assertEqual(ranked[2]['rerank'], 0)

    def test_timing_is_recorded_for_success_and_fallback(self):
        for failure in (False, True):
            timings = {}
            token = request_timing.current.set(timings)
            try:
                with patch.object(semantic_rerank, 'provider_scores', return_value=[0, 0],
                                  side_effect=ValueError() if failure else None):
                    confidence.rerank(self.items, 'backup retention', .75)
                self.assertGreater(timings['semantic_rerank_ms'], 0)
            finally:
                request_timing.current.reset(token)

    def test_strict_json_rejects_missing_duplicate_unknown_and_invalid_scores(self):
        good = dict(scores=[dict(id=2, score=83), dict(id=1, score=0)])
        self.assertEqual(semantic_rerank.parse_scores(json.dumps(good), 2), [0, 83])
        invalid = ['not json', '[]', '{}', '{"scores":null}',
                   json.dumps(dict(scores=[dict(id=1, score=10)])),
                   json.dumps(dict(scores=[dict(id=1, score=10), dict(id=1, score=20)]))]
        for field, value in [('id', True), ('id', 3), ('id', '1'), ('score', True), ('score', -1),
                             ('score', 101), ('score', float('nan')), ('score', float('inf')), ('score', '80')]:
            bad = json.loads(json.dumps(good))
            bad['scores'][1][field] = value
            invalid.append(json.dumps(bad))
        invalid.append(json.dumps({**good, 'extra': 1}))
        for content in invalid:
            with self.subTest(content=content), self.assertRaises((ValueError, TypeError)):
                semantic_rerank.parse_scores(content, 2)

    def test_http_request_keeps_model_parameters_and_has_no_retries(self):
        response = Mock()
        response.json.return_value = {'choices': [{'message': {'content': '{"scores":[{"id":1,"score":80}]}'}}]}
        with patch('rag.provider', return_value={'base_url': 'http://localhost/v1', 'api_key': 'test'}), \
             patch.dict(os.environ, {'CHAT_MODEL': 'same-model', 'CHAT_REASONING_EFFORT': 'none'}), \
             patch.object(semantic_rerank.httpx, 'Client') as client:
            client.return_value.__enter__.return_value.post.return_value = response
            self.assertEqual(semantic_rerank.provider_scores('question', [self.items[1]]), [80])
        client.assert_called_once_with(timeout=2.0, trust_env=False)
        call = client.return_value.__enter__.return_value.post.call_args
        self.assertEqual(call.args[0], 'http://localhost/v1/chat/completions')
        self.assertEqual((call.kwargs['json']['model'], call.kwargs['json']['temperature'],
                          call.kwargs['json']['reasoning_effort']), ('same-model', 0, 'none'))

    def test_empty_candidates_make_no_provider_call(self):
        with patch.object(semantic_rerank, 'score') as score:
            self.assertEqual(confidence.rerank({}, 'question', .75), {})
        score.assert_not_called()
