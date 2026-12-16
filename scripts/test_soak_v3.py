"""Deterministic v3 gate tests with fabricated timestamps, no real traffic."""
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import patch
import soak_v3 as v3


class V3Tests(unittest.TestCase):
    def fixture(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        baseline = dict(started_at=start.isoformat(), qdrant_connections=dict(established_total=0))
        health = dict(ok=True, pending_sync_failures=0, pending_retirements=0,
                      failure_ids_since_window=[], mismatched_documents=0, index_errors={'missing': 0})
        rows = [dict(captured_at=(start + timedelta(minutes=i)).isoformat(),
                     health=health, qdrant_connections=dict(established_total=0),
                     rss_v2=dict(growth_under_10_percent=True), qdrant_health_unavailable=0)
                for i in range(181)]
        calls = [dict(operation='qa' if i < 144 else 'rebuild', success=True,
                      started_at=(start + timedelta(seconds=i)).isoformat(),
                      completed_at=(start + timedelta(seconds=i + 1)).isoformat()) for i in range(156)]
        return baseline, rows, calls, start + timedelta(hours=3), {}, dict(
            started_at=(start + timedelta(minutes=150)).isoformat(), activity={'count': 1}), {'count': 1}, health

    def evaluate(self, values):
        with patch.object(v3.soak_rss, 'verdict', return_value={'passed': True}):
            return v3.evaluate(*values)

    def test_full_window_load_and_quiet_pass(self):
        self.assertTrue(self.evaluate(self.fixture())['passed'])

    def test_no_skipping_quiet_tail(self):
        values = list(self.fixture())
        values[5] = dict(started_at=(values[3] - timedelta(minutes=29)).isoformat(), activity={'count': 1})
        self.assertFalse(self.evaluate(values)['gates']['quiet_30min'])

    def test_any_business_change_in_quiet_fails(self):
        values = list(self.fixture()); values[6] = {'count': 2}
        self.assertFalse(self.evaluate(values)['passed'])

    def test_one_failed_call_fails(self):
        values = list(self.fixture()); values[2][0]['success'] = False
        self.assertFalse(self.evaluate(values)['gates']['successful_workload'])

    def test_gap_over_180_is_red(self):
        values = list(self.fixture()); values[1][50:55] = []
        self.assertFalse(self.evaluate(values)['gates']['continuous_3h'])

    def test_pending_or_index_error_fails(self):
        values = list(self.fixture()); values[7]['pending_sync_failures'] = 1
        self.assertFalse(self.evaluate(values)['gates']['vector_consistency'])

    def test_143_answers_or_11_writes_cannot_pass(self):
        values = list(self.fixture()); values[2].pop()
        self.assertFalse(self.evaluate(values)['passed'])

    def test_monotonically_growing_connections_fail(self):
        values = list(self.fixture())
        for index, row in enumerate(values[1]):
            row['qdrant_connections']['established_total'] = index
        self.assertFalse(self.evaluate(values)['gates']['connections'])

    def test_rss_growth_at_any_sample_fails(self):
        values = list(self.fixture()); values[1][4]['rss_v2']['growth_under_10_percent'] = False
        self.assertFalse(self.evaluate(values)['gates']['rss_v2'])

    def test_qa_during_quiet_fails_even_if_total_counts_enough(self):
        values = list(self.fixture())
        values[2][0]['completed_at'] = values[3].isoformat()
        self.assertFalse(self.evaluate(values)['gates']['quiet_30min'])


if __name__ == '__main__':
    unittest.main()
