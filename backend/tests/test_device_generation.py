"""Exercise both real answer_events entry points; only external I/O is replaced."""
import asyncio
from dataclasses import replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import confidence
import field_binding
import main
import semantic_cache
from test_field_binding import candidate


class DeviceGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, device, retry):
        self.enterContext(patch.dict(os.environ,JWT_SECRET='device-generation-unit-test-secret-'*2))
        question='示例标本样本保存多久？'
        right=candidate('one','样本保存天数','## 样本保存天数\n该项留存四十天。')
        wrong=candidate('one','样本销毁期限','九十天内销毁。')
        pool=field_binding.prefer({1:wrong,2:right},question)
        settings=replace(confidence.Settings.from_env(question),field_binding_enabled=True)
        cache_settings=replace(semantic_cache.Settings.from_env(),enabled=True)
        turn={'conversation_id':'conversation','question':question,'settings':settings,'cache_settings':cache_settings,
              'intent':None,'kb_id':'kb','answer_id':2,'recent':[]}
        final='{"segments":[{"citations":[2],"span":1}]}'
        raw_outputs=['{"segments":[]}',final] if retry else [final]
        prompts=[]; stream_options=[]
        async def astream(prompt,**options):
            prompts.append(json.loads(prompt[1][1]));stream_options.append(options)
            yield SimpleNamespace(text=raw_outputs[len(prompts)-1],usage_metadata={'total_tokens':7})
        model=Mock();model.bind.return_value.astream.side_effect=astream
        embeddings=Mock();embeddings.aembed_query=AsyncMock(return_value=[1.0,0.0])
        user={'id':7,'username':'device','role':'user','token_version':0}
        done={'id':2,'content':'该项留存四十天。','citations':[],'confidence':None}
        with patch.object(main,'begin_answer_turn',return_value=turn), \
             patch.object(main,'device_conversation',return_value='conversation'), \
             patch.object(main,'has_ready_docs',return_value=True), \
             patch.object(main,'has_exact_cached_answer',return_value=False), \
             patch.object(main,'serve_cached',return_value=(None,('namespace',))), \
             patch.object(main,'retrieve',return_value=(pool,[])), \
             patch.object(main,'prepare_generation_evidence',return_value=pool), \
             patch.object(main.confidence,'rerank',side_effect=lambda c,*_:c), \
             patch.object(main.rag,'embeddings',return_value=embeddings), \
             patch.object(main.rag,'chat_model',return_value=model), \
             patch.object(main.semantic_cache,'model_revision',return_value={'revision':'1'}), \
             patch.object(main,'publish_turn',return_value=done) as publish, \
             patch.object(main,'close_stream_turn'), \
             patch.object(main.feedback_service,'enabled',return_value=False):
            if device:
                result=await main.device_answer(main.DeviceQuestion(kb_id='kb',question=question),user)
                self.assertEqual(result['answer'],done['content'])
            else:
                response=main.stream('conversation',main.Question(content=question),user)
                frames=[frame async for frame in response.body_iterator]
                self.assertTrue(any('event: done' in frame for frame in frames))
        self.assertEqual(prompts[0]['question'],question)
        self.assertEqual([row['number'] for row in prompts[0]['evidence']],[2,1])
        self.assertIn('direct_field_answer',prompts[0])
        self.assertEqual(len(prompts),2 if retry else 1)
        if retry:
            self.assertEqual([row['number'] for row in prompts[1]['evidence']],[1,2])
            self.assertNotIn('direct_field_answer',prompts[1])
        self.assertTrue(all(options.get('stream_usage') for options in stream_options))
        self.assertEqual(publish.call_args.args[13],(14 if retry else 7,'measured_reference'))

    async def test_device_question_preserves_field_priority(self):
        await self.exercise(device=True,retry=False)

    async def test_device_retry_accumulates_measured_tokens(self):
        await self.exercise(device=True,retry=True)

    async def test_web_stream_uses_same_field_priority_and_usage(self):
        await self.exercise(device=False,retry=True)
