"""Topic carry-over uses scoped retrieval context and never a history prompt."""
import json
import unittest
from unittest.mock import patch

import db
import main
import test_cache


class FollowupUAT(unittest.TestCase):
    quote = '报销流程为提交申请后由主管审批。报销材料包括发票和支付凭证。'
    question = '报销流程是什么？'
    setUp = test_cache.CacheTests.setUp
    call = test_cache.CacheTests.call

    def room(self):
        return self.call('POST', '/api/conversations', status=201, json={'kb_id': 'kb'}).json()['id']

    def turn(self, room, question):
        response = self.call('POST', f'/api/conversations/{room}/stream', json={'content': question})
        block = next(item for item in response.text.split('\n\n') if item.startswith('event: done\n'))
        return json.loads(block.split('\ndata: ', 1)[1])

    def test_expense_pronoun_resolves_topic_but_history_and_cache_stay_out(self):
        room = self.room()
        with db.connect() as c:
            c.execute("INSERT INTO messages(conversation_id,role,content) VALUES(?,'user','PRIVATE_HISTORY_SENTINEL')", (room,))
        first = self.turn(room, self.question)
        self.assertEqual(first['disposition']['type'], 'answer')
        self.raw = '{"segments":[{"citations":[1],"span":2}]}'
        with patch.object(main, 'answer_prompt', wraps=main.answer_prompt) as prompts:
            second = self.turn(room, '那需要哪些材料？')
        self.assertEqual(second['disposition']['type'], 'answer')
        self.assertIn('发票和支付凭证', second['content'])
        self.assertNotIn('cache', second)
        resolved = prompts.call_args.args[0]
        self.assertIn('报销', resolved)
        self.assertIn('材料', resolved)
        rendered = str(prompts.return_value) if not prompts.call_args else str(main.answer_prompt(*prompts.call_args.args))
        self.assertNotIn('PRIVATE_HISTORY_SENTINEL', rendered)
        self.assertNotIn(self.question, rendered)
        self.assertNotIn('previous_questions', rendered)
        self.assertEqual(self.model_calls, 2)
        with db.connect() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM cache_events WHERE message_id=? AND outcome=\'hit\'', (second['id'],)).fetchone()[0], 0)

    def test_new_session_and_department_change_do_not_inherit_old_topic(self):
        room = self.room()
        self.turn(room, self.question)
        self.raw = '{"segments":[{"citations":[1],"span":2}]}'
        for target, change in ((self.room(), False), (room, True)):
            if change:
                with db.connect() as c:
                    c.execute("UPDATE users SET department='研发部' WHERE id=1")
            with patch.object(main, 'answer_prompt', wraps=main.answer_prompt) as prompts:
                answer = self.turn(target, '那需要哪些材料？')
            self.assertEqual(answer['disposition']['type'], 'clarify')
            self.assertNotIn('ticket_id', answer['disposition'])
            if prompts.called:
                self.assertNotIn('报销', prompts.call_args.args[0])
            self.assertNotIn('cache', answer)
