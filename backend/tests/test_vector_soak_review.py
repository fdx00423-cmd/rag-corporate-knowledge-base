from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from vector_test_support import SqlVectorFixture
import db

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import vector_soak as soak
import vector_soak_review as review


class FinalReviewTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 11, 26, tzinfo=timezone.utc)
        self.now = self.start + timedelta(hours=24)
        text = review.health.utc_text
        self.baseline = dict(started_at=text(self.start), rss_bytes=1000,
            server=dict(pid=123, started='original-process'),
            qdrant_connections=dict(established_total=0), vector_health=dict(failure_ids=[]))
        self.samples = [dict(started_at=text(self.start), captured_at=text(self.start + timedelta(minutes=i)),
            rss_bytes=1000, qdrant_connections=dict(established_total=0), pending_sync_failures=0,
            new_failure_records=0, mismatched_documents=0, qdrant_health_unavailable=0,
            index_errors=dict(index_vector_missing=0, index_vector_mismatch=0),
            vector_health_checked_at=text(self.start + timedelta(minutes=i)), samples=i, violations=[])
            for i in range(1, 1441)]
        self.latest = dict(status='awaiting_final_review')
        self.evidence = dict(source_binding=dict(ok=True),
            sql=dict(pending_sync_failures=0, pending_retirements=0, failure_ids=[], failure_ids_since_window=[],
                     index_errors=dict(index_vector_missing=0, index_vector_mismatch=0)),
            health=dict(mismatched_documents=0, mismatches=[], invalid_chroma_points=[], invalid_qdrant_points=[],
                        pending_sync_failures=0, pending_retirements=0, failure_ids=[]),
            workload=dict(real_qa=50, successful_writes=10, receipt_errors=[], partial_receipt_tail=False),
            process=dict(started='original-process', rss_bytes=1000), connections=dict(established_total=0),
            log=dict(ok=True, occurrences=0))

    def result(self):
        return review.evaluate(self.baseline, self.samples, self.latest, self.evidence, self.now)

    def test_all_eight_pass_at_exact_24_hours_with_complete_evidence(self):
        result = self.result()
        self.assertTrue(result['passed'])
        self.assertEqual(len(result['conditions']), 8)
        self.assertFalse(result['manual_endpoint_review_required'])

    def test_elapsed_time_and_workload_have_independent_verdicts(self):
        self.now -= timedelta(seconds=1)
        self.evidence['workload'].update(real_qa=49, successful_writes=9)
        result = self.result()
        self.assertFalse(result['conditions']['1']['passed'])
        self.assertFalse(result['conditions']['2']['passed'])

    def test_reconciled_failure_cannot_erase_historical_pending(self):
        self.samples[100]['pending_sync_failures'] = 1
        self.evidence['sql']['failure_ids'] = ['already-reconciled']
        self.assertFalse(self.result()['conditions']['3']['passed'])

    def test_failure_appearing_between_sql_and_vector_probes_cannot_pass(self):
        self.evidence['health']['pending_sync_failures'] = 1
        self.evidence['health']['failure_ids'] = ['new-during-review']
        self.assertFalse(self.result()['conditions']['3']['passed'])

    def test_historical_count_drift_and_index_error_cannot_be_healed_by_endpoint(self):
        self.samples[10]['mismatched_documents'] = 1
        self.samples[20]['index_errors']['index_vector_mismatch'] = 1
        result = self.result()
        self.assertFalse(result['conditions']['4']['passed'])
        self.assertFalse(result['conditions']['5']['passed'])

    def test_exact_ten_percent_rss_growth_fails(self):
        self.samples[1]['rss_bytes'] = 1200  # not monotonically increasing
        self.evidence['process']['rss_bytes'] = 1100
        self.assertFalse(self.result()['conditions']['6']['passed'])
        self.evidence['process']['rss_bytes'] = 1099
        self.assertTrue(self.result()['conditions']['6']['passed'])

    def test_pid_reuse_or_restart_does_not_pass_using_a_smaller_rss(self):
        self.evidence['process'] = dict(started='replacement-process', rss_bytes=500)
        self.assertFalse(self.result()['conditions']['6']['passed'])

    def test_plateau_with_connection_growth_fails_but_constant_connections_pass(self):
        for i, row in enumerate(self.samples):
            row['qdrant_connections']['established_total'] = i // 500
        self.evidence['connections']['established_total'] = 2
        self.assertFalse(self.result()['conditions']['7']['passed'])

    def test_unavailable_connections_are_not_normalized_to_zero(self):
        self.evidence['connections'] = None
        self.assertFalse(self.result()['conditions']['7']['passed'])

    def test_historical_health_log_error_is_sticky(self):
        self.samples[0]['qdrant_health_unavailable'] = 1
        self.assertFalse(self.result()['conditions']['8']['passed'])

    def test_missing_interval_and_failed_observer_prevent_endpoint_pass(self):
        del self.samples[500:510]
        self.latest.update(status='observation_error', error='Docker stopped')
        result = self.result()
        self.assertFalse(result['passed'])
        self.assertFalse(result['evidence_integrity']['ok'])
        self.assertTrue(all(not result['conditions'][str(i)]['passed'] for i in range(3, 9)))

    def test_different_data_directory_fails_closed(self):
        self.evidence['source_binding']['ok'] = False
        self.assertFalse(self.result()['passed'])

    def test_log_scan_counts_markers_across_read_boundary_and_detects_rotation(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'backend.log'
            prefix = b'before start\n'
            path.write_bytes(prefix + b'x' * 65530 + b'qdrant_health_unavailable\n')
            baseline = dict(log_path=str(path), log_offset=len(prefix), log_prefix_sha256=hashlib.sha256(prefix).hexdigest())
            self.assertEqual(review.inspect_log(baseline)['occurrences'], 1)
            path.write_bytes(b'changed log prefix and lots of bytes' * 3000)
            with self.assertRaisesRegex(ValueError, 'prefix_changed'):
                review.inspect_log(baseline)

    def test_review_cli_is_repeatable_and_preserves_original_evidence(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name in ['start.json', 'latest.json', 'samples.jsonl']:
                (directory / name).write_text('original evidence', encoding='utf8')
            originals = {path.name: path.read_bytes() for path in directory.iterdir()}
            report = self.result()
            with patch.object(review, 'review', return_value=report), patch('sys.stdout', io.StringIO()) as output:
                for _ in range(2):
                    self.assertEqual(soak.main(['review', '--directory', str(directory)]), 0)
            self.assertTrue(json.loads(output.getvalue().splitlines()[0])['passed'])
            self.assertIn('通过（8/8）', (directory / 'final-review.txt').read_text(encoding='utf8'))
            for name, raw in originals.items():
                self.assertEqual((directory / name).read_bytes(), raw)
            report['passed'] = False
            report['failed_conditions'] = ['1']
            with patch.object(review, 'review', return_value=report), patch('sys.stdout', io.StringIO()):
                self.assertEqual(soak.main(['review', '--directory', str(directory)]), 1)

    def test_missing_baseline_still_outputs_all_eight_failures_without_traceback(self):
        with TemporaryDirectory() as temporary, patch('sys.stdout', io.StringIO()) as output:
            self.assertEqual(soak.main(['review', '--directory', temporary]), 1)
            report = json.loads(output.getvalue().splitlines()[0])
            self.assertEqual(report['failed_conditions'], [str(i) for i in range(1, 9)])
            self.assertNotIn('Traceback', output.getvalue())


class WorkloadReviewTests(SqlVectorFixture, unittest.TestCase):
    since = '2026-11-26T00:00:00.000Z'
    until = '2026-11-27T00:00:00.000Z'

    def count(self, receipts=()):
        path = self.root / 'activity.jsonl'
        path.write_text(''.join(json.dumps(row) + '\n' for row in receipts), encoding='utf8')
        return review.count_workload(self.since, self.until, path)

    def test_completed_questions_are_counted_once_and_window_is_enforced(self):
        with db.connect() as sql:
            sql.execute("INSERT INTO users(id,username,password_hash,role) VALUES(100,'soak-user','hash','user')")
            sql.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('soak',100,'kb')")
            def message(role, asked_at, status='done', citation_status=None):
                sql.execute('INSERT INTO messages(conversation_id,role,content,asked_at,status,citation_status) VALUES(?,?,?,?,?,?)',
                    ('soak', role, 'test', asked_at, status, citation_status))
            message('user', self.since)
            message('assistant', self.since)
            message('user', '2026-11-26T01:00:00.000Z')
            message('assistant', None)
            message('assistant', None)  # same user request, not a second question
            message('user', '2026-11-26T02:00:00.000Z')
            message('assistant', None, 'error')
            message('user', '2026-11-26T03:00:00.000Z')
            message('assistant', None, citation_status='conversational')
            message('user', '2026-11-28T00:00:00.000Z')
            message('assistant', None)
        self.assertEqual(self.count()['real_qa'], 1)

    def test_write_receipts_are_deduplicated_and_before_start_future_failed_are_excluded(self):
        receipt = dict(operation='rebuild', operation_id='op', document_id='doc', success=True,
            completed_at='2026-11-26T01:00:00.000Z', chroma_points=5, qdrant_points=5, pending_sync_failures=0)
        result = self.count([receipt, receipt, dict(receipt, operation_id='old', completed_at=self.since),
            dict(receipt, operation_id='future', completed_at='2026-11-28T00:00:00.000Z'),
            dict(receipt, operation_id='failed', success=False)])
        self.assertEqual(result['successful_writes'], 1)
        self.assertEqual(result['receipt_errors'], [])
        self.assertEqual(result['receipt_excluded'], dict(before_start=1, after_end=1, unsuccessful=1))

    def test_conflicting_receipts_or_different_point_counts_are_errors(self):
        receipt = dict(operation='upload', event_id='event', document_id='doc', success=True,
            completed_at='2026-11-26T01:00:00.000Z', chroma_points=2, qdrant_points=2, pending_sync_failures=0)
        result = self.count([receipt, dict(receipt, chroma_points=3, qdrant_points=3), dict(receipt, qdrant_points=0)])
        self.assertEqual(len(result['receipt_errors']), 2)

    def test_request_admission_audits_do_not_count_as_successful_writes(self):
        with db.connect() as sql:
            for action in ['上传文档', '请求重建索引']:
                sql.execute('INSERT INTO audit_events(actor,action,target,created_at) VALUES(?,?,?,?)',
                    ('user', action, 'doc', '2026-11-26T01:00:00.000Z'))
        self.assertEqual(self.count()['successful_writes'], 0)

    def test_only_completed_in_window_legacy_generation_is_counted(self):
        with db.connect() as sql:
            sql.execute("UPDATE documents SET status='ready',source_indexed=1,index_generation='generation' WHERE id='doc'")
            sql.execute('''INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest,indexed_at)
                VALUES('chunk','doc',1,'{}','text','digest','2026-11-26T02:00:00.000Z')''')
        result = self.count()
        self.assertEqual(result['successful_writes'], 1)
        self.assertTrue(result['count_is_conservative_lower_bound'])


if __name__ == '__main__':
    unittest.main()
