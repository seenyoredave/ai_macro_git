"""Replay actual captured WSIB and CalPERS releases without modifying production.

Usage: python helpers/pension_source_replay_test.py /path/to/AI_Macro_gamma_capture_*.zip
Tests of format variation deliberately modify captured documents, never financial observations.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import patch
from zipfile import ZipFile
import hashlib
import importlib.util
import json
import re
import ssl
import sys
import tempfile
import types
import unittest

import pandas as pd
from bs4 import BeautifulSoup
from pypdf import PdfReader, PdfWriter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from analytics import private_capital as analytics
from loaders import private_capital_loader as pension
from rendering.charts_finance import private_capital_ledger_chart, private_capital_realization_map

CAPTURE = None


class Response(BytesIO):
    def __init__(self, body, url):
        super().__init__(body)
        self.url = url

    def geturl(self):
        return self.url


class PensionReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.releases = {}
        cls.failures = {}
        cls.retained = {}
        cls.local_text = {}
        with ZipFile(CAPTURE) as z:
            index = json.loads(z.read('capture_index.json'))
            for row in index['records']:
                if row['group'] not in {'calpers', 'wsib'}:
                    continue
                if row.get('ok'):
                    body = z.read(row['path'])
                    if hashlib.sha256(body).hexdigest() != row['sha256']:
                        raise ValueError('Captured pension response hash mismatch')
                    cls.releases[row['url']] = (body, row['final_url'])
                else:
                    cls.failures[row['url']] = row
            for row in index['local']:
                if row['path'].startswith('data/private_capital/'):
                    body = z.read('local/' + row['path'])
                    if hashlib.sha256(body).hexdigest() != row['sha256']:
                        raise ValueError('Captured retained pension data hash mismatch')
                    cls.retained[Path(row['path']).name] = body
            for name in ('ir123125', 'ir033126', 'ir063026'):
                cls.local_text[name] = z.read(f'extracted/wsib/{name}.txt').decode('utf-8')
        cls.wsib = {}
        for day, name, expected in [(date(2025,12,31),'ir123125', (205,471)), (date(2026,3,31),'ir033126',(209,476)), (date(2026,6,30),'ir063026',(215,481))]:
            url = next(url for url in cls.releases if url.endswith(name+'.pdf'))
            frame = pension.parse_report(cls.releases[url][0], as_of=day)
            if (len(frame), frame.attrs['reported_holding_rows']) != expected:
                raise AssertionError(f'Unexpected ledger coverage for {day}')
            cls.wsib[day] = (url,name,frame)
        cls.calpers_html = cls.releases[pension.CALPERS_PRINT_URL][0].decode('utf-8')
        cls.calpers_date, cls.calpers = pension.parse_calpers(cls.calpers_html)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.calls = []
        for attr, name in {'CSV_PATH':'wsib_fund_performance.csv','METADATA_PATH':'wsib_metadata.json','CALPERS_CSV_PATH':'calpers_fund_performance.csv','CALPERS_METADATA_PATH':'calpers_metadata.json'}.items():
            path = self.root / name
            path.write_bytes(self.retained[name])
            self.stack.enter_context(patch.object(pension, attr, path))
        for attr,name in {'WSIB_DATA_PATH':'wsib_fund_performance.csv','WSIB_METADATA_PATH':'wsib_metadata.json','CALPERS_DATA_PATH':'calpers_fund_performance.csv','CALPERS_METADATA_PATH':'calpers_metadata.json','DATA_PATH':'fund_performance.csv','METADATA_PATH':'metadata.json'}.items():
            path = self.root / name
            if not path.exists():
                path.write_bytes(self.retained[name])
            self.stack.enter_context(patch.object(analytics, attr, path))
        self.stack.enter_context(patch.object(pension, 'repository_writes_enabled', return_value=True))
        self.stack.enter_context(patch.object(pension, 'urlopen', side_effect=self.response))

    def response(self, request, **kwargs):
        url = request.full_url
        self.calls.append(url)
        if url in self.releases:
            body, final_url = self.releases[url]
            return Response(body, final_url)
        failure = self.failures.get(url, {})
        if failure.get('status'):
            raise HTTPError(url, failure['status'], 'captured HTTP failure', {}, None)
        if 'CERTIFICATE_VERIFY_FAILED' in failure.get('error', ''):
            raise URLError(ssl.SSLCertVerificationError('captured certificate verification failure'))
        raise URLError('Response not captured: ' + url)

    def refresh(self):
        return pension.refresh_private_capital(force_refresh=True, allow_live=True)

    def snapshot(self):
        return {p.name:p.read_bytes() for p in self.root.iterdir() if p.is_file()}

    def test_01_actual_ledgers_and_retained_history(self):
        for day,(url,name,frame) in self.wsib.items():
            print(day, len(frame), frame.attrs['reported_holding_rows'], frame.attrs['portfolio_control_differences'])
            self.assertTrue(all(abs(v) <= (frame.attrs['reported_holding_rows']+1)/2 for v in frame.attrs['portfolio_control_differences'].values()))
        old = pd.read_csv(BytesIO(self.retained['wsib_fund_performance.csv']))
        pd.testing.assert_frame_equal(old,self.wsib[date(2026,3,31)][2],check_dtype=False)
        latest = self.wsib[date(2026,6,30)][2]
        self.assertEqual(int(latest.NAV.lt(0).sum()),2)
        self.assertEqual(float(latest.loc[latest.Fund.eq('TowerBrook Investors VII, L.P.'),'NAV'].iloc[0]),-446735)
        self.assertEqual(self.wsib[date(2025,12,31)][2].attrs['censored_irr'],{'TPG Partners X, L.P.': '> 100%'})

    def test_02_owner_pdf_library_extraction(self):
        for day,(_,name,frame) in self.wsib.items():
            pages = re.split(r'^--- PAGE \d+ ---\s*$',self.local_text[name],flags=re.M)[2:]
            pd.testing.assert_frame_equal(pension._wsib_table_pages(pages,as_of=day),frame)

    def test_03_renamed_report_discovered_from_publisher_section(self):
        html = self.releases[pension.INDEX_URL][0].decode('utf-8')
        day,url = pension.latest_report(html,today=date(2026,12,4))
        self.assertEqual(day,date(2026,6,30))
        changed = html.replace('/docs/reports/quarterly/ir063026.pdf','/reports/private-equity-q2-2026.pdf')
        self.assertEqual(pension.latest_report(changed,today=date(2026,12,4)),(day,'https://www.sib.wa.gov/reports/private-equity-q2-2026.pdf'))
        with self.assertRaisesRegex(ValueError,'conflicts'):
            pension.latest_report(html.replace('ir063026.pdf','ir093026.pdf'),today=date(2026,12,4))

    def test_04_report_cover_and_page_count_not_fixed(self):
        day = date(2026,6,30)
        url,_,frame = self.wsib[day]
        reader = PdfReader(BytesIO(self.releases[url][0]))
        writer = PdfWriter()
        writer.add_blank_page(width=792,height=612)
        for page in reader.pages[1:]:
            writer.add_page(page)
        writer.add_page(reader.pages[0])
        output = BytesIO()
        writer.write(output)
        pd.testing.assert_frame_equal(pension.parse_report(output.getvalue(),as_of=day),frame)

    def test_05_omitted_holdings_and_wrong_dates_fail(self):
        day = date(2026,6,30)
        url,_,frame = self.wsib[day]
        reader = PdfReader(BytesIO(self.releases[url][0]))
        pages = [p.extract_text(extraction_mode='layout',layout_mode_space_vertically=False) for p in reader.pages[1:]]
        changed = ['\n'.join(' '.join(line.split()) for line in p.splitlines()) for p in pages]
        pd.testing.assert_frame_equal(pension._wsib_table_pages(changed,as_of=day),frame)
        changed[0] = '\n'.join(line for line in changed[0].splitlines() if 'Advent International GPE VII-B, L.P.' not in line)
        with self.assertRaisesRegex(ValueError,'portfolio controls'):
            pension._wsib_table_pages(changed,as_of=day)
        with self.assertRaises(ValueError):
            pension._wsib_table_pages(pages,as_of=date(2026,3,31))

    def test_06_calpers_actual_table_reordered_and_reworded(self):
        self.assertEqual(self.calpers_date,date(2026,3,31))
        self.assertEqual(len(self.calpers),414)
        soup = BeautifulSoup(self.calpers_html,'html.parser')
        for row in soup.find('table').find_all('tr'):
            cells = row.find_all(['th','td'],recursive=False)
            if len(cells)==8:
                cash = cells[3].extract()
                row.append(cash)
                if cash.get_text(' ',strip=True)=='Cash In':
                    cash.string='Paid-in capital'
        html = str(soup).replace('The table below reflects the performance of all active PE partnership investments','Reported performance of active private equity partnerships')
        day,frame = pension.parse_calpers(html)
        self.assertEqual(day,self.calpers_date)
        pd.testing.assert_frame_equal(frame,self.calpers)
        with self.assertRaisesRegex(ValueError,'date was not uniquely identified'):
            pension.parse_calpers(html.replace('active private equity partnerships','unidentified investments'))

    def test_07_actual_refresh_unchanged_reports_not_reparsed(self):
        # The normal CalPERS URL failed under both verified trust stores in the original capture.
        with self.assertRaises(URLError):
            pension._fetch(pension.CALPERS_URL)
        report = self.refresh()
        self.assertEqual(report['source'],'WSIB')
        self.assertEqual(report['source_mode'],'live_refresh')
        self.assertEqual(report['providers']['WSIB']['rows'],215)
        self.assertEqual(report['providers']['CalPERS']['rows'],414)
        self.assertFalse(report['provider_warnings'])
        before = self.snapshot()
        self.calls.clear()
        with patch.object(pension,'parse_report',side_effect=AssertionError('unchanged PDF parsed')),patch.object(pension,'parse_calpers',side_effect=AssertionError('unchanged HTML parsed')):
            report = self.refresh()
        self.assertEqual(report['source_mode'],'checked_current')
        self.assertEqual(self.calls,[pension.INDEX_URL,self.wsib[date(2026,6,30)][0],pension.CALPERS_PRINT_URL])
        self.assertEqual(before,self.snapshot())
        self.assertEqual(json.loads(pension.CALPERS_METADATA_PATH.read_text())['source_url'],pension.CALPERS_PRINT_URL)

    def test_08_corrupt_retained_cache_is_revalidated(self):
        self.refresh()
        before = pension.CSV_PATH.read_bytes()
        data = pd.read_csv(pension.CSV_PATH)
        data.loc[0,'NAV'] += 1
        data.to_csv(pension.CSV_PATH,index=False)
        report = self.refresh()
        self.assertEqual(report['providers']['WSIB']['status'],'updated')
        self.assertEqual(pension.CSV_PATH.read_bytes(),before)

    def test_09_provider_outage_keeps_valid_state(self):
        self.refresh()
        before = self.snapshot()
        with patch.object(pension,'urlopen',side_effect=URLError('test transport failure')):
            report = self.refresh()
        self.assertEqual(report['source_mode'],'retained_fallback')
        self.assertEqual(before,self.snapshot())
        with patch.object(pension,'urlopen',side_effect=lambda request,**kw: self.response(request,**kw) if 'sib.wa.gov' in request.full_url else (_ for _ in ()).throw(HTTPError(request.full_url,403,'Forbidden',{},None))):
            report = self.refresh()
        self.assertEqual(report['providers']['CalPERS']['status'],'blocked')
        self.assertEqual(report['providers']['WSIB']['status'],'checked_current')
        self.assertEqual(before,self.snapshot())

    def test_10_negative_values_visible_and_correct(self):
        self.refresh()
        funds = analytics.load_private_capital_funds()
        chart = private_capital_realization_map(funds)
        self.assertLess(chart.layout.yaxis.range[0],float(funds.TVPI.min()))
        ledger = private_capital_ledger_chart({'dpi':1.2,'rvpi':-0.3})
        self.assertLess(ledger.layout.xaxis.range[0],-0.3)
        self.assertAlmostEqual(float(funds.loc[funds.Fund.eq('TowerBrook Investors VII, L.P.'),'RVPI'].iloc[0]), -446735/5163652)

    def test_11_reader_does_not_acquire(self):
        before = self.snapshot()
        with patch.object(pension,'repository_writes_enabled',return_value=False),patch.object(pension,'urlopen',side_effect=AssertionError('Reader acquired')):
            report = self.refresh()
        self.assertEqual(report['source_mode'],'retained')
        self.assertEqual(before,self.snapshot())

    def test_12_finance_refresh_uses_same_pension_entry_point(self):
        # The actual pension adapter and captured responses are exercised. Other
        # Finance providers are isolated so this test cannot make network calls.
        from automation import refresh_graph as graph
        from loaders import pe_industry_pipeline as industry
        other = {name:types.ModuleType(name) for name in ('loaders.pe_us_liquidity_retained','loaders.pe_us_returns_retained','config.market_clock')}
        other['loaders.pe_us_liquidity_retained'].PRODUCTION = self.root
        other['loaders.pe_us_liquidity_retained'].refresh = lambda **kw: []
        other['loaders.pe_us_returns_retained'].refresh = lambda **kw: {'source':'isolated_test','status':'unchanged'}
        other['config.market_clock'].utc_now = lambda: datetime.now(timezone.utc)
        spec = importlib.util.spec_from_file_location('finance_pension_replay', ROOT/'loaders/finance_domain_refresh.py')
        finance = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,other):
            spec.loader.exec_module(finance)
        with patch.object(finance,'repository_writes_enabled',return_value=True),patch.object(industry,'refresh_source',side_effect=lambda name,path:{'source':name,'status':'unchanged'}),patch.object(finance,'load_refresh_graph_state',side_effect=lambda:graph.load_refresh_graph_state(self.root/'graph.json')),patch.object(finance,'save_refresh_graph_state',side_effect=lambda state:graph.save_refresh_graph_state(state,path=self.root/'graph.json')):
            result = finance.refresh_finance_pe_sources()
        self.assertEqual(result['private_capital']['providers']['WSIB']['rows'],215)
        self.assertEqual(result['private_capital']['providers']['CalPERS']['rows'],414)
        self.assertFalse(result['errors'])
        self.assertIn('last_retrieval_at_utc',graph.load_refresh_graph_state(self.root/'graph.json')['nodes']['private_capital'])


if __name__ == '__main__':
    if len(sys.argv)!=2:
        raise SystemExit(__doc__)
    CAPTURE = Path(sys.argv.pop())
    unittest.main(verbosity=2)
