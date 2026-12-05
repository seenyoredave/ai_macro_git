"""Offline regression checks for SEC request sharing and archive comparison."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
import requests
from loaders import bdc_filings_loader as bdc, commercialization_loader as commercial
from loaders import edgar_archive as archive, edgar_client as client, edgar_loader as edgar
from loaders import issuer_debt_facts as debt
from loaders.acquisition_scope import acquisition_scope

CIK = '0001652044'
RECENT = {'form': ['10-Q'], 'reportDate': ['2025-09-30'],
          'filingDate': ['2025-10-30'], 'accessionNumber': ['0001652044-25-000084'],
          'primaryDocument': ['goog-20250930.htm']}
PAYLOAD = {'cik': 1652044, 'filings': {'recent': RECENT}}


class AcquisitionIntegrityTests(unittest.TestCase):
    def test_all_submissions_consumers_share_exact_response(self):
        with tempfile.TemporaryDirectory() as tmp, acquisition_scope() as scope, \
                patch.object(client, '_sec_json', return_value=PAYLOAD) as get, \
                patch.object(bdc, 'TICKERS', ['GOOG']), \
                patch.object(bdc, 'load_ticker_cik_map', return_value={'GOOG': CIK}), \
                patch.dict(os.environ, {'AI_MACRO_MODE': 'automation'}):
            p = Path(tmp) / 'history.csv'
            pd.DataFrame({'Date': ['2025-09-30'], 'Ticker': ['GOOG']}).to_csv(p, index=False)
            before = p.read_bytes()
            fingerprint = edgar._filing_fingerprint(client.fetch_submissions(CIK), CIK)
            self.assertTrue(fingerprint)
            self.assertEqual(debt._submissions(CIK)[0][0], '10-Q')
            self.assertTrue(commercial._alphabet_sec_urls()[0].endswith('goog-20250930.htm'))
            report = bdc.refresh_bdc_filings(force_refresh=True, allow_live=True, path=p)
            self.assertEqual(report['errors'], {})
            self.assertEqual(p.read_bytes(), before)
            self.assertEqual(scope.summary()['SEC'], {'unique': 1, 'shared': 3, 'failed': 0})
            get.assert_called_once()

    def test_separate_owner_requests_are_not_cached_or_blocked(self):
        with patch.dict(os.environ, {'AI_MACRO_MODE': 'developer'}), \
                patch.object(client, '_sec_json', return_value=PAYLOAD) as get:
            client.fetch_submissions(CIK)
            client.fetch_submissions(CIK)
        self.assertEqual(get.call_count, 2)

    def test_submissions_reject_wrong_identity_and_schema(self):
        for bad in ({**PAYLOAD, 'cik': 123}, {'cik': 1652044}, None):
            with acquisition_scope(), patch.object(client, '_sec_json', return_value=bad) as get:
                for _ in range(2):
                    with self.assertRaises(ValueError):
                        client.fetch_submissions(CIK)
                get.assert_called_once()

    def test_alias_identity_and_official_map_precedence(self):
        self.assertEqual(client.resolve_issuer_cik('fanuy', {}), '0001446596')
        self.assertEqual(client.resolve_issuer_cik('OMRNY', {}), '0000800954')
        self.assertEqual(client.resolve_issuer_cik('FANUY', {'FANUY': '0000000001'}), '0000000001')
        self.assertIsNone(client.resolve_issuer_cik('OTHER', {}))

    def test_actual_legacy_archive_does_not_outscore_verified_fiscal_years(self):
        # Use the retained historical rows, not invented archive amounts. The
        # live candidate below is synthetic and tests the comparison only.
        rows = pd.read_csv(ROOT / 'archive/edgar_history.csv')
        rows = rows[(rows['Date'] == '2026-07-29') & rows['Ticker'].isin(['ABNB', 'AFL', 'AUR', 'CB', 'CI', 'MET', 'PRU', 'TRV', 'VEEV'])]
        self.assertEqual(len(rows), 9)
        for _, row in rows.iterrows():
            old = row.to_dict()
            live = {**old, 'Revenue': 1e9, 'Revenue FY': 2025,
                    'Revenue Growth': 0.05, 'CapEx': float('nan'), 'CapEx FY': None,
                    'CapEx Growth': float('nan'), 'EDGAR Status': 'Partial: CapEx unavailable'}
            self.assertFalse(archive._valid_fiscal_year(old['Revenue FY']), old['Ticker'])
            self.assertFalse(archive._is_usable_edgar_row(old), old['Ticker'])
            self.assertTrue(archive._is_usable_edgar_row(live))
            self.assertGreater(archive._edgar_quality_score(live), archive._edgar_quality_score(old), old['Ticker'])

    def test_real_quality_guard_preserves_valid_capex(self):
        full = {'Revenue': 100, 'Revenue FY': 2025, 'CapEx': 10, 'CapEx FY': 2025,
                'Revenue Growth': .2, 'CapEx Growth': .1, 'CIK': CIK, 'EDGAR Status': 'OK'}
        partial = {**full, 'CapEx': None, 'CapEx FY': None, 'CapEx Growth': None, 'EDGAR Status': 'Partial: CapEx unavailable'}
        self.assertGreater(archive._edgar_quality_score(full), archive._edgar_quality_score(partial))
        self.assertTrue(archive._is_usable_edgar_row(full))
        self.assertFalse(archive.is_archive_eligible_edgar_payload({**full, 'CapEx FY': 1230000, 'EDGAR Source': 'SEC Live'}))
        for bad in (None, float('nan'), 2025.5, float('inf'), 1230000, 'not a year'):
            self.assertFalse(archive._valid_fiscal_year(bad))
        self.assertTrue(archive._valid_fiscal_year('2025.0'))

    def test_failed_provider_does_not_replace_retained_row(self):
        old = {'Revenue': 100, 'Revenue FY': 2025, 'CapEx': 10, 'CapEx FY': 2025,
               'CIK': CIK, 'EDGAR Status': 'OK'}
        with patch.object(edgar, 'automation_mode', return_value=False), \
                patch.object(edgar, 'fetch_company_facts', side_effect=requests.ConnectionError('fixture')):
            data, report = edgar._fetch_live_edgar_subset(['GOOG'], {'GOOG': CIK}, {'GOOG': old})
        self.assertEqual(data['GOOG']['Revenue'], old['Revenue'])
        self.assertEqual(data['GOOG']['CapEx'], old['CapEx'])
        self.assertEqual(report['live_failed_tickers'], ['GOOG'])
        self.assertEqual(data['GOOG']['EDGAR Source'], 'Archive Fallback')


if __name__ == '__main__':
    unittest.main(verbosity=2)
