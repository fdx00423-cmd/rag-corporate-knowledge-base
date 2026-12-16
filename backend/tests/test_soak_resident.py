from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx
from vector_test_support import SqlVectorFixture

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
import soak_driver as driver
import vector_health as health
import vector_soak as soak
import vector_soak_review as review


class FreshnessTests(unittest.TestCase):
    def test_invalidated_epoch_cannot_be_reviewed_as_successful(self):
        with TemporaryDirectory() as temporary:
            directory=Path(temporary)
            (directory/'INVALIDATED.json').write_text('{}',encoding='utf8')
            with self.assertRaisesRegex(ValueError,'epoch_invalidated'):
                review.review(directory)

    def test_worker_lock_rejects_duplicate_and_releases_after_exit(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'worker.lock'
            with soak.single_instance(path):
                with self.assertRaises(OSError):
                    with soak.single_instance(path):
                        self.fail('duplicate worker entered')
            with soak.single_instance(path):
                pass
    def test_recent_success_is_green_but_old_missing_or_future_samples_are_red(self):
        with TemporaryDirectory() as temporary:
            directory=Path(temporary)
            now=datetime.now(timezone.utc).replace(microsecond=0)
            self.assertFalse(health.sampling_freshness(directory,now=now)['ok'])
            for age,ok in [(0,True),(180,True),(181,False),(-1,False)]:
                with self.subTest(age=age):
                    sample=dict(captured_at=health.utc_text(now-timedelta(seconds=age)))
                    (directory/'samples.jsonl').write_text(json.dumps(sample)+'\n',encoding='utf8')
                    self.assertEqual(health.sampling_freshness(directory,now=now)['ok'],ok)

    def test_stale_samples_make_patrol_exit_nonzero_even_when_vectors_are_healthy(self):
        with TemporaryDirectory() as temporary, patch.object(health,'check_health',return_value={'ok':True}), patch('sys.stdout',io.StringIO()) as output:
            self.assertEqual(health.main(['--soak-directory',temporary]),1)
            self.assertFalse(json.loads(output.getvalue())['sampling_freshness']['ok'])

    def test_malformed_active_pointer_is_red_instead_of_crashing(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary)
            active=root/'deploy/vector-soak/active.json'
            active.parent.mkdir(parents=True)
            active.write_text('{',encoding='utf8')
            with patch.object(health,'ROOT',root):
                self.assertFalse(health.sampling_freshness()['ok'])


class DriverTests(unittest.TestCase):
    def test_stream_runs_in_a_new_conversation_each_time_and_preserves_citation_status(self):
        calls=[]
        def transport(request):
            calls.append(request.url.path)
            if request.url.path=='/api/conversations':
                return httpx.Response(201,json={'id':str(len(calls))})
            return httpx.Response(200,text='event: done\ndata: '+json.dumps(dict(id=2,content='answer',citation_status='verified',citations=[]))+'\n\n')
        with httpx.Client(base_url='http://127.0.0.1',transport=httpx.MockTransport(transport)) as client, patch.object(driver,'headers',return_value={}):
            results=[driver.ask(client,{'kb_id':'kb'},{'id':'F01','question':'question'}) for _ in range(2)]
        self.assertNotEqual(results[0]['conversation_id'],results[1]['conversation_id'])
        self.assertEqual(results[0]['citation_status'],'verified')
        self.assertEqual(len(calls),4)

    def test_stream_error_is_not_an_http_200_success(self):
        def transport(request):
            return httpx.Response(201,json={'id':'room'}) if request.url.path=='/api/conversations' else httpx.Response(200,text='event: error\ndata: {"message":"failed"}\n\n')
        with httpx.Client(base_url='http://127.0.0.1',transport=httpx.MockTransport(transport)) as client, patch.object(driver,'headers',return_value={}):
            with self.assertRaisesRegex(RuntimeError,'qa_stream_error'):
                driver.ask(client,{'kb_id':'kb'},{'id':'F01','question':'question'})

    def test_failed_call_is_durable_and_remains_red_after_success_and_report_reload(self):
        with TemporaryDirectory() as temporary:
            directory=Path(temporary)
            config={'base_url':'http://127.0.0.1'}
            question={'id':'F01','question':'question'}
            with patch.object(driver,'ask',side_effect=RuntimeError('failed')):
                failed=driver.call(directory,config,'qa',question)
            self.assertFalse(failed['success'])
            self.assertGreaterEqual(failed['elapsed_seconds'],0)
            with patch.object(driver,'ask',return_value={'citation_status':'verified'}):
                driver.call(directory,config,'qa',question)
            report=driver.driver_report(directory)
            self.assertEqual(report['calls'],2)
            self.assertEqual(report['failure_rate'],.5)
            self.assertFalse(report['ok'])

    def test_write_completion_receipt_carries_identity_and_counts(self):
        with TemporaryDirectory() as temporary, patch.object(driver,'rebuild',return_value=dict(
            document_id='doc',kb_id='kb',operation_id='generation',sql_chunks=5,qdrant_points=5,pending_sync_failures=0)):
            directory=Path(temporary)
            row=driver.call(directory,{'base_url':'http://127.0.0.1'},'rebuild',slot=1)
            receipt=json.loads((directory/'activity.jsonl').read_text(encoding='utf8'))
            self.assertEqual(receipt['operation_id'],'generation')
            self.assertEqual(receipt['event_id'],row['event_id'])
            self.assertEqual(receipt['write_slot'],1)

    def test_two_hour_write_slot_is_not_skipped_for_questions(self):
        with TemporaryDirectory() as temporary:
            directory=Path(temporary)
            soak.write_json(directory/'start.json',dict(started_at=health.utc_text(datetime.now(timezone.utc)-timedelta(hours=2,seconds=1))))
            with patch.object(driver,'preflight',return_value=[{'id':'F01','question':'question'}]), patch.object(driver,'call') as call, patch.object(driver.time,'sleep',side_effect=StopIteration):
                with self.assertRaises(StopIteration):
                    driver.run(directory,{})
            self.assertEqual(call.call_args.args[2],'rebuild')
            self.assertEqual(call.call_args.kwargs['slot'],1)

    def test_local_operator_secret_cannot_be_sent_to_external_url(self):
        with self.assertRaisesRegex(ValueError,'loopback'):
            driver.preflight({'base_url':'https://example.com'})


class ResidentTests(SqlVectorFixture,unittest.TestCase):
    def test_resident_restart_continues_sequence_and_preserves_prior_error(self):
        directory=self.root/'soak'
        directory.mkdir()
        logfile=directory/'backend.log'
        logfile.write_bytes(b'')
        now=driver.now()
        vector=dict(ok=True,checked_at=now,mismatched_documents=0,mismatches=[],failure_ids=[])
        baseline=dict(started_at=now,earliest_review_at=now,server={'pid':1,'started':'same'},rss_bytes=100,
            qdrant_connections={'established_total':0},vector_health=vector,container='test',log_path=str(logfile),log_offset=0)
        soak.write_json(directory/'start.json',baseline)
        driver.append(directory/'samples.jsonl',dict(captured_at=now,rss_bytes=100,qdrant_connections={'established_total':0},violations=[],samples=1))
        driver.append(directory/'observation-errors.jsonl',{'error':'old error'})
        state=dict(pending_sync_failures=0,failure_ids=[],failure_ids_since_window=[],index_errors={'index_vector_missing':0,'index_vector_mismatch':0})
        with patch.object(soak.service,'process_info',return_value=dict(started='same',rss_bytes=100)), patch.object(soak,'connections',return_value={'established_total':0}), patch.object(health,'sql_snapshot',return_value=state), patch.object(soak,'health_probe',return_value=dict(ok=True,report=vector)), patch.object(soak,'workload',return_value=dict(real_qa=0,successful_writes=0)), patch.object(soak.time,'sleep',side_effect=StopIteration), patch('sys.stdout',io.StringIO()):
            with self.assertRaises(StopIteration):
                soak.watch(directory,resident=True)
        latest=json.loads((directory/'latest.json').read_text(encoding='utf8'))
        self.assertEqual(latest['samples'],2)
        self.assertEqual(latest['status'],'failed')
        self.assertIn('historical_observation_error',latest['violations'])


if __name__=='__main__':
    unittest.main()
