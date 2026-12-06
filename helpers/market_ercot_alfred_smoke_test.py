"""Offline regressions for the market contribution, ERCOT and ALFRED audit fixes."""
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()

from analytics.market_ledger import _one_year_contributions, build_market_universe
from analytics.sector_dataframe import resolve_sector_dataframe
from archive.archive import build_yf_archive_snapshot, write_archive_snapshot
from automation.acquisition_metrics import source_diagnostics
from loaders import market_loader, grid_operations_api as grid, fred_vintage_api as vintage
from loaders.free_api_transport import SourceError, refresh_table
from loaders.market_freshness import merge_live_with_archive
from rendering.charts_market import return_contribution_chart


class MarketContributionTests(unittest.TestCase):
    def test_price_and_adjusted_returns_flow_from_quote_to_chart_and_archive(self):
        # Same closing price and share count; only A receives a dividend.
        raw = pd.DataFrame({'Close': 100., 'Adj Close': 100., 'High': 101., 'Low': 99.},
                           index=pd.bdate_range(end='2026-12-04', periods=252))
        dividend = raw.copy()
        dividend.iloc[:-1, dividend.columns.get_loc('Adj Close')] = 90.
        rows = []
        for symbol, history in [('A', dividend), ('B', raw)]:
            quote = Mock(info={'sharesOutstanding': 1, 'financialCurrency': 'USD'})
            quote.history.return_value = history
            with (patch.object(market_loader.yf, 'Ticker', return_value=quote),
                  patch.object(market_loader, 'extract_fundamental_fields', return_value={}),
                  patch.object(market_loader, 'normalize_financial_amounts',
                               return_value={'Financial Currency Status': 'USD'})):
                outcome = market_loader._fetch_company_attempt(symbol, symbol)
            self.assertIsNotNone(outcome['result'], outcome['error'])
            quote.history.assert_called_once_with(period='2y', auto_adjust=False)
            rows.append(outcome['result'])
        provider = pd.DataFrame(rows)
        sector = resolve_sector_dataframe({'yfinance': provider, 'edgar': {}})
        self.assertEqual(sector['1Y Price Return'].tolist(), [0., 0.])
        self.assertAlmostEqual(sector.loc[0, '1Y Return'], 1/9)
        frame, meta = _one_year_contributions(build_market_universe({'TEST': sector}))
        by_ticker = frame.set_index('Ticker')
        self.assertEqual(meta['coverage'], 1.)
        self.assertAlmostEqual(by_ticker.at['A', 'Start Weight'], .5)
        self.assertAlmostEqual(by_ticker.at['B', 'Start Weight'], .5)
        self.assertEqual(by_ticker.at['A', 'Price Return'], 0.)
        self.assertAlmostEqual(by_ticker.at['A', 'Adjusted Return'], 1/9)
        self.assertAlmostEqual(by_ticker.at['A', 'Contribution'], 1/18)
        chart = return_contribution_chart(frame, max_companies=1)
        self.assertIn('Dividend-adjusted return', chart.data[0].hovertemplate)
        self.assertIn('Estimated opening weight', chart.data[0].hovertemplate)
        self.assertAlmostEqual(sum(chart.data[0].x), 100/18)
        # The raw provider field must survive the archive allowlist and CSV write.
        snapshot = build_yf_archive_snapshot(provider, {'TEST': sector})
        self.assertEqual(snapshot['1Y Price Return'].tolist(), [0., 0.])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'test.csv'
            legacy = snapshot.drop(columns=['1Y Price Return']).assign(Date='2026-12-03')
            write_archive_snapshot(legacy, path, ['Date','Sector','Ticker'])
            write_archive_snapshot(snapshot.assign(Date='2026-12-04'), path, ['Date','Sector','Ticker'])
            persisted = pd.read_csv(path)
            self.assertTrue(persisted.loc[persisted.Date.eq('2026-12-03'), '1Y Price Return'].isna().all())
            self.assertEqual(persisted.loc[persisted.Date.eq('2026-12-04'), '1Y Price Return'].tolist(), [0., 0.])

    def test_different_price_returns_imply_equal_opening_caps(self):
        frame = pd.DataFrame({'Ticker': ['A','B'], 'Market Cap': [120., 80.],
                              '1Y Price Return': [.2, -.2], '1Y Return': [.3, -.1]})
        out, _ = _one_year_contributions(frame)
        self.assertTrue(np.allclose(out['Start Weight'], .5))
        self.assertAlmostEqual(out['Contribution'].sum(), .1)

    def test_legacy_and_insufficient_coverage_fail_closed(self):
        legacy = pd.DataFrame({'Ticker': ['A','B'], 'Market Cap': [100.,100.], '1Y Return': [.1,0.]})
        out, meta = _one_year_contributions(legacy)
        self.assertTrue(out.empty)
        self.assertEqual(meta['coverage'], 0.)
        out, meta = _one_year_contributions(legacy.assign(**{'1Y Price Return': [0.,np.nan]}))
        self.assertTrue(out.empty)
        self.assertEqual(meta['coverage'], .5)
        self.assertIn('Insufficient price', return_contribution_chart(out).layout.annotations[0].text)

    def test_price_return_fallback_must_match_market_date(self):
        cols = ['Ticker','Market Data Date','Price','1Y Price Return']
        fresh = pd.DataFrame([{'Ticker':'A','Market Data Date':'2026-12-04','Price':100.}])
        old = fresh.assign(**{'Market Data Date':'2026-12-03','1Y Price Return':.3})
        result = merge_live_with_archive(fresh, old, ['A'], required_columns=cols)
        self.assertTrue(pd.isna(result.iloc[0]['1Y Price Return']))
        result = merge_live_with_archive(fresh, old.assign(**{'Market Data Date':'2026-12-04'}),
                                         ['A'], required_columns=cols)
        self.assertEqual(result.iloc[0]['1Y Price Return'], .3)


