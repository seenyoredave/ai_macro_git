"""Offline checks for paired weekly financial-conditions history and refresh outcomes."""
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
# Only import the orchestration module; no market provider is called here.
try:
    import yfinance
except ImportError:
    sys.modules['yfinance'] = types.ModuleType('yfinance')
import pandas as pd
from loaders import nfci_loader as nfci, fred_loader as fred
from automation.research_refresh import _node_outcome


class FinancialConditionsTests(unittest.TestCase):
    def setUp(self):
        self.retained = nfci._normalize_nfci_history(pd.read_csv(ROOT / 'data/finance/nfci_anfci_history.csv'))
        self.assertGreater(len(self.retained), 2800)
        self.assertTrue(self.retained[['Value', 'ANFCI']].notna().all().all())

    def run_live(self, candidate):
        client = Mock()
        client.get_series.side_effect = [candidate.set_index('Date')['Value'], candidate.set_index('Date')['ANFCI']]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'history.csv'
            self.retained.to_csv(path, index=False)
            before = path.read_bytes()
            with patch.object(nfci, 'NFCI_HISTORY_PATH', path), patch.object(nfci, '_get_fred_client', return_value=client), patch.object(nfci, 'repository_writes_enabled', return_value=True), patch.object(nfci.requests, 'get', side_effect=AssertionError('unexpected network')):
                result = nfci.load_nfci_history(force_refresh=True, allow_live=True)
            return result, before, path.read_bytes(), client.get_series.call_count

    def test_complete_history_accepts_revision(self):
        candidate = self.retained.copy()
        candidate.loc[5, 'Value'] += .001
        result, before, after, calls = self.run_live(candidate)
        self.assertEqual(result.attrs['load_report']['source_mode'], 'live')
        self.assertEqual(len(result), len(self.retained))
        self.assertAlmostEqual(result.loc[5, 'Value'], candidate.loc[5, 'Value'])
        self.assertNotEqual(before, after)
        self.assertEqual(calls, 2)

    def check_rejection(self, candidate):
        result, before, after, _ = self.run_live(candidate)
        self.assertEqual(result.attrs['load_report']['source_mode'], 'retained_fallback')
        self.assertIn('nfci_history', result.attrs['load_report']['errors'])
        self.assertEqual(before, after)
        pd.testing.assert_frame_equal(result, self.retained)
        self.assertEqual(_node_outcome({'source_mode':'live', 'nfci_history':result.attrs['load_report']}, attempted_live=True)[0], 'partial')

    def test_truncated_prefix(self):
        self.check_rejection(self.retained.iloc[12:].copy())

    def test_regressed_release(self):
        self.check_rejection(self.retained.iloc[:-1].copy())

    def test_missing_internal_week(self):
        self.check_rejection(self.retained.drop(index=55))

    def test_missing_adjusted_observation(self):
        candidate = self.retained.copy()
        candidate.loc[32, 'ANFCI'] = float('nan')
        self.check_rejection(candidate)

    def test_wrong_weekday(self):
        candidate = self.retained.copy()
        candidate.loc[32, 'Date'] += pd.Timedelta(days=1)
        self.check_rejection(candidate)

    def test_reader_uses_retained_only(self):
        with patch.object(nfci, '_get_fred_client', side_effect=AssertionError('unexpected acquisition')):
            result = nfci.load_nfci_history(force_refresh=True, allow_live=False)
        self.assertEqual(result.attrs['load_report']['source_mode'], 'retained')
        self.assertEqual(len(result), len(self.retained))

    def test_full_fred_history_rejects_missing_observation(self):
        contracts = (
            ('industrial_production_history.csv', 'Observation Date', 'Industrial Production'),
            ('info_processing_investment_history.csv', 'Observation Date', 'Info Processing Investment Level'),
            ('bank_credit_tightening_history.csv', 'Date', 'Tightening Percent'),
            ('bank_tier1_capital_history.csv', 'Date', 'Tier 1 Capital Ratio (%)'),
            ('business_loan_delinquency_history.csv', 'Date', 'Business Loan Delinquency Rate (%)'),
        )
        for file, date_col, value_col in contracts:
            with self.subTest(file=file):
                frame = pd.read_csv(ROOT / 'data' / file)
                fred._require_complete_history(frame.copy(), frame, date_col, value_col)
                with self.assertRaisesRegex(ValueError, 'omitted retained'):
                    fred._require_complete_history(frame.iloc[1:].copy(), frame, date_col, value_col)
                with self.assertRaisesRegex(ValueError, 'omitted retained'):
                    fred._require_complete_history(frame.drop(index=3), frame, date_col, value_col)

    def test_rejected_indpro_history_keeps_file(self):
        frame = pd.read_csv(ROOT / 'data/industrial_production_history.csv')
        series = frame.set_index(pd.to_datetime(frame['Observation Date']))['Industrial Production']
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'history.csv'
            frame.to_csv(path, index=False)
            before = path.read_bytes()
            with patch.object(fred, 'INDPRO_HISTORY_PATH', path), patch.object(fred, 'repository_writes_enabled', return_value=True):
                with self.assertRaisesRegex(ValueError, 'omitted retained'):
                    fred._persist_live_series_history('Industrial Production', series.iloc[1:])
                self.assertEqual(path.read_bytes(), before)
                with self.assertRaisesRegex(ValueError, 'omitted retained'):
                    fred._persist_indpro_history(frame.iloc[1:])
                self.assertEqual(path.read_bytes(), before)

    def test_rejected_history_cannot_feed_growth(self):
        series = pd.Series([100., 200.], index=pd.to_datetime(['2024-01-01','2025-01-01']))
        client = Mock()
        client.get_series.return_value = series
        with patch.object(fred, 'get_fred_client', return_value=client), patch.object(fred, '_latest_fred_archive_fallback', return_value={}), patch.object(fred.fred_indicators, 'FRED_INDICATORS', {'Industrial Production':'INDPRO'}), patch.object(fred, '_persist_live_series_history', side_effect=ValueError('incomplete')), patch.object(fred, '_hydrate_industrial_growth', side_effect=lambda payload, client:payload), patch.object(fred, '_hydrate_information_investment', side_effect=lambda payload, client:payload):
            result = fred.load_fred(force_refresh=True, allow_live=True)
        self.assertTrue(pd.isna(result['Industrial Production YoY']['value']))
        self.assertEqual(result['Industrial Production YoY']['source'], 'FRED Live Failed')

    def test_no_report_is_failure(self):
        self.assertEqual(_node_outcome({}, attempted_live=True)[0], 'failed')
        self.assertEqual(_node_outcome({}, attempted_live=False)[0], 'retained')

    def test_mixed_retained_is_partial(self):
        self.assertEqual(_node_outcome({'source_mode':'live_with_retained_fallback'}, attempted_live=True)[0], 'partial')
        self.assertEqual(_node_outcome({'source_mode':'live','missing_series':['X']}, attempted_live=True)[0], 'partial')

    def test_verified_current_is_success(self):
        for report in ({'source_mode':'retained_current'}, {'source_mode':'retained','refresh_status':'already_current'}, {'source_mode':'checked_current'}):
            self.assertEqual(_node_outcome(report, attempted_live=True)[0], 'success')


if __name__ == '__main__':
    unittest.main(verbosity=2)
