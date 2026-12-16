import os
import sqlite3
import unittest
from unittest.mock import patch

import confidence
import main
import question_memory
import semantic_cache
import subject_binding as binding
import test_cache
import db


def candidate(identity, text):
    body = text.splitlines()[-1]
    return dict(chunk_id=identity, document_id=identity, filename='demo.md', excerpt=text,
                retrieval=90, rerank=90, distance=.1,
                choices={1: dict(text=body, start=text.index(body), end=len(text))})


class SubjectBindingTests(unittest.TestCase):
    question = '办理演示制度中的甲组，材料须保存多少天？'

    def test_structural_subject_and_field_extraction_without_values(self):
        request = binding.requests(self.question)[0]
        self.assertEqual(request['subject'], '甲组')
        self.assertIn('保存', request['field_terms'])
        for duration in ('九天', '88天'):
            item = candidate('a', '## 甲组\n其材料须保存' + duration + '。')
            self.assertEqual(binding.bind(request, item, item['choices'][1]['text'])['state'], 'bound')
        self.assertEqual([r['subject'] for r in binding.requests('甲组需要哪些材料；乙组需要哪些材料？')], ['甲组', '乙组'])

    def test_temporal_circumstance_is_not_a_subject_and_topic_nouns_keep_characters(self):
        self.assertEqual(binding.requests('回来之后多少天办理？')[0]['subject'],'')
        self.assertEqual(binding.requests('审核人在签收后何时结算？')[0]['subject'],'审核人')
        request=binding.requests('请假交接需要哪些内容？')[0]
        self.assertIn('请假',request['subject_terms'])
        self.assertEqual(binding.requests('遇到账号被盗应保留什么线索？')[0]['subject'],'账号被盗')

    def test_generic_phase_heading_and_partial_topic_match_stay_unknown(self):
        request=binding.requests('合同装订前提交什么定稿？')[0]
        item=candidate('a','## 申请前准备\n业务经办人确认合同文本，提交最终定稿。')
        proof=binding.bind(request,item,item['choices'][1]['text'])
        self.assertEqual(proof['state'],'unknown')
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            selected=binding.primary_choices(binding.annotate({1:item},'合同装订前提交什么定稿？'))
        self.assertIn(1,selected)

    def test_bound_short_answer_survives_longer_same_subject_paragraph(self):
        question='审核人在签收后什么时间结算？'
        text='## 结算\n审核人先检查材料。签收后，审核人在周五发起结算。'
        item=candidate('a',text)
        short='签收后，审核人在周五发起结算。'
        item['choices'][1]=dict(text=short,start=text.index(short),end=len(text))
        item['choices'][2]=dict(text=text,start=0,end=len(text))
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            annotated=binding.annotate({1:item},question)
            primary=binding.primary_choices(annotated)
        self.assertEqual(primary[1]['choices'][1]['text'],short)
        self.assertIn(2,primary[1]['choices'])

    def test_without_known_competition_model_input_keeps_original_prompt(self):
        question='审核人需要哪些材料？'
        candidates={1:candidate('a','## 审核人\n审核人的材料包括申请表。')}
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='false'):
            previous=main.prepare_generation_evidence(candidates,question)
            prompt=main.answer_prompt(question,previous)
            schema=main.evidence_response_format(previous)
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            selected=main.prepare_generation_evidence(candidates,question)
            self.assertEqual(main.answer_prompt(question,selected),prompt)
            self.assertEqual(main.evidence_response_format(selected),schema)
        self.assertEqual(binding.requests('代码评审重点检查什么？')[0]['subject'],'代码评审')

    def test_unnamed_content_field_can_match_its_topic_in_a_compound_question(self):
        question='甲组材料登记谁审批，乙组首次工单填哪些内容？'
        item=candidate('a','## 乙组首次工单\n乙组首次工单填写用途和系统，经主管审批。')
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            primary=binding.primary_choices(binding.annotate({1:item},question))
        self.assertIn(1,primary)
        self.assertTrue(any(x['state']=='bound' for x in primary[1]['_subject_bindings'][1]))

    def test_unknown_subject_or_field_never_vetoes(self):
        request = binding.requests('该流程需要哪些材料？')[0]
        self.assertEqual(request['subject'], '')
        item = candidate('a', '## 乙组\n其材料须保存九天。')
        self.assertEqual(binding.bind(request, item, item['choices'][1]['text'])['state'], 'unknown')
        request = binding.requests(self.question)[0]
        self.assertEqual(binding.bind(request, item, '没有提供的文字。')['state'], 'unknown')
        self.assertEqual(binding.bind(request, candidate('b', '## 乙组\n工作人员按要求办理。'), '工作人员按要求办理。')['state'], 'unknown')
        candidates={1:item}
        item['_subject_context']=dict(temporal_blocked=True)
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='false'):
            before=main.answer_prompt('该流程需要哪些材料？',candidates)
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            self.assertIs(binding.primary_choices(binding.annotate(candidates,'该流程需要哪些材料？')),candidates)
            self.assertEqual(main.answer_prompt('该流程需要哪些材料？',candidates),before)

    def test_heading_and_same_paragraph_pointer_binding_without_name_in_span(self):
        request = binding.requests(self.question)[0]
        item = candidate('a', '## 甲组\n其材料须保存九天。')
        quote = item['choices'][1]['text']
        self.assertNotIn('甲组', quote)
        self.assertEqual(binding.bind(request, item, quote)['state'], 'bound')
        item = candidate('a', '其材料须保存九天。')
        item['_subject_context'] = dict(heading='甲组', before='')
        self.assertEqual(binding.bind(request, item, quote)['state'], 'bound')

    def test_direct_other_subject_overrides_heading_and_neighbor_sentence(self):
        request = binding.requests(self.question)[0]
        item = candidate('a', '## 甲组\n甲组的材料须保存九天。乙组的材料须保存八天。')
        proof = binding.bind(request, item, '乙组的材料须保存八天。')
        self.assertEqual(proof['state'], 'unbound')
        self.assertEqual(proof['actual_subject'], '乙组')

    def test_pointer_uses_nearest_named_owner_in_same_paragraph(self):
        request = binding.requests(self.question)[0]
        item = candidate('a', '甲组的负责人签字。乙组的负责人复核。其材料须保存九天。')
        proof = binding.bind(request, item, '其材料须保存九天。')
        self.assertEqual(proof['state'], 'unbound')
        self.assertEqual(proof['actual_subject'], '乙组')

    def test_non_pointer_sentence_does_not_inherit_a_prior_multi_clause_owner(self):
        question='审核人在审批后何时发起结算？'
        exact='审批后，审核人在下一批次发起结算。'
        text='## 审批与结算\n业务先由负责人核对材料，涉及预算的由主管确认。'+exact
        item=candidate('a',text)
        request=binding.requests(question)[0]
        self.assertEqual(binding.bind(request,item,exact)['state'],'bound')
        self.assertEqual(binding.bind(request,item,text)['state'],'bound')
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            primary=binding.primary_choices(binding.annotate({1:item},question))
        self.assertIn(1,primary)

    def test_pointer_inherits_field_and_owner_from_original_paragraph(self):
        request=binding.requests(self.question)[0]
        for owner,state in [('甲组','bound'),('乙组','unbound')]:
            text=f'## {owner}\n{owner}的材料须保存九天。\n上述要求适用于本节。'
            item=candidate('a',text)
            proof=binding.bind(request,item,'上述要求适用于本节。')
            self.assertEqual(proof['state'],state)

    def test_no_positive_binding_never_deletes_the_entire_context(self):
        candidates={1:candidate('a','## 乙组\n乙组的材料须保存八天。')}
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            selected=binding.primary_choices(binding.annotate(candidates,self.question))
            self.assertEqual(selected[1]['choices'],candidates[1]['choices'])
            self.assertFalse(selected[1]['_subject_intervened'])
            self.assertEqual(binding.preferred_spans(selected,self.question),[])

    def test_single_field_preference_preserves_unknown_choices_and_requires_answer_detail(self):
        text='## 甲组\n其材料须保存九天。'
        candidates={1:candidate('a',text),2:candidate('u','按现场情况处理。'),
                    3:candidate('b','## 乙组\n乙组的材料须保存八天。')}
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            selected=binding.primary_choices(binding.annotate(candidates,self.question))
            preferred=binding.preferred_spans(selected,self.question)
            self.assertEqual(preferred,[dict(citations=[1],span=1)])
            self.assertEqual(selected[2]['choices'],candidates[2]['choices'])
            schema=main.evidence_response_format(selected)['json_schema']['schema']
            self.assertIn(2,[b['properties']['citations']['items']['enum'][0]
                             for b in schema['properties']['segments']['items']['anyOf']])

    def test_preference_ranks_the_direct_field_span_instead_of_paragraph_fallback(self):
        question='审核人在审批后何时发起结算？'
        text='## 审核人结算\n审批后，审核人在周五发起结算。日期变更时在系统说明。'
        item=candidate('a',text)
        exact='审批后，审核人在周五发起结算。'
        item['choices']={1:dict(text=exact),2:dict(text='日期变更时在系统说明。'),3:dict(text=text)}
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            annotated=binding.annotate({1:item},question)
            annotated[1]['_subject_intervened']=True
            preferred=binding.preferred_spans(annotated,question)
        self.assertEqual(preferred,[dict(citations=[1],span=1)])

    def test_candidate_preference_keeps_backup_and_original_scores(self):
        candidates = {1: candidate('b', '## 乙组\n乙组的材料须保存八天。'),
                      2: candidate('a', '## 甲组\n其材料须保存九天。')}
        with patch.dict(os.environ, KB_SUBJECT_BINDING_ENABLED='true'):
            selected = confidence.select_evidence(candidates, limit=1, question=self.question)
            all_items = binding.annotate(candidates, self.question)
        self.assertEqual(selected[1]['chunk_id'], 'a')
        self.assertEqual(list(all_items), [2, 1])
        self.assertEqual(all_items[1]['rerank'], 90)
        self.assertNotIn('_subject_bindings', candidates[1])

    def test_gate_requires_bound_and_all_same_field_selected_unbound(self):
        candidates = {1: candidate('b', '## 乙组\n乙组的材料须保存八天。'),
                      2: candidate('a', '## 甲组\n其材料须保存九天。')}
        wrong = dict(valid=True, quote=candidates[1]['choices'][1]['text'], chunk_ids=['b'])
        correct = dict(valid=True, quote=candidates[2]['choices'][1]['text'], chunk_ids=['a'])
        self.assertTrue(binding.check(self.question, candidates, [wrong])['mismatch'])
        self.assertFalse(binding.check(self.question, {1:candidates[1]}, [wrong])['mismatch'])
        self.assertFalse(binding.check(self.question, candidates, [wrong, correct])['mismatch'])
        unknown = dict(valid=True, quote='材料须保存九天。', chunk_ids=['a'])
        neutral = candidate('a', '材料须保存九天。')
        self.assertFalse(binding.check(self.question, {**candidates,3:neutral}, [wrong,unknown])['mismatch'])
        settings = confidence.Settings(v2_enabled=True, subject_binding_enabled=True)
        result = confidence.assess(self.question, self.question, False, candidates, [wrong], 'verified', settings)
        self.assertIn('subject_mismatch', result['gates'])
        self.assertEqual(result['level'], 'low')
        self.assertEqual(result['score'], min(result['raw_score'], 59))
        self.assertEqual(confidence.action_for(result, settings), 'refuse')

    def test_question_pointer_uses_existing_inherited_current_request(self):
        question = '该流程需要哪些材料？'
        prior = '甲组如何申请？'
        resolved = question_memory.current_request(question, prior + '\n' + question, True)
        self.assertTrue(any('甲组' in r['subject'] for r in binding.requests(resolved)))

    def test_structural_context_walks_back_to_owning_heading(self):
        raw = '# 演示\n\n## 甲组\n\n处理说明。\n\n其材料须保存九天。'
        import sources
        sections = list(sources.sections('demo.md', raw.encode()))
        section = sections[-1]
        connection = sqlite3.connect(':memory:')
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        connection.execute('CREATE TABLE documents(id,filename,content)')
        connection.execute('INSERT INTO documents VALUES(?,?,?)', ('a','demo.md',raw.encode()))
        item = candidate('a', section.text)
        item['locator'] = {**section.locator, 'start':0, 'end':len(section.text)}
        with patch.dict(os.environ, KB_SUBJECT_BINDING_ENABLED='true'):
            enriched = binding.attach_context(connection, {1:item})[1]
        self.assertEqual(enriched['_subject_context']['heading'], '甲组')
        self.assertEqual(binding.bind(binding.requests(self.question)[0], enriched, section.text)['state'], 'bound')

    def test_spreadsheet_binds_same_row_not_neighbor_row(self):
        item = candidate('a', 'B2: 材料须保存九天。')
        item['_subject_context'] = dict(cells=[
            dict(address='A1',text='甲组'),dict(address='B1',text='材料须保存八天。'),
            dict(address='A2',text='乙组'),dict(address='B2',text='材料须保存九天。')])
        proof = binding.bind(binding.requests(self.question)[0], item, '材料须保存九天。')
        self.assertEqual(proof['state'], 'unbound')
        self.assertEqual(proof['actual_subject'], '乙组')

    def test_markdown_table_rows_do_not_inherit_neighbor_subject(self):
        item=candidate('a','| 主体 | 保存期限 |\n| 甲组 | 材料须保存八天。 |\n| 乙组 | 材料须保存九天。 |')
        request=binding.requests(self.question)[0]
        self.assertEqual(binding.bind(request,item,'材料须保存九天。')['state'],'unbound')
        self.assertEqual(binding.bind(request,item,'材料须保存八天。')['state'],'bound')

    def test_modal_condition_under_requested_heading_is_not_other_subject(self):
        request=binding.requests('甲组需要谁批准？')[0]
        item=candidate('a','## 甲组\n超出标准须取得负责人批准。')
        self.assertEqual(binding.bind(request,item,item['choices'][1]['text'])['state'],'bound')

    def test_primary_choices_keep_unknown_and_retain_wrong_or_expired_backups(self):
        candidates={1:candidate('a','## 甲组\n甲组的材料须保存九天。'),
                    2:candidate('b','## 乙组\n乙组的材料须保存八天。'),
                    3:candidate('c','无主体说明。'),
                    4:candidate('d','## 甲组\n甲组的材料须保存七天。')}
        candidates[4]['_subject_context']=dict(temporal_blocked=True)
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true'):
            enriched=binding.annotate(candidates,self.question)
            primary=binding.primary_choices(enriched)
        self.assertEqual(set(primary),{1,3})
        self.assertEqual(set(primary[1]['_subject_deferred_candidates']),{2,4})
        self.assertEqual(primary[3]['choices'],candidates[3]['choices'])
        self.assertEqual(candidates[2]['choices'][1]['text'],'乙组的材料须保存八天。')

    def test_off_is_identity_and_configuration_checkpoint_defaults_stay_off(self):
        candidates = {1:candidate('a','材料须保存九天。')}
        with patch.dict(os.environ):
            os.environ.pop('KB_SUBJECT_BINDING_ENABLED', None)
            self.assertTrue(binding.enabled())
            self.assertTrue(confidence.Settings.from_env().subject_binding_enabled)
        with patch.dict(os.environ, KB_SUBJECT_BINDING_ENABLED='false'):
            self.assertIs(binding.annotate(candidates, self.question), candidates)
            self.assertIs(binding.attach_context(None, candidates), candidates)
            self.assertFalse(confidence.Settings.from_env().subject_binding_enabled)
        with patch.dict(os.environ, KB_SUBJECT_BINDING_ENABLED='true', KB_TEMPORAL_APPLICABILITY_ENABLED='false',
                        KB_FIELD_BINDING_ENABLED='false'):
            settings = confidence.Settings.from_env()
            self.assertTrue(settings.snapshot()['subject_binding_enabled'])
            self.assertEqual(settings.rule_version,'confidence-v13-subject-binding')
        self.assertFalse(confidence.Settings(**confidence.Settings().snapshot()).subject_binding_enabled)
        with patch.dict(os.environ, KB_SUBJECT_BINDING_ENABLED='invalid'), self.assertRaises(ValueError):
            confidence.Settings.from_env()