class ErcotTests(unittest.TestCase):
    @staticmethod
    def payload(rows, pages):
        fields = ['operatingDay','hourEnding','DSTFlag', *grid.ERCOT_ZONES]
        return {'fields':[{'name': name} for name in fields], 'data':rows,
                '_meta':{'totalPages':pages}}

    @classmethod
    def row(cls, day, hour, dst=False):
        return [str(day), hour, dst, *([100.] * len(grid.ERCOT_ZONES))]

    def test_shrinking_page_count_does_not_skip_last_page(self):
        day = date(2026,12,4)
        client = Mock()
        client.get.side_effect = [self.payload([self.row(day, '01:00')], 3),
                                  self.payload([], 2),
                                  self.payload([self.row(day, '03:00')], 3)]
        out = grid.fetch_ercot_report(client, 'ercot_load', day, day)
        self.assertEqual([c.args[1]['page'] for c in client.get.call_args_list], [1,2,3])
        self.assertEqual(set(out.hourending), {'01:00','03:00'})
        self.assertTrue(any('totalPages changed' in e for e in out.attrs['errors']))
        self.assertTrue(any('unexpectedly empty page' in e for e in out.attrs['errors']))
        self.assertTrue(any('incomplete operating day' in e for e in out.attrs['errors']))

    def test_missing_date_remains_inside_retry_window(self):
        end = date(2026,12,4)
        old = pd.DataFrame({'operatingday':['2026-11-27','2026-11-29','2026-12-04']})
        with patch.object(grid, 'read_table', return_value=old):
            start, last = grid._window('ercot_load', end+timedelta(days=1))
        self.assertLessEqual(start, date(2026,11,28))
        self.assertEqual(last, end)
        self.assertEqual((last-start).days+1, 14)
        # EIA retains the existing two-day overlap behavior.
        with patch.object(grid, 'read_table', return_value=pd.DataFrame({'period':['2026-12-04']})):
            self.assertEqual(grid._window('eia930_region', end+timedelta(days=1)),
                             (date(2026,12,2), end))

    def test_complete_normal_and_dst_days_and_missing_zone(self):
        for day, expected in [(date(2026,3,8),23),(date(2026,11,1),25),(date(2026,12,4),24)]:
            with self.subTest(day=day):
                rows = [self.row(day, str(i)) for i in range(1, min(24,expected)+1)]
                if expected == 25:
                    rows.append(self.row(day,'2',True))
                client = Mock()
                client.get.return_value = self.payload(rows,1)
                out = grid.fetch_ercot_report(client,'ercot_load',day,day)
                self.assertEqual(out.attrs['errors'], [])
                self.assertEqual(len(out), expected*len(grid.ERCOT_ZONES))
                rows[0][-1] = None
                client.get.return_value = self.payload(rows,1)
                out = grid.fetch_ercot_report(client,'ercot_load',day,day)
                self.assertTrue(any(f'System Total {expected-1}/{expected}' in e for e in out.attrs['errors']))

    def test_partial_report_retains_previous_reading_and_logs_failure(self):
        day = date(2026,12,4)
        client = Mock()
        client.get.return_value = self.payload([self.row(day,'01:00')],1)
        with tempfile.TemporaryDirectory() as tmp:
            keys = ['operatingday','hourending','dstflag','series','unit']
            previous = {'operatingday':str(day),'hourending':'02:00','dstflag':'False',
                        'series':'System Total','unit':'MW','value':123.}
            pd.DataFrame([previous]).to_csv(Path(tmp)/'ercot_load.csv',index=False)
            data, report = refresh_table('ercot_load',lambda: grid.fetch_ercot_report(client,'ercot_load',day,day),
                                         keys,live=True,root=tmp,persist=False)
            self.assertEqual(report['source_mode'],'partial_refresh')
            self.assertEqual(float(data.loc[data.hourending.eq('02:00'),'value'].iloc[0]),123.)
            self.assertEqual(report['retained_rows'],1)


