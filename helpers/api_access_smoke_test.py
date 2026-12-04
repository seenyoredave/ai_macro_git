"""Offline regression coverage for the standalone API access checks."""
import contextlib
import io
import os
import unittest
from unittest.mock import patch

import verify_api_access as check


class ApiAccessTests(unittest.TestCase):
    def test_eia(self):
        with patch.object(check, 'fetch_json', return_value={'response': {'data': [
            {'stateid': 'CO', 'sectorid': 'RES', 'period': '2024-01', 'price': 12.5}
        ]}}) as request:
            check.eia('secret')
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs['params']['api_key'], 'secret')

    def test_eia_empty(self):
        with patch.object(check, 'fetch_json', return_value={'response': {'data': []}}):
            with self.assertRaises(check.ProbeFailure):
                check.eia('secret')

    def test_census(self):
        with patch.object(check, 'fetch_json', return_value=[
            ['data_type_code', 'time_slot_id', 'seasonally_adj', 'category_code', 'cell_value'],
            ['1', '1', 'yes', 'TOTAL', '100'],
        ]) as request:
            check.census('secret')
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs['params']['key'], 'secret')

    def test_census_non_numeric(self):
        with patch.object(check, 'fetch_json', return_value=[['cell_value'], ['bad']]):
            with self.assertRaises(check.ProbeFailure):
                check.census('secret')

    def test_bls(self):
        with patch.object(check, 'fetch_json', return_value={'status': 'REQUEST_SUCCEEDED',
            'message': [], 'Results': {'series': [{'seriesID': 'CES0000000001', 'data': [
                {'year': '2024', 'period': 'M01', 'value': '150000'}]}]}}) as request:
            check.bls('secret')
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs['body']['registrationkey'], 'secret')

    def test_bls_rejects_key_warning(self):
        with patch.object(check, 'fetch_json', return_value={
            'status': 'REQUEST_SUCCEEDED', 'message': ['registration key invalid']}):
            with self.assertRaises(check.ProbeFailure):
                check.bls('secret')

    def test_peeringdb(self):
        with patch.object(check, 'fetch_json', return_value={'data': [
            {'id': 1, 'name': 'Fixture', 'country': 'US'}]}) as request:
            check.peeringdb('secret')
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.kwargs['headers']['Authorization'], 'Api-Key secret')

    def test_peeringdb_empty(self):
        with patch.object(check, 'fetch_json', return_value={'data': []}):
            with self.assertRaises(check.ProbeFailure):
                check.peeringdb('secret')

    def test_missing_key_no_network(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(check, 'fetch_json') as request:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check.main(), 1)
            request.assert_not_called()

    def test_failure_does_not_log_secret(self):
        env = {var: 'secret-value' for _, var, _ in check.PROBES}
        with patch.dict(os.environ, env, clear=True), patch.object(
            check, 'fetch_json', side_effect=RuntimeError('secret-value')
        ) as request, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.main(), 1)
            self.assertEqual(request.call_count, 4)
            self.assertNotIn('secret-value', output.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
