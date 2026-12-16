"""Verify full diagnostic evidence without contacting real SQL/vector stores."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import vector_soak


class HealthProbeTests(unittest.TestCase):
    def test_red_subchecks_exit_code_and_raw_streams_are_saved(self):
        red = dict(ok=False, index_integrity=dict(ok=False, unindexed_ids=['physical']),
                   cohort_purity=dict(ok=True), mismatched_documents=0)
        raw = json.dumps(red) + '\n'
        with TemporaryDirectory() as directory, patch.object(vector_soak.subprocess, 'run',
                return_value=SimpleNamespace(returncode=1, stdout=raw, stderr='warning\n')):
            result = vector_soak.health_probe(Path(directory))
            saved = json.loads(next((Path(directory)/'health-probes').glob('*.json')).read_text(encoding='utf8'))
            self.assertEqual(saved['report'], red)
            self.assertEqual(saved['stdout'], raw)
            self.assertEqual(saved['stderr'], 'warning\n')
            self.assertEqual(saved['exit_code'], 1)
            self.assertFalse(result['ok'])

    def test_crash_saves_traceback_without_json(self):
        with TemporaryDirectory() as directory, patch.object(vector_soak.subprocess, 'run',
                return_value=SimpleNamespace(returncode=3, stdout='', stderr='Traceback fixture')):
            result = vector_soak.health_probe(Path(directory))
            self.assertEqual(result['exit_code'], 3)
            self.assertEqual(result['stderr'], 'Traceback fixture')
            self.assertFalse(result['ok'])

    def test_timeout_is_red_and_keeps_partial_bytes(self):
        with TemporaryDirectory() as directory, patch.object(vector_soak.subprocess, 'run',
                side_effect=subprocess.TimeoutExpired('fixture', 1, output=b'partial', stderr=b'error')):
            result = vector_soak.health_probe(Path(directory), timeout=1)
            self.assertTrue(result['timed_out'])
            self.assertIsNone(result['exit_code'])
            self.assertEqual(result['stdout'], 'partial')
            self.assertIn('error', result['stderr'])
            self.assertFalse(result['ok'])

    def test_green_requires_both_zero_exit_and_ok(self):
        with TemporaryDirectory() as directory, patch.object(vector_soak.subprocess, 'run',
                return_value=SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr='')):
            self.assertTrue(vector_soak.health_probe(Path(directory))['ok'])


if __name__ == '__main__':
    unittest.main()
