"""Production generation contract; optional replay of actual EIA response ZIP."""
from datetime import date
from io import BytesIO
from pathlib import Path
import json
import os
import sys
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
from loaders import eia_generation as g, energy_market_loader as e
from loaders.acquisition_scope import acquisition_scope

CAPTURE = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and sys.argv[1].endswith('.zip') else None
TODAY = date(2026, 12, 4)


def records(periods):
    values = {'COW': 10, 'NG': 30, 'NUC': 20, 'HYC': 5, 'TSN': 4, 'OTH': -1, 'AOR': 12, 'SUN': 2}
    return [{'period': period, 'location': 'US', 'sectorid': '99', 'fueltypeid': code,
             'generation': str(value * (12 if len(period) == 4 else 1)),
             'generation-units': 'thousand megawatthours'}
            for period in periods for code, value in values.items()]


def normalized(freq, start, end):
    return g.normalize_generation(records([str(p) for p in pd.period_range(start, end, freq='M' if freq == 'monthly' else 'Y')]),
                                  frequency=freq, start=start, end=end)


def response(rows, total=None):
    result = Mock(status_code=200)
    result.json.return_value = {'response': {'total': str(len(rows) if total is None else total), 'data': rows}}
    return result


class GenerationTests(unittest.TestCase):
    def test_fuel_mapping_and_units(self):
        f = normalized('monthly', '2026-01', '2026-01').set_index('Source')
        self.assertEqual(f.loc[g.RESIDUAL, g.VALUE], 10)
        self.assertEqual(f.loc['Solar', g.VALUE], 4)
        self.assertEqual(f.loc['Other', g.VALUE], -1)
        self.assertEqual(f.loc['Coal', g.VALUE], 10)
        self.assertEqual(set(f.index), g.SOURCES)
        self.assertTrue(f.Date.eq(pd.Timestamp('2026-01-01')).all())
        annual = normalized('annual', '2025', '2025')
        self.assertTrue(annual.Date.eq(pd.Timestamp('2025-12-31')).all())

    def test_invalid_data_rejected(self):
        base = records(['2026-01', '2026-02'])
        for rows in (base[:-1], base + [base[0]], [dict(r, location='CA') for r in base],
                     [dict(r, **{'generation-units': 'MWh'}) for r in base],
                     [dict(r, generation=None) for r in base],
                     records(['2026-01', '2026-03']), records(['2026-02']),
                     [dict(r, fueltypeid='unrecognized') for r in base], records(['2026-01', '2026-13'])):
            with self.subTest(rows=rows[:1]), self.assertRaises(ValueError):
                g.normalize_generation(rows, frequency='monthly', start='2026-01', end='2026-03')

    def test_pagination_and_shared_request(self):
        rows = records(['2026-01', '2026-02'])
        with patch.dict(os.environ, {'EIA_API_KEY': 'fake-secret'}), patch.object(g.requests, 'get', side_effect=[response(rows[:8], 16), response(rows[8:], 16)]) as get:
            result = g._fetch_generation('monthly', '2026-01', '2026-02')
        self.assertEqual(len(result), 14)
        self.assertEqual(get.call_count, 2)
        self.assertEqual([dict(call.kwargs['params'])['offset'] for call in get.call_args_list], [0, 8])
        self.assertTrue(all(call.args[0] == g.GENERATION_URL for call in get.call_args_list))
        params = get.call_args_list[0].kwargs['params']
        self.assertEqual({value for name, value in params if name == 'facets[fueltypeid][]'}, set(g.CODES))
        self.assertIn(('sort[1][column]', 'fueltypeid'), params)

    def test_bad_pagination_and_safe_error(self):
        rows = records(['2026-01'])
        bad = Mock(); bad.raise_for_status.side_effect = RuntimeError('private-test-credential')
        for pages, message in (([response(rows, 9), response([], 9)], 'pagination incomplete'),
                               ([response(rows, 9), response(rows, 10)], 'count changed'),
                               ([bad], 'API request failed')):
            with self.subTest(message=message), patch.dict(os.environ, {'EIA_API_KEY': 'private-test-credential'}), patch.object(g.requests, 'get', side_effect=pages):
                with self.assertRaisesRegex((ValueError, RuntimeError), message) as ctx:
                    g._fetch_generation('monthly', '2026-01', '2026-02')
                self.assertNotIn('private-test-credential', str(ctx.exception))

    def test_window_and_history_preservation(self):
        old = pd.concat([normalized('annual', '2016', '2023'), normalized('monthly', '2024-01', '2026-08')], ignore_index=True)
        windows = g.revision_windows(old, today=TODAY)
        self.assertEqual(windows, {'monthly': ('2024-01', '2026-12'), 'annual': ('2024', '2025')})
        repaired = g.merge_generation(old, normalized('monthly', '2024-01', '2026-09'), normalized('annual', '2024', '2025'), today=TODAY)
        self.assertEqual(len(repaired), 301)
        self.assertEqual(len(repaired.merge(old, on=g.KEYS+[g.VALUE])), len(old))
        self.assertEqual(g.revision_windows(pd.DataFrame(), today=TODAY)['annual'], ('2016', '2025'))
        self.assertEqual(g.revision_windows(old, today=date(2028, 1, 5))['monthly'][0], '2026-01')
        gap = old.loc[~old.Date.eq(pd.Timestamp('2018-12-31'))]
        self.assertEqual(g.revision_windows(gap, today=TODAY)['annual'][0], '2018')

    def test_merge_rejects_stale_gaps_and_inconsistent_annual(self):
        old = pd.concat([normalized('annual', '2016', '2023'), normalized('monthly', '2024-01', '2026-09')], ignore_index=True)
        month = normalized('monthly', '2024-01', '2026-09')
        annual = normalized('annual', '2024', '2025')
        with self.assertRaisesRegex(ValueError, 'older than retained'):
            g.merge_generation(old, month[month.Date.lt(month.Date.max())], annual, today=TODAY)
        with self.assertRaisesRegex(ValueError, 'gap in merged annual'):
            g.merge_generation(old, month, annual[annual.Date.dt.year.eq(2025)], today=TODAY)
        broken = annual.copy(); broken.loc[broken.Source.eq('Coal'), g.VALUE] += 99
        with self.assertRaisesRegex(ValueError, 'annual and monthly observations inconsistent'):
            g.merge_generation(old, month, broken, today=TODAY)

    def test_one_call_per_frequency_and_failure_not_retried(self):
        old = pd.concat([normalized('annual', '2016', '2023'), normalized('monthly', '2024-01', '2026-08')], ignore_index=True)
        month = normalized('monthly', '2024-01', '2026-09'); annual = normalized('annual', '2024', '2025')
        with acquisition_scope(), patch.object(g, '_fetch_generation', side_effect=[month, annual]) as fetch:
            first = g.fetch_generation(old, today=TODAY)
            second = g.fetch_generation(old, today=TODAY)
            pd.testing.assert_frame_equal(first, second)
            self.assertEqual(fetch.call_count, 2)
        with acquisition_scope(), patch.object(g, '_fetch_generation', side_effect=[ValueError('EIA generation schema incomplete'), annual]) as fetch:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, 'monthly: EIA generation schema incomplete'):
                    g.fetch_generation(old, today=TODAY)
            self.assertEqual(fetch.call_count, 2)

    def test_refresh_writes_only_valid_reconciled_candidate(self):
        old = pd.concat([normalized('annual', '2016', '2023'), normalized('monthly', '2024-01', '2026-08')], ignore_index=True)
        candidate = pd.concat([normalized('annual', '2016', '2025'), normalized('monthly', '2024-01', '2026-09')], ignore_index=True)
        for result in (candidate, RuntimeError('bad generation')):
            with patch.object(e, 'REFRESH_SCOPES', {'all': {'generation_history'}}), patch.object(e, '_load_local', return_value={'generation_history':old}), patch.object(e, 'fetch_generation', side_effect=[result]) as fetch, patch.object(e, '_write') as write, patch.object(e, '_get') as download, patch.object(e, 'market_date', return_value=TODAY):
                frames, errors, refreshed, urls = e._refresh()
            fetch.assert_called_once(); download.assert_not_called()
            self.assertEqual(urls['generation_history'], g.GENERATION_URL)
            if isinstance(result, Exception):
                self.assertTrue(errors); self.assertFalse(refreshed); write.assert_not_called()
                pd.testing.assert_frame_equal(frames['generation_history'], old)
            else:
                self.assertFalse(errors); self.assertEqual(refreshed,['generation_history']); write.assert_called_once()

    def test_generator_workbook_remains_one_shared_source(self):
        fields = {'Entity ID': 1, 'Entity Name': 'Example', 'Plant ID': 10, 'Plant Name': 'Plant',
                  'Plant State': 'WA', 'Generator ID': 'NA', 'Technology': 'Batteries',
                  'Nameplate Capacity (MW)': 2.0, 'Net Summer Capacity (MW)': 2.0,
                  'Net Winter Capacity (MW)': 2.0, 'Nameplate Energy Capacity (MWh)': 8.0,
                  'Latitude': 47.0, 'Longitude': -122.0, 'Status': '(OP) Operating',
                  'Planned Retirement Month': 12, 'Planned Retirement Year': 2030}
        operating = pd.DataFrame([fields])
        planned = pd.DataFrame([{**fields, 'Generator ID': '01', 'Planned Operation Month': 3,
                                'Planned Operation Year': 2027, 'Status': '(V) Under construction'}])
        workbook = BytesIO()
        with pd.ExcelWriter(workbook, engine='openpyxl') as writer:
            operating.to_excel(writer, sheet_name='Operating', startrow=2, index=False)
            planned.to_excel(writer, sheet_name='Planned', startrow=2, index=False)
        url = 'https://example.test/generators.xlsx'
        with (
            patch.object(e, 'REFRESH_SCOPES', {'all': {'generators'}}),
            patch.object(e, '_load_local', return_value={}),
            patch.object(e, 'repository_writes_enabled', return_value=False),
            patch.object(e, '_latest_generator_url', return_value=url),
            patch.object(e, '_get', return_value=workbook.getvalue()) as download,
        ):
            result, errors, refreshed, _ = e._refresh()
        download.assert_called_once_with(url)
        self.assertFalse(errors)
        self.assertIn('operating_generators', refreshed)
        self.assertEqual(result['capacity_snapshot']['Storage Energy MWh'].iloc[0], 8.0)
        self.assertEqual(set(result['generator_pipeline']['Pipeline Type']), {'Addition', 'Retirement'})
        self.assertEqual(len(result['operating_generators']), 1)
        self.assertEqual(result['operating_generators']['Generator ID'].tolist(), ['NA'])
        self.assertEqual(set(result['generator_pipeline']['Generator ID']), {'NA', '01'})

    @unittest.skipUnless(CAPTURE, 'supply actual EIA capture ZIP to replay')
    def test_actual_capture_exact_reconciliation(self):
        with ZipFile(CAPTURE) as z:
            payloads = {freq: json.loads(z.read(f'eia-generation-{freq}.json')) for freq in ('monthly','annual')}
        raw = pd.read_csv(e.PATHS['generation_history'], parse_dates=['Date'])
        with patch.object(e, 'market_date', return_value=TODAY):
            old = e._valid_generation_history(raw)
        # First verify every valid observation in the original release directly.
        for frequency, start, end in (('monthly','2024-01','2026-12'), ('annual','2016','2025')):
            records = [r for r in payloads[frequency]['data'] if r['fueltypeid'] in g.CODES]
            exact = g.normalize_generation(records, frequency=frequency, start=start, end=end)
            prior = old.loc[old['Period Type'].eq(frequency.title())].merge(exact,on=g.KEYS,suffixes=('_old','_new'))
            self.assertTrue(prior[g.VALUE+'_old'].eq(prior[g.VALUE+'_new']).all())
            self.assertEqual(len(prior), 231 if frequency=='monthly' else 56)
        # Replay the real production request, including its narrower revision windows.
        def captured_get(url, *, params, timeout):
            query = dict(params); codes = {v for k,v in params if k=='facets[fueltypeid][]'}
            rows = [r for r in payloads[query['frequency']]['data'] if r['fueltypeid'] in codes and query['start'] <= r['period'] <= query['end']]
            return response(rows)
        with patch.dict(os.environ, {'EIA_API_KEY': 'test-key'}), patch.object(g.requests,'get',side_effect=captured_get) as get:
            merged = g.fetch_generation(old, today=TODAY)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(len(merged), 301)
        self.assertEqual(len(merged.merge(old,on=g.KEYS+[g.VALUE])), 287)
        coal = merged.loc[merged['Period Type'].eq('Annual') & merged.Source.eq('Coal')].set_index('Date')[g.VALUE]
        self.assertEqual(coal.loc['2024-12-31'], 652156)
        self.assertEqual(coal.loc['2025-12-31'], 734928)
        self.assertNotIn(pd.Timestamp('2026-12-31'), coal.index)


if __name__ == '__main__':
    unittest.main(verbosity=2)
