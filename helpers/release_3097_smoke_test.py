"""Read-only regressions of the real Reader path and historical FX reconstruction."""
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from helpers import historical_financial_fx as audit
from helpers import disclosure_fx
from helpers.issuer_financial_evidence import DISCLOSURES

class AuditTests(unittest.TestCase):
    def test_exact_amount_match_and_no_future_release(self):
        c=audit.statement_candidates({})
        self.assertEqual(audit.match_publication(c,'FANUY','CapEx',21181000000.,'2026-12-04','2026-12-05')[:2],('2026-03-31','2026-04-24'))
        self.assertIsNone(audit.match_publication(c,'FANUY','CapEx',21181000001.,'2026-12-04','2026-12-05'))
        self.assertIsNone(audit.match_publication(c,'FANUY','CapEx',21181000000.,'2026-04-23','2026-12-05'))
        self.assertIsNone(audit.match_publication(c,'FANUY','CapEx',21181000000.,'2026-12-05','2026-12-04'))
    def test_quarterly_duration_and_unique_match(self):
        frame={'columns':['2026-09-30','2026-06-30','2026-03-31','2025-12-31'],'index':['Total Revenue'],'data':[[100,200,300,400]]}
        c=audit.statement_candidates({'tickers':{'TSM':{'quarterly_income_stmt':{'frame':json.dumps(frame)}}}})
        self.assertEqual(audit.match_publication(c,'TSM','Revenue',1000,'2026-11-01','2026-11-01')[:2],('2026-09-30','2026-10-15'))
        c['TSM']['Revenue'].append(('2026-06-30',1000,'income_stmt'))
        self.assertIsNone(audit.match_publication(c,'TSM','Revenue',1000,'2026-11-01','2026-11-01'))
        frame['columns'][-1]='2025-09-30'
        c=audit.statement_candidates({'tickers':{'TSM':{'quarterly_income_stmt':{'frame':json.dumps(frame)}}}})
        self.assertIsNone(audit.match_publication(c,'TSM','Revenue',1000,'2026-11-01','2026-11-01'))
    def test_derived_value_uses_current_cap(self):
        row=audit.derive({'Market Cap':1000,'Total Debt':50,'Cash':100,'Forward EBIT':100})
        self.assertEqual(row['Net Debt'],-50);self.assertEqual(row['Enterprise Value'],950);self.assertEqual(row['Forward EV/EBIT'],9.5)
    def test_primary_rate_and_float32_match(self):
        from types import SimpleNamespace
        fx=SimpleNamespace(FX_SERIES={'JPY':('DEXJPUS',True),'EUR':('DEXUSEU',False)})
        self.assertAlmostEqual(audit.publication_rate('JPY','2026-04-24',pd.DataFrame(),fx),1/159.35)
        self.assertAlmostEqual(audit.publication_rate('EUR','2026-01-28',pd.DataFrame(),fx),1.1941)
        self.assertIsNone(audit.publication_rate('JPY','2026-04-25',pd.DataFrame(),fx))
        c=audit.statement_candidates({})
        self.assertIsNotNone(audit.match_publication(c,'OMRNY','Revenue',float(np.float32(767351e6)),'2026-12-04','2026-12-05'))

    def test_disclosure_match_needs_one_period_published_before_the_quote(self):
        record = DISCLOSURES[0]
        index = disclosure_fx.build_index([record])
        value = float(np.float32(record.amount))
        self.assertEqual(disclosure_fx.disclosure_match(index, record.ticker, record.field, value, '2026-06-12'), record)
        self.assertIsNone(disclosure_fx.disclosure_match(index, record.ticker, record.field, value + 1, '2026-06-12'))
        self.assertIsNone(disclosure_fx.disclosure_match(index, record.ticker, record.field, value, record.published))

        earlier_period = replace(record, period_end='2025-12-31', published='2026-02-19')
        ambiguous = disclosure_fx.build_index([record, earlier_period])
        self.assertIsNone(disclosure_fx.disclosure_match(ambiguous, record.ticker, record.field, value, '2026-06-12'))
        self.assertFalse(disclosure_fx.same_balance_sheet(record, earlier_period))

    def test_disclosure_rate_does_not_fill_gaps_using_isolated_early_rates(self):
        fx = SimpleNamespace(FX_SERIES={'JPY': ('DEXJPUS', True)})
        retained = {'JPY': pd.Series([0.006, 0.007], index=pd.to_datetime(['2026-06-12', '2026-06-15']))}
        self.assertEqual(disclosure_fx.disclosure_rate('JPY', '2026-04-24', retained, fx),
                         ('2026-04-24', 1 / 159.35))
        self.assertIsNone(disclosure_fx.disclosure_rate('JPY', '2026-04-25', retained, fx))
        self.assertEqual(disclosure_fx.disclosure_rate('JPY', '2026-06-14', retained, fx), ('2026-06-12', 0.006))
        self.assertIsNone(disclosure_fx.disclosure_rate('JPY', '2026-07-01', retained, fx))

class RepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from helpers.streamlit_runtime_stub import install_streamlit_stub
        install_streamlit_stub()
        from loaders import market_currency as fx,market_loader as market
        cls.fx,cls.market=fx,market
        cls.raw=pd.read_csv(ROOT/'archive/yf_history.csv',low_memory=False)
        cls.frozen=cls.raw.loc[pd.to_datetime(cls.raw.Date).le(pd.Timestamp('2026-12-05'))].copy()
    def test_cutoff_recovery_without_future_fx(self):
        fx=self.fx
        rates=pd.DataFrame({'DEXJPUS':[150.,160.]},index=pd.to_datetime(['2026-01-01','2026-03-01']))
        raw=pd.DataFrame({'Ticker':['FANUY','FANUY'],'Date':['2026-02-01','2025-12-31'],'Market Data Date':['2026-02-01','2025-12-31'],'Revenue':[1500.,1500.]})
        with patch.object(fx,'_retained_fx_rates',return_value=rates):
            normalized=fx.normalize_legacy_amounts(raw)
        self.assertAlmostEqual(normalized.iloc[0].Revenue,10.)
        self.assertTrue(pd.isna(normalized.iloc[1].Revenue))
        self.assertEqual(normalized.iloc[0]['Financial FX Date'],'2026-01-01')
    def test_actual_reader_recovers_december_snapshot(self):
        fx,market=self.fx,self.market
        foreign=sorted(fx.LEGACY_NON_USD); tickers=tuple((t,t) for t in foreign)
        path=ROOT/'archive/yf_history.csv'; original=path.read_bytes()
        with patch.object(fx,'_retained_fx_rates',return_value=fx._legacy_rates()):
            normalized=fx.normalize_legacy_amounts(self.frozen)
            selected=market._latest_valid_market_rows(normalized,dict(tickers)).set_index('Ticker')
            with patch.object(market,'load_yf_history',return_value=normalized):
                recovered=market._load_yfinance_cached(tickers,force_refresh=False,allow_live=False).set_index('Ticker')
            self.assertEqual(set(recovered.index),set(foreign))
            fields=list(audit.FIELDS)
            self.assertTrue(selected[fields].isna().all().all())
            self.assertEqual(int(recovered[fields].notna().sum().sum()),108)
            self.assertEqual(int(recovered[['Enterprise Value','Forward EV/EBIT']].notna().sum().sum()),18)
            pd.testing.assert_frame_equal(recovered[['Price','Market Cap','Market Data Date','Date']],selected[['Price','Market Cap','Market Data Date','Date']])
            np.testing.assert_allclose(recovered['Enterprise Value'],recovered['Market Cap']+recovered['Net Debt'])
            np.testing.assert_allclose(recovered['Forward EV/EBIT'],recovered['Enterprise Value']/recovered['Forward EBIT'])
            self.assertAlmostEqual(recovered.loc['FANUY','Revenue'],5792195504.914743,places=3)
            self.assertEqual(json.loads(recovered.loc['FANUY','Financial FX Provenance'])['Revenue']['status'],'retained')
            self.assertEqual(json.loads(recovered.loc['FANUY','Financial FX Provenance'])['Revenue']['retained_market_date'],'2026-12-04')
        self.assertEqual(path.read_bytes(),original)
    def test_parallel_reconstruction_on_reviewed_archive(self):
        fx=self.fx;cache=json.loads((ROOT/'data/yahoo_statement_state.json').read_text())
        original=self.frozen.copy(deep=True)
        with patch.object(fx,'_retained_fx_rates',return_value=fx._legacy_rates()):
            result=audit.compare(self.frozen,cache,fx)
        pd.testing.assert_frame_equal(self.frozen,original)
        self.assertEqual(result['counts']['legacy_rows'],882)
        self.assertEqual(result['counts']['matched_fields'],2800)
        self.assertEqual(result['counts']['cutoff_lost'],0)
        self.assertEqual(result['counts']['cutoff_recovered'],0)
        self.assertEqual(result['counts']['cutoff_changed'],0)
        daily=result['daily'].set_index('Date').loc['2026-12-04']
        self.assertAlmostEqual(daily['quote_date Revenue']/1e9,430.920451821281,places=6)
        self.assertAlmostEqual(daily['publication_date Revenue']/1e9,435.505745783415,places=6)
        self.assertAlmostEqual(daily['quote_date CapEx']/1e9,61.244118751331,places=6)
        self.assertAlmostEqual(daily['publication_date CapEx']/1e9,62.797231035047,places=6)
        print('\nHistorical replay:',json.dumps(result['counts'],sort_keys=True),flush=True)

    def test_verified_disclosures_replay_preserves_the_archive(self):
        fx = self.fx
        raw = self.frozen.reset_index(drop=True)
        original = raw.copy(deep=True)
        with patch.object(fx, '_retained_fx_rates', return_value=fx._legacy_rates()):
            result = disclosure_fx.replay(raw, fx)
        pd.testing.assert_frame_equal(original, raw)
        matches, valuations = result['matches'], result['valuations']
        baseline, candidate = result['baseline'], result['candidate']
        self.assertEqual(len(matches), 1296)
        self.assertEqual(len(matches[['ticker', 'field', 'period_end']].drop_duplicates()), 44)
        self.assertTrue((matches['published'] < matches['quote_date']).all())
        self.assertTrue((matches['published'] < matches['archive_date']).all())
        self.assertTrue((matches['disclosure_fx_date'] <= matches['published']).all())
        self.assertFalse(matches.duplicated(['row', 'field']).any())
        pd.testing.assert_frame_equal(baseline[['Price', 'Market Cap', 'Forward Revenue', 'Forward EBIT']],
                                      candidate[['Price', 'Market Cap', 'Forward Revenue', 'Forward EBIT']])
        retained = baseline.index[~baseline.index.isin(valuations['row'])]
        for field in ('Enterprise Value', 'Net Debt', 'Forward EV/EBIT'):
            pd.testing.assert_series_equal(baseline.loc[retained, field], candidate.loc[retained, field])
        for field in disclosure_fx.CONVERSION_FIELDS:
            untouched = ~baseline.index.isin(matches.loc[matches['field'].eq(field), 'row'])
            pd.testing.assert_series_equal(baseline.loc[untouched, field], candidate.loc[untouched, field])
        dec4 = result['daily'].loc['2026-12-04']
        self.assertAlmostEqual(dec4['Revenue disclosure USD'] / 1e9, 433.421348618967, places=6)
        self.assertAlmostEqual(dec4['CapEx disclosure USD'] / 1e9, 61.000860840757, places=6)
        self.assertAlmostEqual(dec4['Enterprise Value disclosure USD'] / 1e9, 2850.595679442281, places=6)
        self.assertEqual(set(valuations.loc[valuations['archive_date'].eq('2026-12-04'), 'ticker']),
                         {'ASML', 'FANUY', 'HSAI', 'OMRNY'})
        tsm_index = raw.index[raw['Ticker'].eq('TSM') & raw['Date'].eq('2026-12-04')].item()
        self.assertEqual(baseline.at[tsm_index, 'CapEx'], candidate.at[tsm_index, 'CapEx'])

if __name__=='__main__':unittest.main(verbosity=2)
