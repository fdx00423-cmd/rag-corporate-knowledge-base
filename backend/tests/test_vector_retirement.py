from contextlib import nullcontext
from copy import deepcopy
import importlib.util,io,json,os
from collections import Counter
from pathlib import Path
from unittest.mock import Mock,patch
import unittest
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))

import db,freshness,index_publish,index_runtime,rag,vector_retirement,vector_sync
from vector_test_support import SqlVectorFixture
import vector_health


class MemoryStore:
    def __init__(self,name):
        self.name=name;self.records={};self.fail_delete=False;self.unindexed=set()
    def retirement_targets(self):return {self.name:self}
    def upsert(self,ids,vectors,documents,payloads):
        for identity,vector,text,meta in zip(ids,vectors,documents,payloads,strict=True):
            self.records[identity]=(text,dict(meta),list(vector))
    def get_by_ids(self,ids):
        keys=[identity for identity in ids if identity in self.records]
        return dict(ids=keys,documents=[self.records[i][0] for i in keys],metadatas=[self.records[i][1] for i in keys])
    def get_chunks(self,ids):return {i:self.records[i][:2] for i in ids if i in self.records}
    def list_points(self,document_id=None,kb_id=None):
        return [dict(physical_id=i,excerpt=text,metadata=meta) for i,(text,meta,vector) in self.records.items()
                if (document_id is None or meta['document_id']==document_id) and (kb_id is None or meta['kb_id']==kb_id)]
    def verify_points(self,ids):
        if any(i not in self.records or i in self.unindexed for i in ids):raise ValueError('current_vector_unindexed')
    def refresh_points(self,ids):pass
    def delete_points(self,ids):
        if self.fail_delete:raise OSError('retirement storage unavailable')
        for identity in ids:self.records.pop(identity,None)