class AlfredDiagnosticsTests(unittest.TestCase):
    def test_partial_series_report_reaches_journal(self):
        day = date(2026,12,4)
        initial = pd.DataFrame({'series_id':['CPIAUCSL']*2,'observation_date':['2026-09-01','2026-10-01'],
                                'initial_release_date':['2026-10-15','2026-11-15'],
                                'initial_value':[100.,101.],'comparison_as_of':[str(day)]*2})
        comparison = pd.DataFrame({'observation_date':['2026-09-01'],'current_value':[102.]})
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(vintage,'VINTAGE_SERIES',('CPIAUCSL',)),
              patch.object(vintage,'fetch_initial_vintages',return_value=initial),
              patch.object(vintage,'_fetch_comparison_vintage',return_value=comparison)):
            frame, report = vintage.refresh_vintage_comparison(live=True,as_of=day,root=tmp,persist=False)
        self.assertEqual(len(frame),1)
        self.assertEqual(report['source_mode'],'partial_refresh')
        bundle = SimpleNamespace(reports={'fred':{'initial_vintage_comparison':report}})
        self.assertEqual(source_diagnostics(bundle)['structured_source_failures'],[
            {'dataset':'fred_initial_vintages','outcome':'partial_refresh',
             'errors':['CPIAUCSL: 1 initial releases lack a comparison value'],'retained_rows':0}])

    def test_total_failure_and_successful_report(self):
        day = date(2026,12,4)
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(vintage,'VINTAGE_SERIES',('CPIAUCSL','PAYEMS')),
              patch.object(vintage,'fetch_initial_vintages',side_effect=SourceError('ALFRED: incomplete vintage response'))):
            _, report = vintage.refresh_vintage_comparison(live=True,as_of=day,root=tmp,persist=False)
        bundle = SimpleNamespace(reports={'fred':{'initial_vintage_comparison':report}})
        error = source_diagnostics(bundle)['structured_source_failures'][0]['errors'][0]
        self.assertIn('CPIAUCSL:',error)
        self.assertIn('PAYEMS:',error)
        bundle.reports['fred']['initial_vintage_comparison'] = {'source_mode':'live_refresh','errors':[]}
        self.assertEqual(source_diagnostics(bundle)['structured_source_failures'],[])


if __name__ == '__main__':
    unittest.main(verbosity=2)
