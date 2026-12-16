"""Retry, strict final acceptance, and Qdrant self-query regression tests."""
from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import soak_integrity as policy
import soak_v3
import vector_health as health


def report(*, visible=True):
    return dict(ok=visible, checked_at='2026-11-28T05:00:00Z',
        qdrant_index_integrity=dict(ok=visible, coverage_complete=True,
            missing=[] if visible else [dict(physical_id='test-point')]),
        migration_metrics=dict(ok=visible, mismatched_documents=0, pending_sync_failures=0,
            index_errors={}, pending_retirements=0, invalid_qdrant_points=0, cohort_purity_ok=True))


class RetryTests(TestCase):
    def test_recovery_is_nonblocking_and_keeps_both_full_attempts(self):
        wait = Mock()
        result = policy.check_with_retries(check=Mock(side_effect=[report(visible=False), report()]), sleeper=wait)
        self.assertTrue(result['ok'])
        retry = result['integrity_retry']
        self.assertEqual([attempt['integrity_ok'] for attempt in retry['attempts']], [False, True])
        self.assertEqual(retry['transient_missing'], 1)
        self.assertEqual(retry['persistent_missing'], 0)
        wait.assert_called_once_with(30)

    def test_persistent_qdrant_blocks_and_is_recorded(self):
        wait = Mock()
        with TemporaryDirectory() as folder, patch.object(health.db, "DATA", Path(folder)):
            path = Path(folder) / 'persistent_missing.json'
            result = policy.check_with_retries(check=lambda: report(visible=False), sleeper=wait, observation_path=path)
            saved = json.loads(path.read_bytes())
        self.assertFalse(result['ok'])
        self.assertEqual(result['integrity_retry']['persistent_missing'], 1)
        self.assertEqual(saved['persistent_missing_physical_ids'], ['test-point'])
        self.assertEqual(wait.call_count, 2)

    def test_recovery_cannot_erase_prior_sql_gate_failure(self):
        first = report(visible=False)
        first['migration_metrics']['mismatched_documents'] = 1
        result = policy.check_with_retries(check=Mock(side_effect=[first, report()]), sleeper=Mock())
        self.assertFalse(result['ok'])
        self.assertEqual(result['integrity_retry']['hard_failure_attempts'], [1])

    def test_crash_does_not_establish_recovery(self):
        result = policy.check_with_retries(check=Mock(side_effect=[report(visible=False), OSError('offline'),
            OSError('offline')]), sleeper=Mock())
        self.assertFalse(result['ok'])
        self.assertEqual(result['integrity_retry']['events'], [])

    def test_qdrant_self_check_uses_own_vector_and_single_id(self):
        client = Mock()
        client.scroll.return_value = ([SimpleNamespace(id=1, vector=[1., 0.], payload={'physical_id': 'p'})], None)
        client.query_points.return_value = SimpleNamespace(points=[SimpleNamespace(id=1)])
        with patch.object(health.qdrant_connection, 'client', return_value=nullcontext(client)):
            result = policy.qdrant_self_check()
        self.assertTrue(result['ok'])
        self.assertEqual(result['checked_points'], 1)
        args = client.query_points.call_args.kwargs
        self.assertEqual(args['query_filter'].must[0].has_id, [1])
        self.assertEqual(args['query'], [1., 0.])

    def test_review_blocks_on_a_historical_persistent_event(self):
        summary = dict(transient_missing=1, persistent_missing=1, mean_transient_recovery_seconds=36)
        with patch.object(soak_v3, 'archive_window', return_value=summary):
            result = soak_v3.record_missing_summary(Path('unused'), {'rules_version': 'v4'}, {'passed': True}, None)
        self.assertFalse(result['passed'])
        self.assertFalse(result['gates']['no_persistent_missing'])
