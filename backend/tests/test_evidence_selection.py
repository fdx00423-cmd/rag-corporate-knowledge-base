import json
import unittest

import main
import sources
import question_memory
import test_citations as fixture_module


class PromptEvidenceTests(unittest.TestCase):
    def test_no_previous_questions_or_heading_options_in_generation(self):
        choices={1:{"text":"## 发票要求","start":0,"end":7},
                 2:{"text":"发票抬头以财务系统为准。","start":8,"end":21}}
        candidates={1:{"filename":"发票.md","choices":choices},
                    2:{"filename":"旧话题.md","choices":{1:choices[1]}}}
        prompt=main.answer_prompt("发票要求是什么？",candidates,["PRIVATE_PREVIOUS_QUESTION"])
        body=json.loads(prompt[1][1])
        self.assertNotIn("previous_questions",body)
        self.assertNotIn("PRIVATE_PREVIOUS_QUESTION",str(prompt))
        self.assertEqual(len(body['evidence']),1)
        self.assertEqual([x['span'] for x in body['evidence'][0]['spans']],[2])
        self.assertEqual(body['question'],"发票要求是什么？")
        self.assertEqual(set(candidates[1]['choices']),{1,2})

    def test_heading_detection_does_not_drop_body_or_cell_values(self):
        self.assertTrue(sources.heading_only('## 材料\n### 提交'))
        self.assertFalse(sources.heading_only('## 材料\n提交定稿合同。'))
        self.assertFalse(sources.heading_only('A1: 2小时'))

    def test_atomic_options_retain_verified_whole_paragraph(self):
        item={'filename':'规范.md','excerpt':'## 规范\n提交申请。保存凭证。',
              'choices':{1:{'text':'## 规范'},2:{'text':'提交申请。'},3:{'text':'保存凭证。'},
                         4:{'text':'## 规范\n提交申请。保存凭证。'}}}
        body=json.loads(main.answer_prompt('如何提交？',{1:item})[1][1])
        self.assertEqual([x['span'] for x in body['evidence'][0]['spans']],[2,3,4])
        self.assertEqual(body['evidence'][0]['spans'][-1]['text'], item['excerpt'])
        self.assertEqual(list(item['choices']), [1,2,3,4])

    def test_current_request_retains_referent_without_old_topic_requests(self):
        for current,query,expected in [
            ('另外报销发票有哪些要求？','出差申请需要经过哪些审批？\n另外报销发票有哪些要求？','报销发票有哪些要求？'),
            ('那住宿呢？','报销标准是多少\n那住宿呢？','住宿的报销标准是多少'),
            ('那其他城市呢？','一线城市的住宿标准是多少？\n那其他城市呢？','其他城市的住宿标准是多少？'),
            ('那要多久前提交？','出差怎么申请\n那要多久前提交？','出差申请要多久前提交？')]:
            self.assertEqual(question_memory.current_request(current,query,True),expected)

    def test_followup_focused_evidence_excludes_navigation_and_unrelated_fees(self):
        items={1:{'filename':'票据.md','choices':{1:{'text':'发票须真实有效。'}}},
               2:{'filename':'交通.md','choices':{1:{'text':'多人乘车不得重复报销。'}}},
               3:{'filename':'票据.md','choices':{1:{'text':'差旅住宿标准见《住宿标准》。'}}}}
        chosen=main.generation_evidence(items,'报销发票有哪些要求？')
        self.assertEqual(list(chosen),[1])
        self.assertEqual(list(main.generation_evidence(items,'报销如何办理，发票有哪些要求？')),[1,2])

    def test_schema_couples_evidence_number_and_allowed_spans(self):
        items={1:{'choices':{2:{},4:{}}},3:{'choices':{2:{}}}}
        fmt=main.evidence_response_format(items)
        branches=fmt['json_schema']['schema']['properties']['segments']['items']['anyOf']
        self.assertEqual(branches[0]['properties']['citations']['items']['enum'],[1])
        self.assertEqual(branches[0]['properties']['span']['enum'],[2,4])
        self.assertEqual(branches[1]['properties']['citations']['items']['enum'],[3])

    def test_material_declarations_survive_next_to_submission_deadline(self):
        for label in ('用印材料：', '用印材料:', '用印材料为 ', '用印材料是 ', '用印材料包括 ', '用印资料包含 ', '用印须附 '):
            with self.subTest(label=label):
                body = label + '定稿合同与用印申请单。'
                deadline = '用印申请须提前 3 个工作日提交。'
                items = {1: dict(filename='synthetic-seal.md', excerpt=body, choices={1: dict(text=body)}),
                         2: dict(filename='synthetic-seal.md', excerpt=deadline, choices={1: dict(text=deadline)})}
                before = json.dumps(items, ensure_ascii=False)
                self.assertFalse(sources.heading_only(body))
                self.assertFalse(sources.reference_only(body))
                selected = main.prepare_generation_evidence(items, '用印需要哪些材料？')
                self.assertIn(1, selected)
                prompt = json.loads(main.answer_prompt('用印需要哪些材料？', selected)[1][1])
                self.assertTrue(any(part['text'] == body for item in prompt['evidence'] for part in item['spans']))
                self.assertEqual(json.dumps(items, ensure_ascii=False), before)

    def test_material_body_and_excerpt_keep_heading_and_navigation_guards(self):
        body = '用印材料：定稿合同与用印申请单。'
        excerpt = '## 用印材料\n' + body
        items = {1: dict(filename='synthetic-seal.md', excerpt=excerpt, choices={
                    1: dict(text='## 用印材料'), 2: dict(text=body), 3: dict(text=excerpt)}),
                 2: dict(filename='synthetic-seal.md', choices={1: dict(text='## 材料导航')}),
                 3: dict(filename='synthetic-seal.md', choices={1: dict(text='用印材料参见《用印指引》。')}),
                 4: dict(filename='synthetic-seal.md', excerpt='用印申请须提前 3 个工作日提交。',
                         choices={1: dict(text='用印申请须提前 3 个工作日提交。')})}
        chosen = main.prepare_generation_evidence(items, '用印需要哪些材料？')
        self.assertEqual(list(chosen[1]['choices']), [2, 3])
        self.assertEqual([choice['text'] for choice in chosen[1]['choices'].values()], [body, excerpt])
        self.assertNotIn(2, chosen)
        self.assertNotIn(3, chosen)

    def test_narrow_application_fields_use_topic_section_not_incidental_mention(self):
        def item(name,text):return dict(filename=name,excerpt=text,choices={1:dict(text=text.splitlines()[-1])})
        candidates={1:item('出差申请与差旅标准.md','## 出差前申请\n写明目的和预算。'),
                    2:item('费用报销与票据要求.md','## 提交材料\n报销附批准的出差申请和发票。'),
                    3:item('出差申请与差旅标准.md','## 变更与协作\n更新原申请。')}
        self.assertEqual(list(main.prepare_generation_evidence(candidates,'出差申请需要填写哪些信息？')),[1])
        vpn={1:item('远程办公与VPN申请说明.md','## VPN申请\n填写工号和所需系统。'),
             2:item('访客申请.md','## 访客信息\n填写访客信息。')}
        self.assertEqual(list(main.prepare_generation_evidence(vpn,'首次申请VPN需要填写哪些信息？')),[1])
        seal={1:item('合同用印申请与材料准备.md','## 申请前准备\n提交定稿和申请。'),
              2:item('合同用印申请与材料准备.md','## 变更处理\n发现文本错误后停止寄送。'),
              3:item('合同用印申请与材料准备.md','## 用印与交接\n登记份数与交接人。')}
        self.assertEqual(list(main.prepare_generation_evidence(seal,'合同用印前要准备哪些材料？')),[1])

    def test_explicit_fields_and_review_focus_do_not_expand_to_other_steps(self):
        item=dict(filename='出差申请.md',excerpt='## 出差申请\n写明目的。批准预算后预订。',choices={
            2:dict(text='写明目的。'),3:dict(text='批准预算后预订。')})
        self.assertEqual(list(main.prepare_generation_evidence({1:item},'出差申请填写哪些信息？')[1]['choices']),[2])
        review=dict(filename='代码评审.md',excerpt='## 提交评审\n运行检查。重点核对权限。',choices={
            2:dict(text='运行检查。'),3:dict(text='重点核对权限。')})
        self.assertEqual(list(main.prepare_generation_evidence({1:review},'代码评审重点检查什么？')[1]['choices']),[3])
        mixed={1:dict(filename='出差.md',choices={1:dict(text='负责人批准预算后才能预订。')}),
               2:dict(filename='报销.md',choices={1:dict(text='报销应附有效发票。')})}
        self.assertEqual(list(main.prepare_generation_evidence(mixed,'出差如何申请，报销材料要哪些？')),[1,2])
        expense={1:dict(filename='费用报销与票据要求.md',excerpt='## 提交时间和材料\n报销应附发票与支付凭证。',
                        choices={1:dict(text='报销应附发票与支付凭证。')}),
                 2:dict(filename='公务用车与市内交通报销.md',excerpt='## 费用提交\n按公共报销流程提交并写明成本。',
                        choices={1:dict(text='按公共报销流程提交并写明成本。')})}
        self.assertEqual(list(main.prepare_generation_evidence(expense,'报销材料要哪些',True)),[1])


class HeadingValidationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture_module.CitationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_procedure_condition_survives_selection_and_source_verification(self):
        lead = '员工向服务台提交设备申请。'
        approval = '直属主管确认需求后才能发放。'
        body = lead + approval
        raw = ('## 设备领用\n' + body + '遗失设备另行登记。').encode()
        candidate = self.fixture.add_document('设备.md', raw)
        prepared = main.prepare_generation_evidence({1: candidate}, '如何领用设备？')
        choices = prepared[1]['choices']
        span = next(n for n, c in choices.items() if c['text'] == lead)
        with main.db.connect() as connection:
            content, refs, status, _, _ = main.citations.validate(
                connection, 'kb', 'user', json.dumps({'segments': [{'citations': [1], 'span': span}]}), prepared)
        self.assertEqual(status, 'verified')
        self.assertEqual(content, body + ' [1]')
        self.assertEqual(sources.source_context('设备.md', raw, refs[0]['locator'], body)['match'], body)
        self.assertIn(lead, [c['text'] for c in candidate['choices'].values()])

    def test_timing_exception_stays_with_its_schedule(self):
        lead = '每周二安排发货；'
        tail = '遇发货日调整，仓储组会发出通知。'
        for continuation, question, grouped in [
            (tail, '什么时候发货？', True),
            (tail, '发货负责人是谁？', False),
            ('遇付款日调整，财务组会发出通知。', '什么时候发货？', False),
            ('\n' + tail, '什么时候发货？', False),
        ]:
            with self.subTest(continuation=continuation, question=question):
                excerpt = '## 安排\n' + lead + continuation + '其他事项另行通知。'
                choices = sources.quote_choices(excerpt, {'cells': []})
                item = {'excerpt': excerpt, 'choices': choices}
                span = next(n for n, choice in choices.items() if choice['text'] == lead)
                pairs = sources.procedure_context(item, question)
                self.assertEqual(span in pairs, grouped)
                if grouped:
                    self.assertEqual(choices[pairs[span]]['text'], tail)

    def test_procedure_context_requires_same_request_and_eligible_choices(self):
        head = '员工提交设备申请。'
        def fixture(tail):
            excerpt = '## 设备\n' + head + tail
            return {'excerpt': excerpt, 'choices': sources.quote_choices(excerpt, {'cells': []})}

        question = '设备如何申请？'
        other = fixture('直属主管审核请假申请后才通知人事。')
        self.assertEqual(sources.procedure_context(other, question), {})
        item = fixture('直属主管同意后由仓库发放。')
        keys = sources.procedure_context(item, question)
        first, second = next(iter(keys.items()))
        item['_subject_bindings'] = {first: [{'slot': 0, 'state': 'bound'}],
                                     second: [{'slot': 0, 'state': 'unbound'}]}
        self.assertEqual(sources.procedure_context(item, question), {})
        item['_procedure_context'] = keys
        restricted = {**item, 'choices': {first: item['choices'][first]}}
        segment = sources.parse_answer(json.dumps({'segments': [{'citations': [1], 'span': first}]})).segments[0]
        self.assertEqual(sources.selected_choice(restricted, segment, {(1, first)})['text'], head)
        self.assertEqual(sources.selected_choice(item, segment, {(1, first), (1, second)})['text'], head)

    def test_guessed_heading_span_is_rejected_but_body_survives(self):
        candidate=self.fixture.add_document('title.md','## 标准\n备份保留 30 天。'.encode())
        with main.db.connect() as c:
            content,refs,state,checks,reports=main.citations.validate(c,'kb','user',json.dumps({
                'segments':[{'citations':[1],'span':1},{'citations':[1],'span':2}]}),{1:candidate})
        self.assertEqual(state,'verified')
        self.assertNotIn('## 标准',content)
        self.assertIn('备份保留 30 天',content)
        self.assertEqual(checks[0][2],'heading_only')
        self.assertEqual(len(refs),1)

    def test_material_declaration_reaches_prompt_and_source_verified_citation(self):
        body = '用印材料：定稿合同与用印申请单。'
        raw = ('## 用印材料\n' + body + '\n用印材料参见《用印指引》。').encode()
        candidate = self.fixture.add_document('synthetic-seal.md', raw)
        selected = main.prepare_generation_evidence({1: candidate}, '用印需要哪些材料？')
        prompt = json.loads(main.answer_prompt('用印需要哪些材料？', selected)[1][1])
        spans = prompt['evidence'][0]['spans']
        self.assertEqual([item['text'] for item in spans], [body, raw.decode()])
        span = spans[0]['span']
        with main.db.connect() as connection:
            content, refs, state, _, _ = main.citations.validate(connection, 'kb', 'user',
                json.dumps({'segments': [{'citations': [1], 'span': span}]}), selected)
        self.assertEqual(state, 'verified')
        self.assertEqual(content, body + ' [1]')
        self.assertEqual(len(refs), 1)
        self.assertEqual(sources.source_context('synthetic-seal.md', raw, refs[0]['locator'], body)['match'], body)
        with main.db.connect() as connection:
            content, refs, state, _, _ = main.citations.validate(connection, 'kb', 'user',
                json.dumps({'segments': [{'citations': [1], 'span': spans[1]['span']}]}), selected)
        self.assertEqual(state, 'verified')
        self.assertEqual(refs[0]['excerpt'], raw.decode())
        self.assertEqual(sources.source_context('synthetic-seal.md', raw, refs[0]['locator'], raw.decode())['match'], raw.decode())
