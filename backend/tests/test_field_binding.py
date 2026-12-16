import json
import os
from pathlib import Path
import sqlite3
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import confidence
import field_binding
import request_timing
import sources


def candidate(identity, field, quote, *, source='示例标本', locator=None, cells=(), headers=None):
    return dict(document_id=identity,chunk_id=identity+field,filename=source+'.md',excerpt=quote,locator=locator or {},
                choices={1:dict(text=quote,start=0,end=len(quote))},
                _subject_context=dict(heading=field,cells=list(cells)),
                _field_source=dict(title=source,labels=['样本保存天数','样本销毁期限','审批人','审批时限'],
                                   shapes={'样本保存天数':['天'],'样本销毁期限':['天'],
                                           '审批人':['text'],'审批时限':['工作日']},closed=True,
                                   headers=headers or {}))


def request(field, question=None, *, identity='one'):
    return dict(scope=identity,name=field,question=question or field)


class FieldBindingTests(TestCase):
    def test_bound_under_heading_without_repeating_field(self):
        for value in ('该项留存四十个自然日。','本项保留至次年三月。'):
            item = candidate('one','样本保存天数',value)
            self.assertEqual(field_binding.bind(request('样本保存天数','样本保存多久？'),item,value)['state'],'bound')

    def test_unbound_for_same_subject_and_different_fields(self):
        for field,asked,quote in [('样本销毁期限','样本保存天数','六十天内销毁。'),
                                  ('审批时限','审批人','三个工作日内完成审批。')]:
            item = candidate('one',field,quote)
            self.assertEqual(field_binding.bind(request(asked),item,quote)['state'],'unbound')

    def test_unknown_for_ambiguous_quote_or_uncertain_ownership(self):
        item = candidate('one','审批人','须由协调员复核。')
        for field,item_,quote in [(request('审批人',identity='two'),item,item['excerpt']),
                                  (request('审批人'),dict(item,excerpt=item['excerpt']*2),item['excerpt'])]:
            self.assertEqual(field_binding.bind(field,item_,quote)['state'],'unknown')

    def test_two_requested_fields_remain_independent(self):
        keep = candidate('one','样本保存天数','样本留存四十天。')
        owner = candidate('one','审批人','须由协调员审批。')
        spoil = candidate('one','样本销毁期限','九十天内销毁。')
        question = '示例标本样本保存多久，审批人是谁？'
        result = field_binding.prefer({1:keep,2:owner,3:spoil},question)
        self.assertEqual([s['citation'] for s in field_binding.preferred_spans(result)],[1,2])
        self.assertEqual(field_binding.competing_spans(result),[dict(citation=3,span=1,field='样本销毁期限')])
        self.assertEqual(result[3]['choices'],spoil['choices'])
        partial = field_binding.prefer({1:keep,3:spoil},question)
        self.assertTrue(partial[1]['choices'])
        self.assertFalse(field_binding.assess(partial,[dict(quote=keep['excerpt'],chunk_ids=[keep['chunk_id']])])['mismatch'])

    def test_explicit_absence_is_independent_of_a_present_field(self):
        for missing,known in [('移交渠道','审批人'),('通知渠道','样本保存天数')]:
            target = candidate('one',known,'该项留存五十天。')
            another = candidate('two',missing,'仅经专用记录箱办理。',source='另项纸卡')
            another['_field_source']['labels'] += [missing]
            pool = {1:target,2:another}
            absent = field_binding.prefer(pool,f'示例标本的{missing}是什么？')
            self.assertEqual(field_binding.assess(absent,[])['missing_fields'],[missing])
            partial = field_binding.prefer(pool,f'示例标本的{known}是什么，{missing}是什么？')
            self.assertEqual(field_binding.assess(partial,[])['missing_fields'],[])

    def test_restore_literal_value_instead_of_reference_to_another_document(self):
        reference = candidate('pointer','咨询','橙色套件的配送标准参见《配送说明》。',source='套件咨询')
        amount = candidate('actual','配送标准','橙色套件的配送费用为每箱50元。',source='套件配送')
        applied = field_binding.prefer({1:reference},'橙色套件的配送标准是多少？',
                                       alternatives={1:reference,2:amount})
        self.assertEqual(applied[1]['choices'],reference['choices'])
        self.assertEqual(applied[2]['choices'][1]['text'],amount['excerpt'])
        self.assertEqual(field_binding.preferred_spans(applied),[dict(citation=2,span=1)])

    def test_narrative_sections_are_unknown_but_document_labels_are_recognized(self):
        narrative = '# 业务单\n\n## 用印与交接\n\n由业务处核验材料。核验完毕后交接。\n\n## 附录\n\n本说明仅供使用。'
        labeled = '# 样品卡\n\n## 存档\n\n保存期：八天。\n\n清理期：十天。'
        profiles = [field_binding._catalog(sources.sections('card.md', text.encode())) for text in (narrative,labeled)]
        self.assertEqual(profiles[0]['labels'],[])
        self.assertEqual(profiles[1]['labels'],['保存期','清理期'])
        item = dict(candidate('one','存档','保存期：八天。'),_field_source=profiles[1])
        self.assertEqual(field_binding.proposed_fields({1:item},'保存期是多久？')[0]['name'],'保存期')

    def test_only_conflict_with_another_named_field_vetoes(self):
        right = candidate('one','样本保存天数','留存四十天。')
        wrong = candidate('one','样本销毁期限','九十天内销毁。')
        unknown = candidate('one','办理说明','按原审批要求处理。')
        question = '示例标本样本保存多久？'
        result = field_binding.prefer({1:right,2:wrong,3:unknown},question)
        def assess(items):
            return field_binding.assess(result,[dict(quote=x['excerpt'],chunk_ids=[x['chunk_id']]) for x in items])
        self.assertTrue(assess([wrong])['mismatch'])
        for selected in ([unknown],[wrong,unknown],[right,wrong],[]):
            with self.subTest(selected=selected):
                self.assertFalse(assess(selected)['mismatch'])

    def test_archived_false_refusals_have_no_named_field_conflict(self):
        root = Path(__file__).resolve().parents[2]/'eval/baselines/field-order-diagnosis'
        diagnostic = json.loads((root/'diagnosis.json').read_bytes())
        self.assertEqual({row['id'] for row in diagnostic['cases']},{'S03','F05','V02'})
        for row in diagnostic['cases']:
            for inferred in row['asked_fields']:
                with self.subTest(case=row['id'],heading=inferred['name']):
                    item = candidate('one',inferred['name'],'沿用原有业务规则。')
                    self.assertEqual(field_binding.bind(request(inferred['name']),item,item['excerpt'])['state'],'unknown')

    def test_markdown_row_and_column_header_bind_local_cell(self):
        markdown = '| 审批时限 | 三个工作日 |\n| 审批人 | 专员 |'
        item = candidate('one','资料审批',markdown)
        self.assertEqual(field_binding.identify(item,'三个工作日'),'审批时限')
        self.assertEqual(field_binding.identify(item,'专员'),'审批人')
        sheet = candidate('one','资料审批','A2: 专员\nB2: 三天',locator={'sheet_name':'参数'},
                          cells=[dict(address='A2',text='专员'),dict(address='B2',text='三天')],
                          headers={'参数':{'A':'审批人','B':'审批时限'}})
        self.assertEqual(field_binding.identify(sheet,'专员'),'审批人')
        self.assertEqual(field_binding.identify(sheet,'三天'),'审批时限')

    def test_capture_and_disabled_snapshot(self):
        with patch.dict(os.environ,KB_FIELD_BINDING_ENABLED='false'):
            off = confidence.Settings.from_env()
        with patch.dict(os.environ,KB_FIELD_BINDING_ENABLED='true'):
            on = confidence.Settings.from_env()
        with patch.dict(os.environ):
            os.environ.pop('KB_FIELD_BINDING_ENABLED',None)
            default = confidence.Settings.from_env()
        self.assertTrue(default.field_binding_enabled)
        self.assertEqual(default.rule_version,'confidence-v15-field-binding')
        self.assertEqual(confidence.Settings(**default.checkpoint()),default)
        self.assertFalse(confidence.Settings(**off.checkpoint()).field_binding_enabled)
        self.assertNotIn('field_binding_enabled',off.snapshot())
        self.assertNotIn('field_binding_enabled',off.checkpoint())
        self.assertEqual(on.snapshot()['field_binding_enabled'],True)
        from semantic_cache import namespace
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE knowledge_bases(id,visibility,department);
            CREATE TABLE users(id,username,password_hash,department);
            INSERT INTO knowledge_bases VALUES('kb','public',NULL);
            INSERT INTO users VALUES(1,'member','dummy',NULL);
        """)
        args = (conn,'kb',dict(id=1,token_version=0),'user')
        with patch('semantic_cache.knowledge_revision',return_value='corpus'):
            disabled = namespace(*args,off,'prompt',12,{})
            enabled = namespace(*args,on,'prompt',12,{})
            self.assertNotEqual(disabled,enabled)
            self.assertEqual(namespace(*args,default,'prompt',12,{}),enabled)
            with patch.dict(os.environ,KB_FIELD_BINDING_ENABLED='false'):
                restored = confidence.Settings.from_env()
            self.assertEqual(namespace(*args,restored,'prompt',12,{}),disabled)
        timing = {}
        token = request_timing.current.set(timing)
        try:
            field_binding.prefer({},'')
            field_binding.assess({},[])
        finally:
            request_timing.current.reset(token)
        self.assertGreater(timing['field_binding_ms'],0)


class FieldPriorityTests(IsolatedAsyncioTestCase):
    async def test_empty_selection_retries_once_with_same_full_pool(self):
        import main
        right = candidate('one','样本保存天数','## 样本保存天数\n该项留存四十天。')
        wrong = candidate('one','样本销毁期限','九十天内销毁。')
        question = '示例标本样本保存多久？'
        pool = field_binding.prefer({1:wrong,2:right},question)
        empty = '{"segments":[]}'
        model = AsyncMock(side_effect=[(empty,2),(empty,3)])
        with patch.object(main,'stream_evidence_model',model):
            self.assertEqual((await main.stream_field_priority(question,pool))[:2],(empty,5))
        self.assertEqual(model.await_count,2)
        first,second = [json.loads(call.args[0][1][1]) for call in model.await_args_list]
        self.assertEqual([item['number'] for item in first['evidence']],[2,1])
        self.assertEqual([item['number'] for item in second['evidence']],[1,2])
        self.assertEqual(sorted(first['evidence'],key=lambda item:item['number']),second['evidence'])
        self.assertEqual(model.await_args_list[0].args[1],model.await_args_list[1].args[1])
        self.assertNotIn('field_preferred_spans',second)
        self.assertEqual(first['other_field_spans'],[dict(citation=1,span=1,field='样本销毁期限')])
        self.assertNotIn('other_field_spans',second)
        self.assertEqual(first['direct_field_answer'],dict(segments=[dict(citations=[2],span=1)]))
        self.assertNotIn('direct_field_answer',second)
        named = candidate('one','样本保存天数','示例标本留存四十天。')
        named_pool = field_binding.prefer({1:wrong,2:named},question)
        named_prompt = json.loads(main.answer_prompt(question,named_pool)[1][1])
        self.assertNotIn('direct_field_answer',named_prompt)
        self.assertNotIn('other_field_spans',named_prompt)

        right['_field_source']['shapes']['样本销毁期限'] = ['工作日']
        pool = field_binding.prefer({1:wrong,2:right},question)
        with patch.object(main,'stream_evidence_model',AsyncMock(return_value=(empty,2))) as model:
            await main.stream_field_priority(question,pool)
        self.assertEqual(model.await_count,1)