class SubjectCacheNamespaceTests(unittest.TestCase):
    quote = test_cache.CacheTests.quote
    question = test_cache.CacheTests.question
    setUp = test_cache.CacheTests.setUp

    def test_enabled_and_disabled_namespaces_are_disjoint(self):
        with db.connect() as connection:
            args=(connection,'kb',dict(id=1,token_version=0),'user')
            a=semantic_cache.namespace(*args,confidence.Settings(subject_binding_enabled=False),'prompt',12,dict(configured='1'))
            b=semantic_cache.namespace(*args,confidence.Settings(subject_binding_enabled=True),'prompt',12,dict(configured='1'))
        self.assertNotEqual(a,b)


class SubjectPublicationTests(unittest.TestCase):
    quote='甲组的材料须保存九天。'
    question='甲组的材料需要保存多少天？'
    setUp=test_cache.CacheTests.setUp
    call=test_cache.CacheTests.call
    ask=test_cache.CacheTests.ask

    def test_enabled_http_publication_and_cache_reuse_keep_bound_answer(self):
        with patch.dict(os.environ,KB_SUBJECT_BINDING_ENABLED='true',KB_CONFIDENCE_V2_ENABLED='true',
                        KB_FIELD_BINDING_ENABLED='false',
                        KB_TEMPORAL_APPLICABILITY_ENABLED='false',
                        KB_TEMPORAL_PUBLICATION_GUARD_ENABLED='true',KB_TEMPORAL_AS_OF='2026-12-02'):
            _,first=self.ask()
            self.assertEqual(first['disposition']['type'],'answer')
            self.assertEqual(first['citations'][0]['excerpt'],self.quote)
            with db.connect() as connection:
                event=connection.execute('SELECT * FROM confidence_events WHERE message_id=?',(first['id'],)).fetchone()
                self.assertEqual(event['rule_version'],'confidence-v13-subject-binding')
            _,second=self.ask()
            self.assertTrue(second['cache']['hit'])
            self.assertEqual(second['disposition']['type'],'answer')
            self.assertEqual(self.model_calls,1)
            with patch.dict(os.environ, KB_SUBJECT_BINDING_ENABLED='false'):
                _, disabled = self.ask()
                self.assertNotIn('cache', disabled)
                self.assertEqual(disabled['disposition']['type'], 'answer')
                self.assertEqual(self.model_calls, 2)
                _, disabled_reused = self.ask()
                self.assertTrue(disabled_reused['cache']['hit'])
            _, enabled_again = self.ask()
            self.assertTrue(enabled_again['cache']['hit'])
            self.assertEqual(self.model_calls, 2)