class RetirementTests(SqlVectorFixture,unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.store = MemoryStore('qdrant')
        with db.connect() as connection:
            connection.execute("UPDATE documents SET filename='guide.txt',content=?,status='ready',source_indexed=1,index_generation='legacy-gen' WHERE id='doc'",(b'Records are kept for thirty days.',))
            doc=dict(connection.execute("SELECT * FROM documents WHERE id='doc'").fetchone())
            parts=rag.document_parts(doc)
            for identity,locator,text,digest,*_ in parts:
                connection.execute("INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest) VALUES(?,'doc',1,?,?,?)",(identity,locator,text,digest))
                self.store.upsert([identity],[[1.,0.]],[text],[dict(document_id='doc',kb_id='kb',version=1)])
    def integrity(self):
        missing = [dict(physical_id=key) for key in sorted(self.store.unindexed)]
        return dict(ok=not missing, missing=missing, query_errors=[])

    def enqueue(self):
        with db.connect() as connection,freshness.write_transaction(connection):
            task=index_publish.enqueue(connection,kb_id='kb',document_id='doc',purpose='rebuild')
            operation,attempt=index_runtime.claim(connection)
        return task,operation,attempt
    def cycle(self,cleanup=True):
        task,op,attempt=self.enqueue()
        with db.connect() as connection:source=index_publish.load_source(connection,op,attempt)
        receipt=index_publish.prepare_vectors(source,store=self.store,embed_documents=lambda texts:[[1.,0.] for _ in texts])
        with db.connect() as connection,freshness.write_transaction(connection):index_publish.publish(connection,receipt)
        identity=vector_retirement.publication_job_id(op,attempt)
        result=vector_retirement.run_job(identity,self.store.retirement_targets()) if cleanup else None
        return receipt,identity,result
    def test_three_rebuild_generations_do_not_accumulate_on_qdrant(self):
        operations=[]
        for _ in range(3):
            receipt,job,result=self.cycle()
            self.assertTrue(result['ok'])
            operations.append(receipt.source.operation_id)
            self.assertEqual(len(self.store.records),1)
            self.assertTrue(next(iter(self.store.records)).startswith(receipt.source.operation_id+':1:'))
        self.assertEqual(len(set(operations)),3)
    def test_cleanup_failure_keeps_published_pointer_and_retry_retires_it(self):
        receipt,job,_=self.cycle(cleanup=False)
        self.store.fail_delete=True
        result=vector_retirement.run_job(job,self.store.retirement_targets())
        self.assertFalse(result['ok'])
        with db.connect() as connection:
            pointer=connection.execute("SELECT status,index_generation FROM documents WHERE id='doc'").fetchone()
        self.assertEqual(tuple(pointer),('ready',receipt.source.operation_id))
        self.assertEqual(len(self.store.records),2)
        self.assertEqual(len(self.failures()),1)
        self.store.fail_delete=False
        with patch.object(rag,'embeddings',side_effect=AssertionError('cleanup embedded')):
            report=vector_retirement.run_job(job,self.store.retirement_targets())
        self.assertTrue(report['ok'])
        self.assertEqual(len(self.store.records),1)
        self.assertIsNotNone(self.failures()[0]['synced_at'])
    def test_current_generation_must_be_queryable_before_any_old_point_is_deleted(self):
        receipt,job,_=self.cycle(cleanup=False)
        self.store.unindexed.update(i for i in self.store.records if ':' in i)
        before=deepcopy(self.store.records)
        result=vector_retirement.run_job(job,self.store.retirement_targets())
        self.assertFalse(result['ok'])
        self.assertEqual(self.store.records,before)
        self.assertIn('current_vector_unindexed',self.failures()[0]['reason'])
    def test_existing_current_index_can_be_refreshed_once_without_reembedding(self):
        receipt,job,_=self.cycle(cleanup=False)
        self.store.unindexed.update(i for i in self.store.records if ':' in i)
        def refresh(ids):self.store.unindexed.difference_update(ids)
        with patch.object(self.store,'refresh_points',side_effect=refresh) as repair,patch.object(rag,'embeddings',side_effect=AssertionError('re-embedded')):
            result=vector_retirement.run_job(job,self.store.retirement_targets())
        self.assertTrue(result['ok'])
        self.assertEqual(repair.call_count,1)
        self.assertEqual(len(self.store.records),1)

    def test_dry_run_never_repairs_an_unqueryable_current_point(self):
        script=Path(__file__).resolve().parents[2]/'scripts/retire_stale_vectors.py'
        spec=importlib.util.spec_from_file_location('retire_readonly_test',script)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.cycle(cleanup=False)
        self.store.unindexed.update(i for i in self.store.records if ':' in i)
        before=deepcopy(self.store.records)
        with patch.object(module,'qdrant_self_check',return_value=self.integrity()),patch.object(rag,'vector_store',return_value=self.store):
            result=module.execute()
        self.assertFalse(result['ok'])
        self.assertEqual(self.store.records,before)

    def test_sqlite_migration_is_repeatable_and_preserves_existing_failure_rows(self):
        import migrate_vector_retirement
        with db.connect() as connection:
            connection.execute('DROP TABLE vector_retirement_jobs')
            connection.execute("INSERT INTO vector_sync_failures(id,operation,document_id,kb_id,reason) VALUES('old','delete','doc','kb','offline')")
        original=self.failures()
        for _ in range(2):migrate_vector_retirement.migrate(sqlite_path=self.root/'app.sqlite3')
        self.assertEqual(self.failures(),original)
        with db.connect() as connection:vector_retirement.require_schema(connection)
    def test_old_job_replay_uses_live_third_pointer_not_its_original_keep_set(self):
        first,job,_=self.cycle(cleanup=False)
        self.cycle(cleanup=False)
        third,_,_=self.cycle(cleanup=False)
        expected={key:value for key,value in self.store.records.items() if key.startswith(third.source.operation_id+':')}
        result=vector_retirement.run_job(job,self.store.retirement_targets())
        self.assertTrue(result['ok'])
        self.assertEqual(self.store.records,expected)
        self.assertTrue(all(i.startswith(third.source.operation_id+':') for i in self.store.records))
    def test_expired_failed_attempt_has_durable_discard_even_without_later_publication(self):
        task,op,attempt=self.enqueue()
        with db.connect() as connection:source=index_publish.load_source(connection,op,attempt)
        index_publish.prepare_vectors(source,store=self.store,embed_documents=lambda texts:[[1.,0.] for _ in texts])
        with db.connect() as connection,freshness.write_transaction(connection):
            connection.execute('UPDATE document_index_attempts SET lease_until=0 WHERE operation_id=?',(op,))
            with patch.object(rag,'vector_store',return_value=self.store):index_runtime.claim(connection)
        with db.connect() as connection:
            jobs=vector_retirement.pending_jobs(connection)
        self.assertEqual(len(jobs),1)
        self.assertEqual(jobs[0]['kind'],'discard')
        self.assertTrue(vector_retirement.run_job(jobs[0]['id'],self.store.retirement_targets())['ok'])
        self.assertTrue(all(':' not in i for i in self.store.records))
    def test_retry_after_publish_rollback_removes_attempt_one_and_preserves_attempt_two(self):
        task,operation,one=self.enqueue()
        real=index_publish.publish
        def rollback_publish(connection,receipt):
            real(connection,receipt)
            raise RuntimeError('publication rollback fixture')
        embedding=Mock();embedding.embed_documents.side_effect=lambda texts:[[1.,0.] for _ in texts]
        with patch.object(rag,'vector_store',return_value=self.store),patch.object(rag,'embeddings',return_value=embedding),patch.object(index_publish,'publish',side_effect=rollback_publish):
            index_runtime.run_attempt(operation,one)
        self.assertEqual(len(self.store.records),1)  # Original legacy point, not failed attempt.
        self.assertTrue(all(':' not in identity for identity in self.store.records))
        with db.connect() as connection,freshness.write_transaction(connection):op,two=index_runtime.claim(connection)
        self.assertEqual(two,2)
        with patch.object(rag,'vector_store',return_value=self.store),patch.object(rag,'embeddings',return_value=embedding):index_runtime.run_attempt(op,two)
        self.assertEqual(len(self.store.records),1)
        self.assertTrue(next(iter(self.store.records)).startswith(operation+':2:'))
    def test_publication_rollback_also_rolls_back_the_retirement_outbox(self):
        task,op,attempt=self.enqueue()
        with db.connect() as connection:source=index_publish.load_source(connection,op,attempt)
        receipt=index_publish.prepare_vectors(source,store=self.store,embed_documents=lambda texts:[[1.,0.] for _ in texts])
        with self.assertRaises(RuntimeError),db.connect() as connection,freshness.write_transaction(connection):
            index_publish.publish(connection,receipt)
            raise RuntimeError('rollback')
        with db.connect() as connection:self.assertEqual(connection.execute('SELECT count(*) FROM vector_retirement_jobs').fetchone()[0],0)
    def test_dry_run_and_apply_counts_match_and_dry_run_changes_no_points_or_jobs(self):
        from contextlib import nullcontext
        script=Path(__file__).resolve().parents[2]/'scripts/retire_stale_vectors.py'
        spec=importlib.util.spec_from_file_location('retire_script_tests',script)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.cycle(cleanup=False)
        with patch.object(module,'qdrant_self_check',side_effect=self.integrity),patch.object(rag,'vector_store',return_value=self.store):
            before=deepcopy(self.store.records)
            dry=module.execute()
            self.assertTrue(dry['ok'])
            self.assertEqual(self.store.records,before)
            result=module.execute(apply=True)
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['deleted'],{name:side['stale_points'] for name,side in dry['before']['backends'].items()})
    def test_cohort_purity_rejects_legacy_and_wrong_attempt_in_managed_mode(self):
        docs={'doc':dict(status='ready',source_indexed=1,index_generation='current',published_index_attempt_no=2,version=1)}
        points=[dict(document_id='doc',version=1),dict(document_id='doc',version=1,format='v2',operation_id='current',attempt_no=1)]
        result=vector_health.cohort_purity(points,docs,managed_mode=True)
        self.assertFalse(result['ok'])
        self.assertEqual(result['legacy_points'],1)
        self.assertEqual(result['stale_generation_points'],2)
        # Equal point counts and a healthy index must not mask cohort impurity.
        state=vector_health.sql_snapshot()
        report=vector_health.build_report(Counter(doc=2),Counter(doc=2),state,
            purity=dict(ok=False,managed_mode=True,backends={'qdrant':result}))
        self.assertEqual(report['mismatched_documents'],0)
        self.assertEqual(report['pending_sync_failures'],0)
        self.assertFalse(report['migration_metrics']['cohort_purity_ok'])
        with patch.object(vector_health,'check_health',return_value=report),patch('sys.stdout',io.StringIO()):
            self.assertEqual(vector_health.main([]),1)


if __name__=='__main__':unittest.main()
