import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import access
import citations
import confidence
import db
import retrieval_dedup
import semantic_cache
import sources


class RetrievalDedupTests(unittest.TestCase):
    def candidate(self, chunk, doc='a', version=1, text='有效发票须使用公司抬头。', distance=.2, **extra):
        return dict(chunk_id=chunk,document_id=doc,version=version,excerpt=text,distance=distance,
                    filename='票据.txt',locator={'start':0,'end':len(text)},**extra)

    def test_default_off_and_invalid_value(self):
        with patch.dict(os.environ):
            os.environ.pop('KB_DEDUP_ENABLED',None)
            self.assertFalse(retrieval_dedup.enabled())
            for value in ['TRUE','1','false','0']:
                os.environ['KB_DEDUP_ENABLED']=value
                self.assertEqual(retrieval_dedup.enabled(),value.lower() in ('true','1'))
            os.environ['KB_DEDUP_ENABLED']='maybe'
            with self.assertRaisesRegex(ValueError,'KB_DEDUP_ENABLED'):retrieval_dedup.enabled()

    def test_best_candidate_keeps_original_locator_and_dependency(self):
        first=self.candidate('first',distance=.3)
        best=self.candidate('best',distance=.1)
        best['locator']={'paragraph_no':7,'start':20,'end':35}
        best['_dependency_snapshot']=object()
        result=retrieval_dedup.fold({1:first,2:best},{'a':('kb',1,'generation',2)})
        self.assertEqual(list(result),[2])
        self.assertIs(result[2],best)

    def test_equal_distance_keeps_recall_order(self):
        a,b=self.candidate('z'),self.candidate('a')
        self.assertEqual(retrieval_dedup.fold({1:a,2:b},{'a':('kb',1,None,None)}),{1:a})

    def test_exact_identifier_uses_existing_rerank_priority(self):
        a=self.candidate('a',distance=.4)
        b=self.candidate('b',distance=.75,retrieval_kind='exact_identifier')
        self.assertEqual(retrieval_dedup.fold({1:a,2:b},{'a':('kb',1,None,None)}),{2:b})

    def test_no_cross_document_version_or_text_normalization(self):
        items={1:self.candidate('a'),2:self.candidate('b',doc='b'),
               3:self.candidate('v2',version=2),4:self.candidate('space',text='有效发票须使用公司抬头。 ')}
        self.assertEqual(retrieval_dedup.fold(items,{'a':('kb',1,'g',1),'b':('kb',1,'g',1)}),items)

    def test_missing_cohort_never_guessed(self):
        items={1:self.candidate('a'),2:self.candidate('b')}
        self.assertEqual(retrieval_dedup.fold(items,{}),items)

    def test_trace_records_alias_without_rewriting_recall(self):
        a,b=self.candidate('a'),self.candidate('b',distance=.1)
        trace={'recalled':[{'chunk_id':'a','recall_rank':1},{'chunk_id':'b','recall_rank':2}]}
        retrieval_dedup.fold({1:a,2:b},{'a':('kb',1,'g',1)},trace)
        self.assertEqual(trace['dedup']['folded'],1)
        self.assertEqual(trace['recalled'][0],dict(chunk_id='a',recall_rank=1,folded_into='b'))

    def test_real_retrieval_sql_scope_before_folding_and_locator_roundtrip(self):
        with TemporaryDirectory() as directory, patch.object(db,'DATA',Path(directory)):
            db.init()
            text='有效发票须使用公司抬头。'
            content=(text+'\n\n'+text).encode()
            with db.connect() as c:
                c.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','test','','public')")
                for doc,department in [('a',None),('b','财务部')]:
                    c.execute("INSERT INTO documents(id,kb_id,filename,content,status,source_indexed,department) VALUES(?,'kb','票据.txt',?,'ready',1,?)",(doc,content,department))
                    for n,section in enumerate(sources.sections('票据.txt',content),1):
                        locator=sources.chunk_location(section,0,len(section.text))
                        c.execute('INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,?,1,?,?,?)',(doc+str(n),doc,json.dumps(locator),section.text,sources.digest(section.text)))
                hits=[dict(chunk_id=doc+str(n),distance=.3 if n==1 else .1,excerpt=text,metadata=dict(document_id=doc,kb_id='kb',version=1)) for doc in ('a','b') for n in (1,2)]
                scopes=[]
                def search(vector,docs,**kwargs):
                    scopes.append((docs,[r.document_id for r in kwargs['references']]))
                    return hits # hostile vector result includes a forbidden doc
                with patch.object(citations.rag,'search',side_effect=search):
                    with patch.dict(os.environ,KB_DEDUP_ENABLED='false'):
                        off,off_checks=citations.retrieve(c,'kb',access.Scope('user','研发部'),[1.],query='发票')
                    trace={}
                    with patch.dict(os.environ,KB_DEDUP_ENABLED='true'):
                        on,on_checks=citations.retrieve(c,'kb',access.Scope('user','研发部'),[1.],trace=trace,query='发票')
                self.assertEqual(len(off),2)
                self.assertEqual(len(on),1)
                self.assertEqual(off_checks,on_checks)
                self.assertTrue(all(set(doc_ids)=={'a'} and set(refs)=={'a'} for doc_ids,refs in scopes))
                winner=next(iter(on.values()))
                self.assertEqual(winner['chunk_id'],'a2')
                self.assertEqual(winner['locator']['paragraph_no'],2)
                self.assertEqual(winner['excerpt'],text)
                raw=json.dumps({'segments':[{'citations':[next(iter(on))],'span':1}]})
                deps,complete=citations.generated_dependencies(raw,on)
                self.assertTrue(complete)
                self.assertEqual([x.chunk_id for x in deps],['a2'])
                self.assertEqual(c.execute('SELECT count(*) FROM document_chunks').fetchone()[0],4)

    def test_cache_switch_preserves_off_namespace_and_isolates_on(self):
        with TemporaryDirectory() as directory, patch.object(db,'DATA',Path(directory)):
            db.init()
            with db.connect() as c:
                c.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'user','test','user')")
                c.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','test','','public')")
                args=(c,'kb',dict(id=1,token_version=0),'user',confidence.Settings(),'unchanged',12,{'configured':'1'})
                with patch.dict(os.environ):
                    os.environ.pop('KB_DEDUP_ENABLED',None)
                    default=semantic_cache.namespace(*args)
                    os.environ['KB_DEDUP_ENABLED']='false'
                    off=semantic_cache.namespace(*args)
                    os.environ['KB_DEDUP_ENABLED']='true'
                    on=semantic_cache.namespace(*args)
                    os.environ['KB_DEDUP_ENABLED']='false'
                    back=semantic_cache.namespace(*args)
                self.assertEqual(default,off)
                self.assertEqual(off,back)
                self.assertNotEqual(off,on)

    def test_semantic_rerank_cache_switch_isolates_on_and_preserves_default(self):
        with TemporaryDirectory() as directory, patch.object(db,'DATA',Path(directory)):
            db.init()
            with db.connect() as c:
                c.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'user','test','user')")
                c.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES('kb','test','','public')")
                args=(c,'kb',dict(id=1,token_version=0),'user',confidence.Settings(),'unchanged',12,{'configured':'1'})
                with patch.dict(os.environ):
                    os.environ.pop('KB_SEMANTIC_RERANK_ENABLED', None)
                    default=semantic_cache.namespace(*args)
                    os.environ['KB_SEMANTIC_RERANK_ENABLED']='false'
                    off=semantic_cache.namespace(*args)
                    os.environ['KB_SEMANTIC_RERANK_ENABLED']='true'
                    on=semantic_cache.namespace(*args)
                    os.environ['KB_SEMANTIC_RERANK_ENABLED']='false'
                    back=semantic_cache.namespace(*args)
                self.assertEqual(default, off)
                self.assertEqual(off, back)
                self.assertNotEqual(off, on)


if __name__=='__main__':unittest.main()
