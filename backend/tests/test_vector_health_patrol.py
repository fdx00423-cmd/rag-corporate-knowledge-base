from collections import Counter
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import db
from vector_test_support import SqlVectorFixture

scripts = Path(__file__).resolve().parents[2] / 'scripts'
import sys
sys.path.insert(0, str(scripts))
import vector_health as health
import vector_soak as soak


class PatrolTests(SqlVectorFixture, unittest.TestCase):
    def test_cli_retains_default_full_audit_and_explicit_sample_arguments(self):
        for args, mode, size in [([], 'full', 20), (['--integrity', 'sample', '--sample-size', '7'], 'sample', 7)]:
            with patch.object(health, 'check_health', return_value=dict(ok=True)) as checker, patch('sys.stdout', io.StringIO()):
                self.assertEqual(health.main(args), 0)
            checker.assert_called_once_with(since=None, integrity=mode, sample_size=size)

    def test_quality_events_and_affected_answers_have_explicit_distinct_denominators(self):
        rows = [dict(conversation_id='a', message_id=1, reason='content_mismatch') for _ in range(3)]
        rows += [dict(conversation_id='b', message_id=2, reason='missing_citation'),
                 dict(conversation_id='c', message_id=3, reason=None)]
        quality = health.model_quality(rows)
        self.assertEqual(quality['completed_answers_with_checks'], 3)
        mismatch = quality['reasons']['content_mismatch']
        self.assertEqual((mismatch['events'], mismatch['affected_answers']), (3, 1))
        self.assertEqual(mismatch['affected_answer_rate'], 1 / 3)
        self.assertEqual(mismatch['events_per_answer'], 1)

    def test_empty_quality_window_has_unknown_rates_instead_of_zero_error_claim(self):
        quality = health.model_quality([])
        self.assertEqual(quality['completed_answers_with_checks'], 0)
        for value in quality['reasons'].values():
            self.assertIsNone(value['affected_answer_rate'])
            self.assertIsNone(value['events_per_answer'])

    def test_model_quality_counters_do_not_change_migration_exit_decision(self):
        state = self.state()
        state['model_quality_metrics'] = dict(participates_in_migration_acceptance=False,
            selected_window=health.model_quality([dict(conversation_id='a', message_id=1, reason='content_mismatch')]))
        report = health.build_report(Counter(one=1), Counter(one=1), state)
        self.assertTrue(report['ok'])
        self.assertTrue(report['migration_metrics']['ok'])
        self.assertFalse(report['model_quality_metrics']['participates_in_migration_acceptance'])
        self.assertEqual(report['model_quality_metrics']['selected_window']['reasons']['content_mismatch']['events'], 1)

    def test_quality_sql_windows_count_only_completed_audited_answers(self):
        now = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)
        with db.connect() as connection:
            user = connection.execute("INSERT INTO users(username,password_hash,role) VALUES('quality-user','unused','user')").lastrowid
            connection.execute("INSERT INTO conversations(id,user_id,kb_id) VALUES('quality',?,'kb')", (user,))
            for identity, status, reason, created in [(100, 'done', 'content_mismatch', now - timedelta(minutes=45)),
                    (101, 'done', 'missing_citation', now - timedelta(minutes=5)),
                    (102, 'streaming', 'missing_citation', now - timedelta(minutes=5)),
                    (103, 'done', 'content_mismatch', now - timedelta(days=2))]:
                connection.execute("INSERT INTO messages(id,conversation_id,role,content,status) VALUES(?,'quality','assistant','',?)", (identity, status))
                connection.execute("INSERT INTO citation_checks(conversation_id,message_id,result,reason,created_at) VALUES('quality',?,'rejected',?,?)", (identity, reason, health.utc_text(created)))
        state = health.sql_snapshot(now=now, since=health.utc_text(now - timedelta(minutes=30)))
        quality = state['model_quality_metrics']
        self.assertEqual(quality['last_24h']['completed_answers_with_checks'], 2)
        self.assertEqual(quality['selected_window']['completed_answers_with_checks'], 1)
        self.assertEqual(quality['selected_window']['reasons']['content_mismatch']['events'], 0)
        self.assertEqual(quality['selected_window']['reasons']['missing_citation']['events'], 1)

    def state(self):
        return dict(documents={'one': dict(filename='one.txt', status='ready'), 'two': dict(filename='two.txt', status='ready')},
                    pending_sync_failures=0, failure_ids=[], citation_checks_24h={}, citation_window_start='start',
                    citation_checks_selected_window={}, index_errors={'index_vector_missing': 0, 'index_vector_mismatch': 0})

    def test_equal_totals_cannot_hide_per_document_drift(self):
        report = health.build_report(Counter(one=2, two=1), Counter(one=1, two=2), self.state())
        self.assertEqual(report['sql_chunks'], report['qdrant_points'])
        self.assertFalse(report['ok'])
        self.assertEqual(report['mismatched_documents'], 2)
        self.assertEqual([row['difference'] for row in report['mismatches']], [1, -1])

    def test_matching_empty_and_existing_documents_pass(self):
        report = health.build_report(Counter(one=3), Counter(one=3), self.state())
        self.assertTrue(report['ok'])
        self.assertEqual(report['documents'][1]['sql_chunks'], 0)

    def test_pending_or_new_index_error_or_unscoped_point_fails(self):
        for field in ['pending_sync_failures', 'index_vector_missing', 'index_vector_mismatch', 'invalid_payload']:
            with self.subTest(field=field):
                state = self.state()
                if field == 'pending_sync_failures':
                    state[field] = 1
                elif field != 'invalid_payload':
                    state['index_errors'][field] = 1
                report = health.build_report(Counter(one=1), Counter(one=1), state,
                                             invalid_qdrant=['invalid'] if field == 'invalid_payload' else [])
                self.assertFalse(report['ok'])

    def test_daily_window_and_explicit_soak_window_are_independent(self):
        now = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)
        with db.connect() as connection:
            for reason, created in [('content_mismatch', now - timedelta(days=2)), ('index_vector_missing', now - timedelta(hours=1))]:
                connection.execute('''INSERT INTO citation_checks(conversation_id,message_id,result,reason,created_at)
                                      VALUES('room',1,'invalid',?,?)''', (reason, health.utc_text(created)))
        state = health.sql_snapshot(now=now, since=health.utc_text(now - timedelta(minutes=30)))
        self.assertEqual(state['citation_checks_24h'], {'index_vector_missing': 1})
        self.assertEqual(state['index_errors']['index_vector_missing'], 0)

    def test_reconciled_transient_failure_remains_visible_to_soak_audit(self):
        since = health.utc_text(datetime.now(timezone.utc) - timedelta(minutes=1))
        with db.connect() as connection:
            connection.execute("INSERT INTO vector_sync_failures(id,operation,document_id,reason,synced_at) VALUES('new','delete','doc','offline','synced')")
        state = health.sql_snapshot(since=since)
        self.assertEqual(state['pending_sync_failures'], 0)
        self.assertEqual(state['failure_ids_since_window'], ['new'])

    def test_cli_exit_code_covers_drift_pending_and_dependency_failure(self):
        for report in [dict(ok=False, mismatched_documents=1), dict(ok=False, pending_sync_failures=1), dict(ok=True)]:
            with patch.object(health, 'check_health', return_value=report), patch('sys.stdout', io.StringIO()):
                self.assertEqual(health.main([]), 0 if report['ok'] else 1)
        with patch.object(health, 'check_health', side_effect=OSError('offline')), patch('sys.stdout', io.StringIO()) as output:
            self.assertEqual(health.main([]), 1)
            self.assertIn('offline', output.getvalue())

    def test_since_rejects_naive_time_and_normalizes_timezone(self):
        with self.assertRaisesRegex(ValueError, 'since_requires_timezone'):
            health.parse_since('2026-11-26T16:00:00')
        self.assertEqual(health.parse_since('2026-11-26T16:00:00+08:00'), '2026-11-26T08:00:00.000Z')

    def test_qdrant_inventory_never_fetches_vectors_or_mutates_storage(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        client = Mock()
        client.scroll.side_effect = [([SimpleNamespace(id='1', payload={'document_id': 'one'})], 'next'),
                                     ([SimpleNamespace(id='2', payload={'document_id': 'two'})], None)]
        with patch.object(health.qdrant_connection, 'client', return_value=nullcontext(client)):
            self.assertEqual(health.qdrant_inventory(), (Counter(one=1, two=1), []))
        self.assertTrue(all(call.kwargs['with_vectors'] is False for call in client.scroll.call_args_list))
        self.assertEqual({call[0] for call in client.mock_calls}, {'scroll'})


class SoakEvidenceTests(SqlVectorFixture, unittest.TestCase):
    def test_connections_count_established_http_and_grpc_only(self):
        response = Mock(stdout='0: 00000000:18BD 00000000:1111 01\n1: 00000000:18BD 00000000:1111 06\n2: 00000000:18BE 00000000:1111 01\n')
        with patch.object(soak.subprocess, 'run', return_value=response):
            self.assertEqual(soak.connections('private')['established_total'], 2)

    def test_constant_connections_are_not_an_increasing_trend(self):
        self.assertFalse(soak.trend([0, 0, 0])['nondecreasing_with_growth'])
        self.assertTrue(soak.trend([0, 1, 2])['strictly_increasing'])

    def test_capture_requires_actual_first_health_epoch_and_rss(self):
        state = self.root / 'service.json'
        state.write_text(json.dumps(dict(server={}, read_backend='qdrant')), encoding='utf-8')
        with patch.object(soak.service, 'STATE', state):
            with self.assertRaisesRegex(ValueError, 'fresh_restart_required'):
                soak.capture(self.root / 'soak', 'container')

    def test_watcher_rejects_a_failure_even_after_it_was_reconciled(self):
        directory = self.root / 'soak'
        directory.mkdir()
        log = self.root / 'log'
        log.write_bytes(b'')
        now = health.utc_text(datetime.now(timezone.utc))
        vector = dict(failure_ids=[], mismatched_documents=0, mismatches=[], checked_at=now, ok=True)
        start = dict(started_at=now, earliest_review_at=now, server=dict(pid=123, started='same'), rss_bytes=100,
                     qdrant_connections=dict(established_total=0), vector_health=vector,
                     log_path=str(log), log_offset=0, container='test')
        soak.write_json(directory / 'start.json', start)
        state = dict(failure_ids=['new'], failure_ids_since_window=['new'], pending_sync_failures=0,
                     index_errors={'index_vector_missing': 0, 'index_vector_mismatch': 0})
        with patch.object(soak.service, 'process_info', return_value=dict(started='same', rss_bytes=100)), \
                patch.object(soak, 'connections', return_value=dict(established_total=0)), \
                patch.object(health, 'sql_snapshot', return_value=state), patch.object(soak, 'health_probe', return_value=dict(ok=True, report=vector)), \
                patch.object(soak, 'workload', return_value=dict(real_qa=50, successful_writes=10)), patch('sys.stdout', io.StringIO()):
            self.assertEqual(soak.watch(directory), 1)
        latest = json.loads((directory / 'latest.json').read_text())
        self.assertEqual(latest['status'], 'failed')
        self.assertEqual(latest['new_failure_records'], 1)
        self.assertFalse(latest['gates']['pending_always_zero'])


if __name__ == '__main__':
    unittest.main()
