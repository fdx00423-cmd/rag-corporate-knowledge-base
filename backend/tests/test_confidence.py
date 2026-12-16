import os
import unittest
from unittest.mock import patch

import confidence


class ConfidenceTests(unittest.TestCase):
    question = "备份保留多少天？"
    quote = "备份保留 30 天。"

    def test_evidence_budget_scales_with_requested_slots_and_caps(self):
        for count, expected in ((1, 8), (2, 8), (3, 10), (4, 12), (8, 12)):
            with self.subTest(count=count), patch.object(confidence, 'requested_slots', return_value=['slot'] * count):
                self.assertEqual(confidence.evidence_budget('question'), expected)
        question = '备份保留多久；VPN如何申请；报销要哪些材料？'
        self.assertEqual(confidence.evidence_budget(question), 10)
        self.assertEqual(confidence.evidence_budget(question, base=4, cap=5), 5)

    def test_compound_budget_selects_extra_passages_without_changing_default(self):
        items = {i: dict(chunk_id=str(i), document_id=str(i // 3), rerank=80, retrieval=80)
                 for i in range(12)}
        with patch('workflow_evidence.select', return_value=None):
            self.assertEqual(len(confidence.select_evidence(items)), 8)
            self.assertEqual(len(confidence.select_evidence(items, confidence.evidence_budget(
                '备份保留多久；VPN如何申请；报销要哪些材料？'))), 10)

    def candidate(self, distance, excerpt=None, chunk_id="c", document_id="d"):
        text = excerpt or self.quote
        return {
            "distance": distance, "excerpt": text, "filename": "备份保留.md",
            "chunk_id": chunk_id, "document_id": document_id,
            "choices": {1: {"text": text}},
        }

    def run_score(self, distance, question=None, settings=None, quote=None, extras=()):
        question = question or self.question
        settings = settings or confidence.Settings()
        quote = quote or self.quote
        inputs = [self.candidate(distance, quote), *extras]
        ranked = confidence.rerank(dict(enumerate(inputs, 1)), question, 0.75)
        report = [{"quote": quote, "chunk_ids": ["c"], "valid": True}]
        return confidence.assess(question, question, False, ranked, report, "verified", settings)

    def test_high_medium_and_low(self):
        high = self.run_score(0.12)
        medium = self.run_score(0.63)
        low = self.run_score(0.12, question="那这个呢？")
        self.assertEqual([item["level"] for item in (high, medium, low)], ["high", "medium", "low"])
        self.assertEqual(high["signals"]["coverage"]["valid"], 1)
        self.assertIn("ambiguous_query", low["reason_codes"])
        self.assertLess(low["score"], 60)

    def test_threshold_edges_and_config(self):
        settings = confidence.Settings(high=80, medium=60)
        self.assertEqual(
            [confidence.level_for(score, settings) for score in (59.99, 60, 79.99, 80)],
            ["low", "medium", "medium", "high"],
        )
        with patch.dict(os.environ, {"RAG_CONFIDENCE_HIGH": "95", "RAG_CONFIDENCE_MEDIUM": "85",
                                     "RAG_LOW_CONFIDENCE_ACTION": "clarify", "RAG_CONFIDENCE_ENABLED": "true"}):
            custom = confidence.Settings.from_env()
        self.assertEqual(self.run_score(0.63, settings=custom)["level"], "low")
        with self.assertRaises(ValueError):
            confidence.Settings(high=60, medium=60)
        with self.assertRaises(ValueError):
            confidence.Settings(strategy="invent")

    def test_relative_submission_time_is_valid_without_invented_number(self):
        question='那要多久前提交？'
        query='出差怎么申请\n'+question
        quote='员工应在订票前提交出差申请。'
        ranked=confidence.rerank({1:self.candidate(.2,quote)},query,.75)
        report=[dict(quote=quote,chunk_ids=['c'],valid=True)]
        result=confidence.assess(question,query,True,ranked,report,'verified',confidence.Settings())
        self.assertNotEqual(result['level'],'low')
        self.assertNotIn('missing_answer_detail',result['reason_codes'])
        self.assertEqual(result['signals']['coverage']['valid'],1)

    def test_heading_anchored_semantic_body_covers_multi_question(self):
        question='远程办公如何安排；如何申请VPN？'
        a='远程办公前与负责人确认工作任务和沟通安排。'
        b='首次远程访问通过IT服务台提交工单，填写工号和所需系统。'
        inputs={1:self.candidate(.1,'## 远程办公\n'+a),
                2:self.candidate(.12,'## VPN申请\n'+b,'vpn','vpn-doc')}
        ranked=confidence.rerank(inputs,question,.75)
        reports=[dict(quote=a,chunk_ids=['c'],valid=True),dict(quote=b,chunk_ids=['vpn'],valid=True)]
        result=confidence.assess(question,question,False,ranked,reports,'verified',confidence.Settings())
        self.assertNotEqual(result['level'],'low')
        self.assertEqual(result['signals']['coverage']['valid'],2)
        self.assertIn('source_heading',result['signals']['coverage']['subquestion_checks'][1]['match_basis'])

    def test_heading_without_process_evidence_does_not_satisfy_request(self):
        quote='这里仅记录历史日志。'
        candidate=self.candidate(.1,'## VPN申请\n'+quote)
        ranked=confidence.rerank({1:candidate},'如何申请VPN？',.75)
        result=confidence.assess('如何申请VPN？','如何申请VPN？',False,ranked,
            [dict(quote=quote,chunk_ids=['c'],valid=True)],'verified',confidence.Settings())
        self.assertEqual(result['level'],'low')

    def test_explicit_wrong_numeric_claim_is_rejected(self):
        result=self.run_score(.1,question='备份保留45天吗？',quote='备份保留30天。')
        self.assertEqual(result['level'],'low')
        self.assertIn('conflicting_evidence',result['reason_codes'])

    def test_numeric_lower_bound_is_not_mistaken_for_exact_value(self):
        result=self.run_score(.1,question='备份至少保留30天吗？',quote='备份保留45天。')
        self.assertNotIn('conflicting_evidence',result['reason_codes'])

    def test_incomplete_question_does_not_count_duplicate_refs(self):
        question = "备份保留多少天；数据加密如何申请？"
        ranked = confidence.rerank({1: self.candidate(0.05)}, question, 0.75)
        repeated = [{"quote": self.quote, "chunk_ids": ["c", "c"], "valid": True}]
        result = confidence.assess(question, question, False, ranked, repeated, "verified", confidence.Settings())
        self.assertEqual(result["level"], "low")
        coverage = result["signals"]["coverage"]
        self.assertEqual((coverage["valid"], coverage["expected"]), (1, 2))

    def test_partial_answer_names_only_the_unanswered_part(self):
        question = "出差前如何申请，回来报销要准备哪些材料？"
        quote = "报销材料：在内部费用系统上传发票、支付凭证和已审批的差旅申请。"
        ranked = confidence.rerank({1:self.candidate(.1,quote)},question,.75)
        assessed = confidence.assess(question,question,False,ranked,[dict(quote=quote,chunk_ids=["c"],valid=True)],
                                     "verified",confidence.Settings())
        text = confidence.explain_partial_answer(quote+" [1]",assessed)
        self.assertEqual(text,quote+" [1]\n\n以下部分缺少可核验的依据：出差前如何申请。")

    def test_coordinated_fields_report_only_missing_evidence(self):
        question = "样例42A交接单的归档编号和保管期限分别是什么？"
        number = "样例42A交接单的归档编号为DEMO-42。"
        result = self.run_score(.05, question=question, quote=number)
        self.assertEqual(result["signals"]["coverage"]["covered_slots"], 1)
        self.assertEqual(confidence.explain_partial_answer(number, result),
                         number + "\n\n以下部分缺少可核验的依据：保管期限。")
        full = number + "保管期限为30天。"
        result = self.run_score(.05, question=question, quote=full)
        self.assertEqual(result["signals"]["coverage"]["covered_slots"], 2)
        self.assertEqual(confidence.explain_partial_answer(full, result), full)
        similar = question.replace("保管期限", "归档期限")
        result = self.run_score(.05, question=similar, quote=number)
        self.assertIn("缺少可核验的依据：归档期限", confidence.explain_partial_answer(number, result))

    def test_coordinated_fields_keep_compound_subject_and_other_questions(self):
        question = "采购和销售部门的负责人、归档编号与保管期限分别是什么？应如何报备？"
        self.assertEqual(confidence.requested_slots(question),
                         ["负责人", "归档编号", "保管期限", "应如何报备"])
        single = "采购和销售部门的归档编号是什么？"
        self.assertEqual(confidence.requested_slots(single), [single])
        self.assertEqual(confidence.requested_slots("生产环境的备份期限和审计期限分别是多久？"),
                         ["生产环境 备份期限多久", "生产环境 审计期限多久"])

    def test_normalized_duplicate_topics_preserve_first_order(self):
        question = "VPN 怎么开通？ｖｐｎ怎么开通?；VPN怎么开通！"
        self.assertEqual(confidence.question_topics(question), ["VPN 怎么开通"])
        self.assertEqual(confidence.requested_slots(question), ["VPN 怎么开通"])
        self.assertEqual(confidence.unique_questions(["住宿标准是多少", "交通标准是多少", "住宿标准是多少？"]),
                         ["住宿标准是多少", "交通标准是多少"])

    def test_duplicate_questions_and_segments_have_one_coverage_denominator(self):
        question = "备份保留多少天；备份保留多少天？"
        ranked = confidence.rerank({1: self.candidate(0.05)}, question, 0.75)
        repeated = [{"quote": self.quote, "chunk_ids": ["c"], "valid": True}] * 2
        result = confidence.assess(question, question, False, ranked, repeated, "verified", confidence.Settings())
        self.assertEqual(result["signals"]["coverage"]["expected"], 1)
        self.assertEqual(result["signals"]["coverage"]["valid"], 1)
        self.assertNotIn("incomplete_coverage", result["reason_codes"])

    def test_inherited_coverage_counts_only_current_requests(self):
        question = "还有报销材料要哪些"
        query = "出差申请流程\n" + question
        quote = "报销材料应提供发票、行程凭证和支付凭证。"
        candidate = {**self.candidate(0.05, quote), "filename": "费用报销材料.md"}
        ranked = confidence.rerank({1: candidate}, query, 0.75)
        report = [{"quote": quote, "chunk_ids": ["c"], "valid": True}]
        result = confidence.assess(question, query, True, ranked, report, "verified", confidence.Settings())
        self.assertEqual(result["signals"]["coverage"]["subquestions"], [question])
        self.assertEqual(result["signals"]["coverage"]["expected"], 1)
        self.assertNotIn("incomplete_coverage", result["reason_codes"])

    def test_inherited_explicit_unanswered_new_question_still_blocks(self):
        question = "报销材料要哪些；股票期权怎么申请？"
        query = "出差申请流程\n" + question
        quote = "报销材料应提供发票、行程凭证和支付凭证。"
        ranked = confidence.rerank({1: self.candidate(0.05, quote)}, query, 0.75)
        report = [{"quote": quote, "chunk_ids": ["c"], "valid": True}]
        result = confidence.assess(question, query, True, ranked, report, "verified", confidence.Settings())
        self.assertEqual(result["signals"]["coverage"]["expected"], 2)
        self.assertEqual(result["signals"]["coverage"]["covered_slots"], 1)
        self.assertIn("incomplete_coverage", result["reason_codes"])
        self.assertEqual(result["level"], "low")

    def test_clarification_retains_prior_quantity_requirement(self):
        query = "备份保留多久？\n补充条件：生产环境"
        quote = "生产环境应遵循备份保留规则。"
        ranked = confidence.rerank({1: self.candidate(0.05, quote)}, query, 0.75)
        report = [{"quote": quote, "chunk_ids": ["c"], "valid": True}]
        result = confidence.assess("生产环境", query, True, ranked, report, "verified", confidence.Settings())
        self.assertEqual(result["signals"]["coverage"]["subquestions"], ["生产环境 备份保留多久？"])
        self.assertIn("missing_answer_detail", result["reason_codes"])

    def test_short_topic_and_explicit_addition_inherit_context(self):
        prior = [{"content": "出差怎么申请"}]
        query, inherited = confidence.resolve_query("那要多久前提交", prior)
        self.assertTrue(inherited)
        self.assertIn("出差怎么申请", query)
        query, inherited = confidence.resolve_query("那应在什么时候提交？", prior)
        self.assertTrue(inherited)
        self.assertIn("出差怎么申请", query)
        query, inherited = confidence.resolve_query("还有报销材料要哪些", prior)
        self.assertTrue(inherited)
        self.assertEqual(confidence.coverage_questions("还有报销材料要哪些", query, inherited), ["还有报销材料要哪些"])
        self.assertEqual(confidence.resolve_query("股票期权怎么申请", prior), ("股票期权怎么申请", False))

    def test_scope_mismatch_and_conflicting_sources(self):
        scoped = self.run_score(0.06, question="生产环境的备份保留多少天？")
        self.assertIn("scope_mismatch", scoped["reason_codes"])
        other = self.candidate(0.07, "备份保留 45 天。", "other", "second")
        conflict = self.run_score(0.06, extras=[other])
        self.assertEqual(conflict["level"], "low")
        self.assertIn("conflicting_evidence", conflict["reason_codes"])

    def test_verbatim_but_no_requested_quantity(self):
        result = self.run_score(0.06, quote="备份保留规则。")
        self.assertIn("missing_answer_detail", result["reason_codes"])
        self.assertEqual(result["level"], "low")

    def test_chinese_workdays_match_arabic_workdays(self):
        question = "出差申请须在出发前几个工作日提交？"
        quote = "出差申请应在出发前三个工作日提交。"
        result = self.run_score(0.1, question=question, quote=quote)
        self.assertNotIn("scope_mismatch", result["gates"])
        self.assertNotEqual(result["level"], "low")
        self.assertEqual(confidence.measures(quote), confidence.measures(quote.replace("三", "3")))
        self.assertEqual(confidence.measures("三十六小时；两点五小时"), {(36, "小时"), (2.5, "小时")})


    def test_clarification_adds_condition_to_prior_question(self):
        previous = [{"content": "备份保留多少天？", "needs_clarification": True}]
        query, inherited = confidence.resolve_query("生产环境", previous)
        self.assertTrue(inherited)
        self.assertIn("备份保留多少天", query)
        self.assertIn("生产环境", query)
        self.assertEqual(confidence.resolve_query("VPN怎么开通？", previous), ("VPN怎么开通？", False))

    def test_natural_onboarding_question_keeps_verified_steps(self):
        texts = [
            "办公设备在入职当天到行政前台领取，领取时出示员工编号。",
            "新员工应在入职后的第 3 个工作日结束前完成信息安全培训。",
            "新员工需要开通业务系统权限时，由直属主管提交权限申请。",
        ]
        for question in ("第一次入职该做什么", "我刚入职，需要办理哪些事情", "新员工入职流程有哪些"):
            with self.subTest(question=question):
                inputs = {i: {**self.candidate(0.54, text, str(i)),
                              "filename": "新员工入职与办公指南.docx"}
                          for i, text in enumerate(texts, 1)}
                ranked = confidence.rerank(inputs, question, 0.75)
                reports = [{"quote": text, "chunk_ids": [str(i)], "valid": True}
                           for i, text in enumerate(texts, 1)]
                result = confidence.assess(question, question, False, ranked, reports,
                                           "verified", confidence.Settings())
                self.assertNotEqual(result["level"], "low")
                self.assertEqual(result["signals"]["coverage"]["covered_slots"], 1)

    def test_shared_first_time_word_is_not_topic_evidence(self):
        result = self.run_score(0.12, question="第一次入职该做什么",
                                quote="第一次付款应核对供应商银行账户。")
        self.assertEqual(result["level"], "low")
        self.assertIn("incomplete_coverage", result["reason_codes"])

    def test_natural_question_still_requires_unanswered_second_topic(self):
        result = self.run_score(
            0.12, question="第一次入职该做什么；股票期权如何申请？",
            quote="办公设备在入职当天到行政前台领取。",
        )
        self.assertEqual(result["level"], "low")
        self.assertIn("incomplete_coverage", result["reason_codes"])

    def test_colloquial_guest_reception_keeps_visitor_evidence_above_room_logistics(self):
        texts = [
            ("room", "员工在办公系统预订会议室。", 0.454),
            ("signin", "主持人在会议开始后 10 分钟内签到。", 0.455),
            ("video", "视频会议前提前检查设备，故障联系 IT。", 0.499),
            ("guest", "访客到达后在前台登记并领取访客证，接待人到前台接领访客。", 0.401),
        ]
        inputs = {i: {**self.candidate(distance, text, key),
                      "filename": "会议室与访客接待手册.txt"}
                  for i, (key, text, distance) in enumerate(texts, 1)}
        for question in ("会议室接客", "会议室接待客户", "会议室接待客人"):
            with self.subTest(question=question):
                ranked = confidence.rerank(inputs, question, 0.75)
                order = [item["chunk_id"] for item in ranked.values()]
                self.assertLess(order.index("guest"), order.index("video"))
                self.assertLess(order.index("guest"), order.index("signin"))

    def test_focused_topic_excludes_zero_match_evidence_from_other_manuals(self):
        inputs = {
            1: {**self.candidate(0.50, "新员工需要开通业务权限时，由主管提交申请。", "onboarding", "onboarding-doc"),
                "filename": "新员工入职指南.docx"},
            2: {**self.candidate(0.48, "VPN 首次开通需要申请远程访问工单。", "vpn", "it-doc"),
                "filename": "IT 服务台支持指南.txt"},
        }
        ranked = confidence.rerank(inputs, "第一次入职该做什么", 0.75)
        self.assertEqual([item["chunk_id"] for item in ranked.values()], ["onboarding"])
        # A question explicitly asking for VPN still keeps that evidence.
        ranked = confidence.rerank(inputs, "入职后 VPN 怎么开通", 0.75)
        self.assertIn("vpn", [item["chunk_id"] for item in ranked.values()])

    def test_compound_short_topic_requires_room_and_visitor_evidence(self):
        question = "会议室接客"
        inputs = {
            1: {**self.candidate(0.45, "员工在办公系统预订会议室。", "room"),
                "filename": "会议室与访客接待手册.txt"},
            2: {**self.candidate(0.40, "访客预约由接待人提前登记，访客到达后在前台领证。", "guest"),
                "filename": "会议室与访客接待手册.txt"},
        }
        ranked = confidence.rerank(inputs, question, 0.75)
        guest = {"quote": inputs[2]["excerpt"], "chunk_ids": ["guest"], "valid": True}
        room = {"quote": inputs[1]["excerpt"], "chunk_ids": ["room"], "valid": True}
        partial = confidence.assess(question, question, False, ranked, [guest], "verified", confidence.Settings())
        self.assertEqual(partial["level"], "low")
        self.assertIn("incomplete_coverage", partial["reason_codes"])
        complete = confidence.assess(question, question, False, ranked, [room, guest], "verified", confidence.Settings())
        self.assertNotEqual(complete["level"], "low")
        self.assertEqual(complete["signals"]["coverage"]["covered_slots"], 2)


class ConfidenceV2Tests(unittest.TestCase):
    def setUp(self):
        self.settings = confidence.Settings(v2_enabled=True)
        self.quote = '备份保留 30 天。'

    def candidate(self, identity='c', retrieval=100, rerank=100, excerpt=None, document='doc'):
        text = excerpt or self.quote
        return dict(chunk_id=identity, document_id=document, excerpt=text, filename='备份保留.md',
                    distance=.1, retrieval=retrieval, rerank=rerank, choices={1: dict(text=text)})

    def assess(self, question='备份保留多久？', candidates=None, reports=None, status='verified', settings=None):
        candidates = {1: self.candidate()} if candidates is None else candidates
        reports = [dict(valid=True, quote=self.quote, chunk_ids=['c'])] if reports is None else reports
        return confidence.assess(question, question, False, candidates, reports, status, settings or self.settings)

    def test_one_uncovered_slot_keeps_raw_score_and_caps_high_at_medium(self):
        result = self.assess('备份保留多久；VPN如何申请？')
        self.assertEqual(result['signals']['coverage']['covered_slots'], 1)
        self.assertEqual(result['signals']['coverage']['uncovered_slots'], 1)
        self.assertEqual(result['raw_score'], 87.5)
        self.assertEqual(result['score'], 87.5)
        self.assertEqual(result['level'], 'medium')
        self.assertEqual(result['signals']['gate_policy']['escalated'], [])
        self.assertEqual(result['signals']['gate_policy']['additional_penalty'], 0)
        self.assertEqual(confidence.action_for(result, self.settings), 'answer')

    def test_medium_soft_result_stays_medium_without_double_penalty(self):
        result = self.assess('备份保留多久；VPN如何申请？', {1: self.candidate(retrieval=60, rerank=50)})
        self.assertEqual(result['raw_score'], 67.5)
        self.assertEqual(result['score'], 67.5)
        self.assertEqual(result['level'], 'medium')

    def test_soft_gates_do_not_promote_a_below_threshold_score(self):
        result = self.assess('备份保留多久；VPN如何申请？', {1: self.candidate(retrieval=0, rerank=0)})
        self.assertEqual(result['score'], result['raw_score'])
        self.assertLess(result['score'], 60)
        self.assertEqual(result['level'], 'low')

    def test_scope_and_conflict_are_soft_with_one_covered_slot(self):
        scoped = self.assess('生产环境的备份保留多久？')
        self.assertEqual(scoped['signals']['coverage']['covered_slots'], 1)
        self.assertEqual(scoped['signals']['gate_policy']['soft'], ['scope_mismatch'])
        self.assertEqual((scoped['score'], scoped['level']), (90, 'medium'))
        candidates = {1: self.candidate(), 2: self.candidate('other', excerpt='备份保留 45 天。', document='other')}
        conflict = self.assess(candidates=candidates)
        self.assertIn('conflicting_evidence', conflict['signals']['gate_policy']['soft'])
        self.assertEqual(conflict['score'], conflict['raw_score'])
        self.assertEqual(conflict['level'], 'medium')

    def test_zero_coverage_escalates_and_refuses_even_with_handoff_strategy(self):
        result = self.assess('VPN如何申请？')
        self.assertEqual(result['signals']['coverage']['covered_slots'], 0)
        self.assertEqual(result['signals']['gate_policy']['escalated'], ['zero_coverage'])
        self.assertEqual(result['score'], min(result['raw_score'], 59))
        self.assertEqual(result['level'], 'low')
        self.assertEqual(confidence.action_for(result, confidence.Settings(v2_enabled=True, strategy='handoff')), 'refuse')

    def test_two_uncovered_subquestions_escalate_without_loosening_exception(self):
        result = self.assess('备份保留多久；VPN如何申请；报销需要哪些材料？')
        self.assertEqual(result['signals']['coverage']['covered_slots'], 1)
        self.assertEqual(result['signals']['coverage']['uncovered_slots'], 2)
        self.assertEqual(result['signals']['gate_policy']['escalated'], ['multiple_uncovered_slots'])
        self.assertEqual((result['score'], result['level']), (59, 'low'))

    def test_missing_and_invalid_citations_remain_hard(self):
        for candidates, reports, status, gate in [({}, [], 'no_evidence', 'missing_evidence'),
                                                ({1: self.candidate()}, None, 'unverified', 'invalid_citation')]:
            with self.subTest(gate=gate):
                result = self.assess(candidates=candidates, reports=reports, status=status)
                self.assertIn(gate, result['signals']['gate_policy']['hard'])
                self.assertEqual(result['score'], min(result['raw_score'], 59))
                self.assertEqual(result['level'], 'low')
                self.assertEqual(confidence.action_for(result, self.settings), 'refuse')

    def test_ambiguity_is_independent_clarification_not_soft_coverage(self):
        result = self.assess('那这个呢？')
        self.assertEqual(result['level'], 'low')
        self.assertEqual(result['signals']['gate_policy']['escalated'], [])
        self.assertTrue(result['signals']['gate_policy']['ambiguous_query'])
        self.assertEqual(confidence.action_for(result, self.settings), 'clarify')
        self.assertEqual(result['score'], result['raw_score'])

    def test_hard_citation_veto_takes_precedence_when_query_is_also_ambiguous(self):
        result = self.assess('那这个呢？', status='unverified')
        self.assertIn('ambiguous_query', result['reason_codes'])
        self.assertIn('invalid_citation', result['signals']['gate_policy']['hard'])
        self.assertEqual(confidence.action_for(result, self.settings), 'refuse')

    def test_evidence_count_mean_uses_all_distinct_cited_chunks_and_warns_on_weakest(self):
        candidates = {1: self.candidate('a', 90, 80), 2: self.candidate('b', 90, 80),
                      3: self.candidate('c', 20, 10, document='other')}
        reports = [dict(valid=True, quote=self.quote, chunk_ids=['a', 'b', 'c'])]
        result = self.assess(candidates=candidates, reports=reports)
        self.assertEqual(result['signals']['retrieval']['score'], 66.67)
        self.assertEqual(result['signals']['rerank']['score'], 56.67)
        self.assertEqual(result['signals']['retrieval']['weakest_score'], 20)
        self.assertEqual(result['signals']['rerank']['weakest_score'], 10)
        self.assertTrue(result['signals']['retrieval']['weakest_warning'])
        self.assertEqual(result['signals']['retrieval']['weakest_chunk_ids'], ['c'])
        self.assertEqual(result['signals']['retrieval']['evidence_count'], 3)
        self.assertEqual(result['score'], 83.0)
        self.assertEqual(result['level'], 'high')
        duplicate = self.assess(candidates=candidates, reports=[
            dict(valid=True, quote=self.quote, chunk_ids=['a', 'b', 'c', 'a', 'a'])])
        self.assertEqual(duplicate, result)
        legacy = self.assess(candidates=candidates, reports=reports, settings=confidence.Settings())
        self.assertEqual(legacy['signals']['retrieval']['score'], 20)
        self.assertEqual(legacy['signals']['rerank']['score'], 10)
        self.assertEqual(legacy['score'], 62)

    def test_explicit_legacy_version_and_thresholds_are_frozen_per_turn(self):
        with patch.dict(os.environ):
            os.environ['KB_FIELD_BINDING_ENABLED'] = 'false'
            os.environ['KB_SUBJECT_BINDING_ENABLED'] = 'false'
            os.environ['KB_CONFIDENCE_V2_ENABLED'] = 'false'
            os.environ['KB_TEMPORAL_PUBLICATION_GUARD_ENABLED'] = 'false'
            os.environ['KB_TEMPORAL_APPLICABILITY_ENABLED'] = 'false'
            old = confidence.Settings.from_env()
            os.environ['KB_CONFIDENCE_V2_ENABLED'] = 'true'
            new = confidence.Settings.from_env()
            os.environ['KB_CONFIDENCE_V2_ENABLED'] = 'false'
        self.assertFalse(old.v2_enabled)
        self.assertTrue(new.v2_enabled)
        self.assertEqual(old.rule_version, 'confidence-v10-contextual-coverage')
        self.assertEqual(new.rule_version, 'confidence-v11-tiered-evidence-mean')
        self.assertEqual((new.high, new.medium), (80, 60))
        self.assertEqual(old.snapshot(), dict(high=80, medium=60, strategy='refuse'))
