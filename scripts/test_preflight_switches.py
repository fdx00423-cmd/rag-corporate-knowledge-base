import contextlib
import io
import json
import unittest
from unittest.mock import Mock, patch

import preflight_switches as probe


def event(version, missing=()):
    return {
        'id': 'fixture-event', 'conversation_id': 'fixture-room', 'message_id': 37,
        'state': 'scored', 'rule_version': version,
        'created_at': '2026-12-03T09:00:02.120Z', 'reason_codes': ['strong_evidence'],
        'signals': {key: {} for key in probe.SIGNALS.values() if key not in missing},
    }


class PreflightTests(unittest.TestCase):
    args = ['audit', '--base-url', 'http://127.0.0.1:18095', '--conversation-id', 'fixture-room',
            '--answer-id', '37', '--since', '2026-12-03T09:00:00Z']
    worker = {key:probe.EXPECTED[key] for key in probe.WORKER_ONLY}

    def run_probe(self, record, *, flags=None, extra=()):
        stdout = io.StringIO()
        with (contextlib.redirect_stdout(stdout), patch.dict('os.environ', {'PREFLIGHT_TOKEN':'fixture'}),
              patch.object(probe, 'fetch_event', return_value=record),
              patch.object(probe, 'load_flags', return_value=flags)):
            code = probe.main([*self.args, *extra])
        return code, json.loads(stdout.getvalue())

    def test_v15_default_event_and_full_worker_check(self):
        record = event('confidence-v15-field-binding')
        code, report = self.run_probe(record)
        self.assertEqual(code, 0)
        self.assertFalse(report['fully_verified'])
        self.assertCountEqual(report['unverified'], probe.WORKER_ONLY)
        code, report = self.run_probe(record, flags=self.worker, extra=['--require-all'])
        self.assertEqual(code, 0)
        self.assertTrue(report['fully_verified'])
        self.assertCountEqual(report['signals_present'], probe.SIGNALS.values())

    def test_v14_reports_field_disabled(self):
        code, report = self.run_probe(event('confidence-v14-temporal-applicability', ('field_binding',)))
        self.assertEqual(code, 1)
        self.assertEqual(report['differences'], ['rule_version', probe.FIELD])

    def test_v13_reports_both_missing_capabilities(self):
        record = event('confidence-v13-subject-binding', ('field_binding', 'temporal_applicability'))
        code, report = self.run_probe(record)
        self.assertEqual(code, 1)
        self.assertCountEqual(report['differences'], ['rule_version', probe.FIELD, probe.TEMPORAL])

    def test_v15_cannot_mask_missing_signal(self):
        code, report = self.run_probe(event('confidence-v15-field-binding', ('gate_policy', 'temporal_guard')))
        self.assertEqual(code, 1)
        self.assertCountEqual(report['differences'], [probe.V2, probe.GUARD])

    def test_worker_conflict_and_unverified_strict_mode(self):
        record = event('confidence-v15-field-binding')
        code, report = self.run_probe(record, extra=['--require-all'])
        self.assertEqual(code, 1)
        self.assertCountEqual(report['unverified'], probe.WORKER_ONLY)
        flags = {**self.worker, probe.BUDGET:False, probe.RERANK:True}
        code, report = self.run_probe(record, flags=flags)
        self.assertEqual(code, 1)
        self.assertCountEqual(report['differences'], [probe.BUDGET, probe.RERANK])

    def test_rollback_profile_accounts_for_guard_masked_by_v2(self):
        code, report = self.run_probe(event('confidence-v15-field-binding', ('gate_policy', 'temporal_guard')),
                                      flags=self.worker, extra=['--require-all', '--disabled', probe.V2])
        self.assertEqual(code, 0)
        self.assertTrue(report['switches'][probe.GUARD]['expected'])
        self.assertFalse(report['switches'][probe.GUARD]['expected_effective'])

    def test_cache_reuse_is_not_evidence(self):
        record = event('confidence-v15-field-binding')
        code, report = self.run_probe({**record, 'reason_codes':['cache_reuse']})
        self.assertEqual(code, 2)
        self.assertIn('缓存复用', report['error'])

    def test_fetch_uses_only_get_and_filters_existing_turn(self):
        opener = Mock()
        record = event('confidence-v15-field-binding')
        opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(json.dumps({'items':[
            {**record, 'message_id':38}, record], 'has_more':False}).encode()))
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch.object(probe, 'build_opener', return_value=opener):
            result = probe.fetch_event('http://localhost:8080','fixture','fixture-room',37,
                                       probe.timestamp('2026-12-03T09:00:00Z'))
        self.assertEqual(result, record)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.method, 'GET')
        self.assertEqual(request.data, None)
        self.assertTrue(request.full_url.startswith('http://localhost:8080/api/admin/confidence?'))
