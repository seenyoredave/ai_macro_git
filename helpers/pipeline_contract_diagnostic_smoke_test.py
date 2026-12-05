"""Offline tests for read-only, targeted contract diagnostics."""
from pathlib import Path
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import verify_pipeline_contracts as probe


class DiagnosticTests(unittest.TestCase):
    def test_eia_capture_uses_same_response_once(self):
        response = Mock(status_code=200)
        response.json.return_value = {
            'response': {'total': '1', 'data': [{'period': '2026-09', 'sales': '1'}]},
            'request': {'api_key': 'private-test-credential'},
        }
        with tempfile.TemporaryDirectory() as tmp, patch.object(probe, 'OUT', Path(tmp)), patch.dict(os.environ, {'EIA_API_KEY':'private-test-credential'}):
            result = probe._CapturedEIAResponse(response, 1)
            result.raise_for_status()
            payload = result.json()
            capture = (Path(tmp) / 'eia-retail-page-001.json').read_text()
            self.assertEqual(json.loads(capture), payload['response'])
            self.assertNotIn('private-test-credential', capture)
            response.json.assert_called_once()
            response.raise_for_status.assert_called_once()

    def test_capture_containing_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(probe, 'OUT', Path(tmp)), patch.dict(os.environ, {'EIA_API_KEY':'private-test-credential'}):
            with self.assertRaises(probe.ProbeFailure):
                probe._write_capture('fixture', b'{"x":"private-test-credential"}')
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_diagnostic_whitelist(self):
        self.assertEqual(probe._safe_eia_error(ValueError('EIA retail unexpected sales units')), 'EIA retail unexpected sales units')
        self.assertEqual(probe._safe_eia_error(ValueError('EIA retail incomplete geographic coverage for 2026-09-01')), 'EIA retail incomplete geographic coverage for 2026-09-01')
        self.assertEqual(probe._safe_eia_error(ValueError('https://example.invalid/?api_key=private')), 'ValueError')

    def test_only_eia_selected(self):
        with patch.object(probe, 'eia') as eia, patch.object(probe, 'peeringdb') as peering, patch.object(probe, 'bls') as bls, patch.object(probe, 'vip_public') as vip, patch.object(probe, 'btos') as btos, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(probe.main(['--checks','eia']), 0)
            eia.assert_called_once()
            for check in (peering, bls, vip, btos):
                check.assert_not_called()
            self.assertIn('Contract probes: 1/1', output.getvalue())

    def test_failure_exit_and_safe_stage(self):
        with patch.object(probe, 'eia', side_effect=probe.ProbeFailure('acquisition/normalization: EIA retail schema incomplete')), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(probe.main(['--checks','eia']), 1)
            self.assertIn('acquisition/normalization: EIA retail schema incomplete', output.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
