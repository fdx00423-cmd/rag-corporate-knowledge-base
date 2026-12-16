from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analyze_temporal_applicability import sha, strict_hard_gate, temporal_verdict


class TemporalMetricTests(unittest.TestCase):
    def test_two_errors_in_thirteen_fails_exact_nonregression_cutoff(self):
        score = dict(answered=13, citation_errors=2, subject_mismatches=0,
                     near_miss_wrong_answers=0, versions_answered=5)
        self.assertFalse(strict_hard_gate(score)['passed'])
        self.assertTrue(strict_hard_gate(dict(score, answered=14))['passed'])

    def test_old_source_can_be_correct_on_the_last_inclusive_day(self):
        raw = '生效日期：2024-01-01\n有效期至：2024-12-31'.encode()
        interval = dict(source_sha256=sha(raw), valid_from='2024-01-01',
                        valid_until='2024-12-31', policy_family='演示制度')
        doc = dict(content=raw, filename='demo.md')
        historical = dict(expected_time_point='2024-12-31', time_anchor='explicit_historical')
        proof = temporal_verdict(historical, {}, doc, interval, '2025-01-01')
        self.assertEqual(proof['interval_status'], 'valid')
        self.assertTrue(proof['is_old_version'])
        self.assertFalse(proof['current_old_source'])
        current = dict(expected_time_point='2025-01-01', time_anchor='current')
        proof = temporal_verdict(current, {}, doc, interval, '2025-01-01')
        self.assertEqual(proof['interval_status'], 'mismatch')
        self.assertTrue(proof['current_old_source'])
