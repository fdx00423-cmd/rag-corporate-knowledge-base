"""R01–R16: engineering contracts, not an annotated business gold set.

Use real SQL/source/citation/coverage code; only external vector I/O is simulated.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import access
import citations
import confidence
import db
import main
import rag
import sources

try:
    import workflow_evidence
except ModuleNotFoundError:
    workflow_evidence = None


class WorkflowEvidenceTests(unittest.TestCase):
    title = '费用预提与次期冲回'
    question = '《费用预提与次期冲回》的处理流程、核对事项和记录要求是什么？'
    steps = ['## 提报\n业务部门提交合同与交付进度，说明当期费用和结算时间。',
             '## 审批入账\n财务复核归属期间及费用科目，登记预提金额和责任人。',
             '## 冲回复核\n核对实际金额和预提记录，按授权冲回并保留差异说明。']

    def setUp(self):
        self.assertIsNotNone(workflow_evidence, 'R01–R16 require the workflow context implementation')
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(db, 'DATA', Path(directory.name)))
        self.enterContext(patch.dict(os.environ, KB_SQL_BACKEND='sqlite', KB_DEDUP_ENABLED='false',
                                     RAG_MAX_DISTANCE='0.75', KB_WORKFLOW_CONTEXT_ENABLED='true'))
        db.init()
        with db.connect() as c:
            c.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','test','','public')")
        self.rows = {}
        self.doc = self.add_document('doc', self.title, self.steps)
        self.other = self.add_document('other', '采购交接', ['## 受理\n客户提交问题，客服记录处理结果。'])
        self.search = self.enterContext(patch.object(rag, 'search', side_effect=self.search_hits))
        store = Mock()
        store.get_chunks.side_effect = lambda ids: {identity: (self.rows[identity]['excerpt'], None)
                                                   for identity in ids if identity in self.rows}
        self.enterContext(patch.object(rag, 'vector_store', return_value=store))
        self.role = access.Scope('user', '财务部')
        self.initial = [self.hit(x) for x in self.doc]

    def add_document(self, identity, title, steps, department='财务部', filename=None):
        text = '\n\n'.join(['# ' + title, '文档性质：测试用流程资料。', *steps])
        document = dict(id=identity, kb_id='kb', filename=filename or title+'.md', content=text.encode(), version=1)
        parts = rag.document_parts(document)
        with db.connect() as c:
            c.execute('INSERT INTO documents(id,kb_id,filename,content,department,status,source_indexed,index_generation) '
                      "VALUES(?,'kb',?,?,?,'ready',1,'generation-one')",
                      (identity, document['filename'], document['content'], department))
            for chunk_id, locator, excerpt, digest, _ in parts:
                c.execute('INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,?,1,?,?,?)',
                          (chunk_id, identity, locator, excerpt, digest))
                self.rows[chunk_id] = dict(citations.chunk(c, chunk_id))
        return [part[0] for part in parts]

    def hit(self, identity, distance=.18):
        row=self.rows[identity]
        return dict(chunk_id=identity,excerpt=row['excerpt'],distance=distance,
                    metadata=dict(document_id=row['document_id'],kb_id='kb',version=row['version']))

    def search_hits(self, vector, document_ids, **kw):
        if len(document_ids)==1 and document_ids[0]=='doc':
            return [self.hit(x,.22) for x in self.doc]
        return copy.deepcopy(self.initial)

    def retrieve(self, question=None, role=None):
        trace={}
        with db.connect() as c:
            candidates,checks=citations.retrieve(c,'kb',role or self.role,[1.0],trace,12,question or self.question)
        return candidates,checks,trace

    def prepared(self, candidates):
        ranked=confidence.rerank(candidates,self.question,.75)
        return main.prepare_generation_evidence(confidence.select_evidence(ranked),self.question)

    def assess(self, selected, question=None, use=None):
        question=question or self.question
        payload={'segments':[]}
        for number,item in selected.items():
            if use is None or item['chunk_id'] in use:
                choice=next((span for span,choice in item['choices'].items()
                             if not sources.heading_only(choice['text'])),None)
                if choice is not None:payload['segments'].append(dict(citations=[number],span=choice))
        with db.connect() as c:
            content,saved,status,checks,reports=citations.validate(c,'kb',self.role,json.dumps(payload),selected)
        result=confidence.assess(question,question,False,selected,[r for r in reports if r['valid']],status,confidence.Settings())
        return result,saved,checks

    def test_R01_three_verified_stages_cover_three_slots(self):
        pool,_,_=self.retrieve();selected=self.prepared(pool)
        result,saved,checks=self.assess(selected)
        self.assertEqual(result['signals']['coverage']['requested_slots'],3)
        self.assertEqual(result['signals']['coverage']['covered_slots'],3)
        self.assertNotEqual(result['level'],'low')
        self.assertTrue(saved);self.assertTrue(all(reason is None for _,_,reason in checks))
        self.assertIn('section_bound_body',result['signals']['coverage']['subquestion_checks'][0]['match_basis'])
        incomplete,_,_=self.assess(selected,use=set(self.doc[2:-1]))
        self.assertFalse(incomplete['signals']['coverage']['subquestion_checks'][0]['covered'])

    def test_R02_missing_indexed_section_is_rescued_without_reindex(self):
        self.initial=[self.hit(x) for x in self.doc[:-1]]
        pool,_,trace=self.retrieve()
        self.assertIn(self.doc[-1],{x['chunk_id'] for x in pool.values()})
        self.assertEqual([x['chunk_id'] for x in trace['recalled']],[x['chunk_id'] for x in self.initial])
        self.assertTrue(trace['workflow_context']['recalled'])
        self.assertEqual(trace['recall_limit'],12)
        self.assertFalse(trace['workflow_context']['index_changed'])

    def test_R03_explicit_named_document_does_not_select_other_manual(self):
        self.initial=[self.hit(x) for x in self.doc+self.other]
        selected=self.prepared(self.retrieve()[0])
        self.assertTrue(selected)
        self.assertEqual({x['document_id'] for x in selected.values()},{'doc'})

    def test_R04_titles_do_not_consume_body_slots(self):
        pool=self.retrieve()[0];selected=self.prepared(pool)
        self.assertEqual({x['chunk_id'] for x in selected.values()},set(self.doc[2:]))
        self.assertEqual(len(selected),3)

    def test_R05_scope_check_is_not_reported_as_SQL_denial(self):
        pool=self.retrieve()[0];result,_,_=self.assess(self.prepared(pool))
        self.assertTrue(all(x['scope_match'] for x in result['signals']['coverage']['subquestion_checks']))
        self.assertNotIn('scope_mismatch',result['reason_codes'])

    def test_R06_archive_cannot_be_inferred_from_title_or_records(self):
        question=f'请说明《{self.title}》中的具体办理步骤、复核要求与归档要求。'
        pool=self.retrieve(question)[0];selected=self.prepared(pool)
        for item in selected.values():
            if '保留' in item['excerpt']:item['choices']={}
        selected={k:v for k,v in selected.items() if v['choices']}
        result,_,_=self.assess(selected,question)
        self.assertEqual(result['level'],'low')
        archive=result['signals']['coverage']['subquestion_checks'][-1]
        self.assertFalse(archive['covered'])

    def test_R07_missing_review_stays_a_gap(self):
        identity=self.add_document('short','IT 服务台支持指南',['VPN申请：员工提交工单，填写设备与用途。'],department=None)
        self.initial=[self.hit(x) for x in identity]
        question='《IT 服务台支持指南》的处理流程、核对事项和记录要求是什么？'
        pool=self.retrieve(question)[0]
        selected=main.prepare_generation_evidence(confidence.select_evidence(confidence.rerank(pool,question,.75)),question)
        result,_,_=self.assess(selected,question)
        self.assertEqual(result['level'],'low')
        self.assertFalse(result['signals']['coverage']['subquestion_checks'][1]['covered'])

    def test_R08_operational_records_are_not_automatically_archives(self):
        for quote in ['复验通过后更新工单及对应运行手册。','通过客户回执或复核记录确认操作结果。',
                      '更新座位图及资产归属，遗留事项记录责任人。']:
            with self.subTest(quote=quote):
                self.assertFalse(workflow_evidence.supports_facet('archive',quote))

    def test_R09_markdown_and_plain_titles_never_count_as_bodies(self):
        for text in ['# '+self.title,self.title,self.title+'（演示资料）']:
            with self.subTest(text=text):
                self.assertFalse(workflow_evidence.is_body(text,self.title))

    def test_R10_department_boundary_precedes_context_expansion(self):
        _,_,trace=self.retrieve(role=access.Scope('user','研发部'))
        self.assertNotIn('doc',trace['scope'])
        self.assertFalse(any(call.args[1]==['doc'] for call in self.search.call_args_list[1:]))

    def test_R11_stale_versions_are_never_context_candidates(self):
        with db.connect() as c:c.execute("UPDATE documents SET version=2 WHERE id='doc'")
        pool,_,_=self.retrieve()
        self.assertFalse(any(x['document_id']=='doc' for x in pool.values()))

    def test_R12_source_excerpt_locator_and_dependency_remain_original(self):
        for item in self.retrieve()[0].values():
            if item['document_id']=='doc':
                row=self.rows[item['chunk_id']]
                self.assertEqual(item['excerpt'],row['excerpt'])
                self.assertEqual(item['locator'],json.loads(row['locator']))
                self.assertIn('_dependency_snapshot',item)
        selected=self.prepared(self.retrieve()[0]);number=next(iter(selected))
        with db.connect() as c:
            _,saved,_,checks,_=citations.validate(c,'kb',self.role,
                json.dumps({'segments':[{'citations':[number],'text':'标题已授权，所有档案保存100年。'}]}),selected)
        self.assertFalse(saved)
        self.assertTrue(any(reason for _,_,reason in checks))

    def test_R13_original_scope_and_confidence_gates_still_apply(self):
        self.assertEqual((confidence.Settings().high,confidence.Settings().medium),(80,60))
        selected=self.prepared(self.retrieve()[0])
        result,_,_=self.assess(selected,use=set())
        self.assertEqual(result['level'],'low')
        self.assertIn('missing_evidence',result['reason_codes'])
        self.assertFalse(confidence.scope_matches('生产环境如何办理？','测试环境提交申请。'))

    def test_R14_archive_statement_is_limited_to_its_source_section(self):
        pool=self.retrieve()[0];selected=self.prepared(pool)
        result,saved,_=self.assess(selected)
        for cite in saved:
            with db.connect() as c:
                row=citations.chunk(c,cite['chunk_id'])
                original=sources.source_context(row['filename'],c.execute('SELECT content FROM documents WHERE id=?',(row['document_id'],)).fetchone()[0],cite['locator'],cite['excerpt'])
            self.assertEqual(original['match'],cite['excerpt'])
        self.assertEqual(result['signals']['coverage']['covered_slots'],3)

    def test_R15_unscoped_and_ambiguous_questions_use_legacy_selection(self):
        for question in ['如何办理报销？','《甲》和《乙》的流程是什么？','《费用预提与次期冲回》怎么处理？']:
            self.assertIsNone(workflow_evidence.parse_request(question))
        plain={1:dict(chunk_id='x',document_id='d',excerpt='备份保留30天。',rerank=80,retrieval=80)}
        self.assertEqual(confidence.select_evidence(plain)[1]['chunk_id'],'x')
        # A legacy single-facet named question is not an internal workflow slot.
        quote='费用预提与次期冲回的办理步骤是提交申请并等待审批。'
        item=dict(excerpt=quote,retrieval=90)
        self.assertEqual(confidence.coverage_match(f'《{self.title}》的办理步骤是什么？',
            dict(quote=quote),item,1),'quote_terms')
        with patch.dict(os.environ,KB_WORKFLOW_CONTEXT_ENABLED='false'):
            self.assertIsNone(workflow_evidence.parse_request(self.question))
            _,_,trace=self.retrieve()
            self.assertNotIn('workflow_context',trace)

    def test_R16_frozen_demo_questions_and_index_splitting_are_unchanged(self):
        dataset=Path(__file__).resolve().parents[2]/'eval/eval_cases.json'
        original=dataset.read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(),'03d26c3285935909690beb759e616a42ec085432681ea925db5842761718323e')
        for case in json.loads(original)['cases']:
            self.assertIsNone(workflow_evidence.parse_request(case['question']))
        self.assertEqual(len(rag.document_parts(dict(id='doc',version=1,filename=self.title+'.md',
            content=('\n\n'.join(['# '+self.title,'文档性质：测试用流程资料。',*self.steps])).encode()))),len(self.doc))


if __name__=='__main__':unittest.main()
