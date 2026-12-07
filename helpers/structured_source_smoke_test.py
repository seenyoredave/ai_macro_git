"""Offline regressions for structured provider contracts and archive integration."""

from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile
import os
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from helpers.streamlit_runtime_stub import install_streamlit_stub

install_streamlit_stub()

from analytics.dashboard_context import DashboardContext
from automation.acquisition_metrics import source_diagnostics
from loaders import (
    adoption_loader as adoption,
    edgar_archive,
    edinet_api as edinet,
    fred_vintage_api as vintage,
    free_api_transport as transport,
    grid_operations_api as grid,
    market_currency as fx,
    market_valuation_loader as valuation,
    official_series_refresh as official,
    water_observations_api as water,
)
from loaders.acquisition_scope import acquisition_scope

DAY = date(2026, 12, 5)
PERIOD = date(2026, 3, 31)


class ShillerCapeTests(unittest.TestCase):
    def test_refresh_saves_published_month_and_preserves_reader_and_fallback_behavior(self):
        dates = pd.period_range('1900-01', '2027-01', freq='M')
        rows = [[p.year + p.month / 100, 99.0, 19.5] for p in dates]
        rows[-4][2] = 40.0  # October is 2026.1 when Excel stores the date as a number.
        rows[-2][2] = 38.33
        rows[-1][2] = 90.0  # Future workbook data is ignored.
        headers = [['Publisher data', None, None]] * 6 + [[None, 'Date', 'CAPE'], ['Date', 'TR CAPE', 'CAPE']]
        sheet = pd.DataFrame(headers + rows)
        workbook = BytesIO()
        with pd.ExcelWriter(workbook, engine='openpyxl') as writer:
            sheet.to_excel(writer, sheet_name='Data', header=False, index=False)
        page = b'<a href="https://img1.wsimg.com/data/ie_data.xls?ver=42">Download</a>'
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'market_valuation_context.csv'
            pd.DataFrame([{'Value': 42.39, 'As Of Date': '2026-08-07', 'Source': 'Multpl'}]).to_csv(target, index=False)
            with patch.dict(os.environ, {'AI_MACRO_MODE': 'public'}), patch.object(valuation, 'request_bytes') as request:
                self.assertEqual(valuation.refresh_market_valuation_context(path=target, as_of=DAY)['source_mode'], 'retained')
                request.assert_not_called()

            with (
                patch.dict(os.environ, {'AI_MACRO_MODE': 'automation'}),
                patch.object(valuation, 'request_bytes', side_effect=[page, workbook.getvalue(), valuation.SourceError('Shiller CAPE: HTTP 503')]) as request,
            ):
                self.assertEqual(valuation.refresh_market_valuation_context(path=target, as_of=DAY)['source_mode'], 'live_refresh')
                self.assertEqual(valuation.load_market_valuation_context(target)['as_of_date'], '2026-12-01')
                self.assertAlmostEqual(valuation.load_market_valuation_context(target)['cape'], 38.33)
                self.assertEqual(valuation.load_market_valuation_context(target)['historical_peak_date'], '2026-10-01')
                self.assertEqual(request.call_args.args[1], 'https://img1.wsimg.com/data/ie_data.xls?ver=42')
                self.assertEqual(valuation.refresh_market_valuation_context(path=target, as_of=DAY)['source_mode'], 'retained_current')
                self.assertEqual(request.call_count, 2)
                saved = target.read_bytes()
                report = valuation.refresh_market_valuation_context(path=target, as_of=date(2027, 1, 5))
                self.assertEqual(report['source_mode'], 'retained_fallback')
                self.assertEqual(report['error'], 'Shiller CAPE: HTTP 503')
                self.assertEqual(target.read_bytes(), saved)


def edinet_zip():
    data='''<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:j="http://example.com/jppfs" xmlns:iso4217="http://www.xbrl.org/2003/iso4217" xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
    <context id="CurrentYearDuration"><entity><identifier scheme="EDINET">E01946</identifier></entity><period><startDate>2025-04-01</startDate><endDate>2026-03-31</endDate></period></context>
    <context id="Prior1YearDuration"><entity><identifier scheme="EDINET">E01946</identifier></entity><period><startDate>2024-04-01</startDate><endDate>2025-03-31</endDate></period></context>
    <context id="Segment"><entity><identifier scheme="EDINET">E01946</identifier><segment><xbrldi:explicitMember dimension="j:BusinessAxis">j:RoboticsMember</xbrldi:explicitMember></segment></entity><period><startDate>2025-04-01</startDate><endDate>2026-03-31</endDate></period></context>
    <unit id="JPY"><measure>iso4217:JPY</measure></unit><unit id="USD"><measure>iso4217:USD</measure></unit>
    <j:NetSales contextRef="CurrentYearDuration" unitRef="JPY">1000</j:NetSales><j:NetSales contextRef="Prior1YearDuration" unitRef="JPY">800</j:NetSales><j:NetSales contextRef="Segment" unitRef="JPY">123</j:NetSales>
    <j:Revenue contextRef="CurrentYearDuration" unitRef="USD">20</j:Revenue>
    <j:PurchaseOfPropertyPlantAndEquipmentInvCF contextRef="CurrentYearDuration" unitRef="JPY">-200</j:PurchaseOfPropertyPlantAndEquipmentInvCF><j:PurchaseOfPropertyPlantAndEquipmentInvCF contextRef="Prior1YearDuration" unitRef="JPY">-100</j:PurchaseOfPropertyPlantAndEquipmentInvCF>
    </xbrl>'''
    b=BytesIO()
    with ZipFile(b,'w') as z:z.writestr('XBRL/PublicDoc/fixture.xbrl',data)
    return b.getvalue()

class StructuredSourceTests(unittest.TestCase):
    def test_missing_row_preserved(self):
        a=pd.DataFrame([{'id':'a','value':1.,'label':'A'},{'id':'b','value':2.,'label':'B'}]);b=pd.DataFrame([{'id':'a','value':3.,'label':None}])
        out=transport.merge_observations(a,b,['id']).set_index('id');self.assertEqual(out.loc['a','label'],'A');self.assertEqual(out.loc['b','value'],2);self.assertEqual(out.loc['a','value'],3)
    def test_observation_comparison_does_not_downcast_or_reset_timestamp(self):
        import warnings
        old = pd.DataFrame([{'id':'a','value':1,'flag':True,'empty':None,'retrieved_at':'original'},
                            {'id':'b','value':2,'flag':False,'empty':None,'retrieved_at':'original'}], dtype=object)
        new = old.copy(); new['retrieved_at'] = 'new'; new.loc[1,'value'] = 3
        with warnings.catch_warnings():
            warnings.simplefilter('error', FutureWarning)
            result = transport.merge_observations(old, new, ['id']).set_index('id')
        self.assertEqual(result.loc['a','retrieved_at'],'original')
        self.assertEqual(result.loc['b','retrieved_at'],'new')
        self.assertEqual(result.loc['b','value'],3)

    def test_conflicting_identity_rejected(self):
        with self.assertRaises(transport.SourceError):transport.merge_observations(pd.DataFrame(),pd.DataFrame([{'id':'a','value':1},{'id':'a','value':2}]),['id'])
    def test_provider_failure_preserves_old(self):
        with tempfile.TemporaryDirectory() as t:
            pd.DataFrame([{'id':'x','value':5}]).to_csv(Path(t)/'fixture.csv',index=False)
            with patch.dict(os.environ,{'AI_MACRO_DISABLE_EXPANDED_LIVE':'0'}):
                out,report=transport.refresh_table('fixture',Mock(side_effect=transport.SourceError('fixture outage')),['id'],live=True,root=t,persist=False)
            self.assertEqual(out.iloc[0].value,'5');self.assertEqual(report['source_mode'],'retained_fallback')
            self.assertEqual(report['retained_rows'], 1)
    def test_retained_read_never_calls_network(self):
        with tempfile.TemporaryDirectory() as t:
            call=Mock();transport.refresh_table('missing',call,['id'],live=False,root=t);call.assert_not_called()
    def test_eia_retains_valid_rows(self):
        start=pd.Timestamp('2026-12-01T01:00Z');end=pd.Timestamp('2026-12-02T00:00Z');rows=[{'period':'2026-12-01T01','respondent':'ERCO','type':'D','value':10,'value-units':'megawatthours'},{'period':'2026-12-01T02','respondent':'ERCO','type':'D','value':None,'value-units':'megawatthours'}]
        f=grid.normalize_eia(rows,('respondent','type'),start=start,end=end,source='https://example.org');self.assertEqual(len(f),1);self.assertTrue(f.attrs['errors']);self.assertEqual(f.iloc[0].value,10)
    def test_eia_paginates(self):
        a={'period':'2026-12-01T01','respondent':'ERCO','type':'D','value':10,'value-units':'megawatthours'};b={**a,'period':'2026-12-01T02','value':12}
        with patch.object(grid,'credential',return_value='fake'),patch.object(grid,'request_json',side_effect=[{'response':{'data':[a],'total':2}},{'response':{'data':[b],'total':2}}]) as mock:
            f=grid.fetch_eia_route('eia930_region',datetime(2026,12,1,1),datetime(2026,12,1,2));self.assertEqual(len(f),2);self.assertIn(('offset',1),mock.call_args.kwargs['params'])
    def test_grid_partial_refresh_saves_readings_and_reports_failed_page(self):
        old = {'period': '2026-12-03T01:00:00+00:00', 'respondent': 'ERCO',
               'type': 'D', 'value': 10, 'unit': 'megawatthours'}
        new = {'period': '2026-12-04T01', 'respondent': 'ERCO', 'type': 'D',
               'value': 12, 'value-units': 'megawatthours'}
        requested = [{'response': {'data': [new], 'total': 2}},
                     transport.SourceError('EIA-930: HTTP 503'),
                     transport.SourceError('EIA-930: HTTP 429')]
        modes = {'AI_MACRO_MODE': 'automation', 'AI_MACRO_DISABLE_EXPANDED_LIVE': '0'}
        eia_routes = {'eia930_region': grid.EIA_ROUTES['eia930_region']}
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, modes),
            patch.object(grid, 'EIA_ROUTES', eia_routes),
            patch.object(grid, 'ERCOT_ROUTES', {}),
            patch.object(grid, 'credential', return_value='fixture'),
            patch.object(grid, 'request_json', side_effect=requested),
        ):
            pd.DataFrame([old]).to_csv(Path(root) / 'eia930_region.csv', index=False)
            payload = grid.load_grid_operations(live=True, as_of=DAY, root=root)
            failed = grid.load_grid_operations(live=True, as_of=DAY, root=root)
            saved = transport.read_table('eia930_region', root=root)
        self.assertEqual(pd.to_numeric(saved['value']).tolist(), [10, 12])
        bundle = SimpleNamespace(reports={}, context=DashboardContext(energy_data={'grid_operations': payload}))
        self.assertEqual(source_diagnostics(bundle)['structured_source_failures'], [{
            'dataset': 'eia930_region', 'outcome': 'partial_refresh',
            'errors': ['page 2: EIA-930: HTTP 503'], 'retained_rows': 1,
        }])
        bundle.context = DashboardContext(energy_data={'grid_operations': failed})
        logged = source_diagnostics(bundle)['structured_source_failures'][0]
        self.assertEqual(logged['outcome'], 'retained_fallback')
        self.assertIn('page 1: EIA-930: HTTP 429', logged['errors'])
        self.assertEqual(logged['retained_rows'], 2)
    def test_eia_day_hour_ending_and_coverage(self):
        rows=pd.DataFrame([{'period':t.isoformat(),'respondent':'ERCO','type':'D','unit':'MWh','value':10} for t in pd.date_range('2026-12-01 01:00',periods=24,freq='h',tz='UTC')]);f=grid.eia_daily(rows);self.assertEqual(len(f),1);self.assertTrue(f.iloc[0].complete_day);self.assertEqual(f.iloc[0].observed_sum,240);self.assertFalse(grid.eia_daily(rows.iloc[:-1]).iloc[0].complete_day)
    def test_ercot_secrets_only_in_body_headers_and_cache(self):
        vals={'ERCOT_API_KEY':'key','ERCOT_USERNAME':'user','ERCOT_PASSWORD':'password'}
        with patch.object(grid,'credential',side_effect=vals.get),patch.object(grid,'request_json',side_effect=[{'id_token':'token','expires_in':3600},{'ok':True},{'ok':True}]) as m:
            c=grid.ErcotClient();c.get('route',{'size':1});c.get('route',{'size':1});self.assertEqual(m.call_count,3);first=m.call_args_list[0];self.assertNotIn('password',first.args[1]);self.assertEqual(first.kwargs['data']['password'],'password');self.assertEqual(m.call_args.kwargs['headers']['Authorization'],'Bearer token')
    def test_ercot_retries_401_once(self):
        with patch.object(grid,'credential',return_value='fixture'),patch.object(grid,'request_json',side_effect=[{'id_token':'first','expires_in':3600},transport.SourceError('ERCOT: HTTP 401'),{'id_token':'second','expires_in':3600},{'ok':True}]) as m:
            c=grid.ErcotClient();self.assertTrue(c.get('test',{})['ok']);self.assertEqual(m.call_count,4);self.assertEqual(m.call_args.kwargs['headers']['Authorization'],'Bearer second')
    def test_ercot_repeated_hour_distinct(self):
        fields=['operatingDay','hourEnding','DSTFlag','total'];rows=[['2026-11-01','02:00',False,200],['2026-11-01','02:00',True,210]];client=Mock();client.get.return_value={'fields':[{'name':x} for x in fields],'data':rows,'_meta':{'totalPages':1}}
        f=grid.fetch_ercot_report(client,'ercot_load',date(2026,11,1),date(2026,11,1));self.assertEqual(len(f),2);self.assertEqual(set(f.dstflag),{'False','True'})
    def test_ercot_negative_prices_preserved(self):
        fields=['deliveryDate','hourEnding','settlementPoint','settlementPointPrice','DSTFlag'];client=Mock();client.get.return_value={'fields':[{'name':x} for x in fields],'data':[['2026-12-01','01:00','HB_NORTH',-5,False]],'_meta':{'totalPages':1}}
        f=grid.fetch_ercot_report(client,'ercot_day_ahead',date(2026,12,1),date(2026,12,1));self.assertEqual(f.iloc[0].value,-5)
    def test_edinet_consolidated_native_and_growth(self):
        f=edinet.extract_native_facts(edinet_zip(),date(2026,3,31));self.assertEqual(f['Revenue']['native_amount'],1000);self.assertEqual(f['Revenue']['growth'],.25);self.assertEqual(f['CapEx']['native_amount'],200);self.assertEqual(f['CapEx']['growth'],1)
    def test_edinet_issuer_date_identity(self):
        row={'edinetCode':'E01946','secCode':'69540','docTypeCode':'120','xbrlFlag':'1','docID':'S100TEST','periodStart':'2025-04-01','periodEnd':'2026-03-31','submitDateTime':'2026-06-22 11:00','withdrawalStatus':'0'}
        self.assertEqual(edinet.matching_filings([row],'FANUY',DAY),[row]);self.assertFalse(edinet.matching_filings([row],'OMRNY',DAY));self.assertFalse(edinet.matching_filings([row],'FANUY',date(2026,6,21)))
    def test_usgs_codes_units_and_provisional(self):
        def row(code,day,value):return {'geometry':{'type':'Point','coordinates':[-77,38]},'properties':{'monitoring_location_id':'USGS-123','time_series_id':'series','parameter_code':code,'statistic_id':'00003','time':day,'value':value,'unit_of_measure':'ft3/s','approval_status':'Provisional'}}
        f=water.normalize_usgs([row('00060','2026-12-04',4),row('00065','2026-12-04',999),row('00060','2026-12-06',8)],'00060',DAY);self.assertEqual(len(f),1);self.assertEqual(f.iloc[0].approval_status,'Provisional');self.assertEqual(f.iloc[0].unit,'ft3/s')
        self.assertEqual(f.attrs['errors'],['USGS: 00060: observation after as-of date (1 rows)'])
        bad=water.normalize_usgs([row('00060','2026-12-04',None),row('00060','bad-date',1)],'00060',DAY)
        self.assertTrue(bad.empty);self.assertEqual(set(bad.attrs['errors']),{'USGS: 00060: missing or non-finite measurement (1 rows)','USGS: 00060: invalid observation timestamp (1 rows)'})
    def test_usgs_region_selection(self):
        f=pd.DataFrame({'Latitude':[38.1,38.2,45.1,None],'Longitude':[-77.2,-77.3,-120.1,-77]});self.assertEqual(water.campus_cells(f,max_cells=1),[((-78,38),2)])
    def test_epa_only_explicit_permits(self):
        f=pd.DataFrame({'Water Permit or Utility Record':['NPDES VA1234567','utility reference XY1234567','NPDES VA1234567']});self.assertEqual(water.explicit_permits(f),['VA1234567'])
    def test_epa_permit_search_keeps_identity(self):
        rows=[{'external_permit_nmbr':'VA1234567','facility_name':'Fixture','state_code':'VA','naics_codes':'518210'}]
        f,_=water._epa_result(rows,DAY,water.EPA_OUTFALL_ZIP)
        self.assertEqual(f.iloc[0].permit_id,'VA1234567');self.assertEqual(f.iloc[0].industry_screen,'NAICS 518210')
    def test_public_mode_no_writes(self):
        with tempfile.TemporaryDirectory() as t,patch.dict(os.environ,{'AI_MACRO_MODE':'public'}):
            f=transport.write_table('fixture',pd.DataFrame([{'id':'x','value':1}]),['id'],root=t,persist=True);self.assertEqual(len(f),1);self.assertFalse((Path(t)/'fixture.csv').exists())
    def test_isolated_persistence(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'AI_MACRO_MODE': 'developer'}):
            for period, value in [('2026-12-03', 1), ('2026-12-04', 2)]:
                row = pd.DataFrame([{'id': 'x', 'period': period, 'value': value}])
                transport.write_table('fixture', row, ('id', 'period'), root=root, persist=True)
            saved = transport.read_table('fixture', root=root)
        self.assertEqual(pd.to_numeric(saved['value']).tolist(), [1, 2])


class AlfredVintageTests(unittest.TestCase):
    cutoff = date(2025, 4, 15)

    def observation(self, period, release, value, *, end='9999-12-31'):
        return {'date': period, 'realtime_start': release, 'realtime_end': end, 'value': value}

    def comparison_response(self, *observations, cutoff=None):
        day = (cutoff or self.cutoff).isoformat()
        return {'count': len(observations), 'realtime_start': day, 'realtime_end': day,
                'observations': list(observations)}

    def test_alfred_initial_release_no_future(self):
        payload = {'count': 2, 'observations': [
            self.observation('2025-02-01', '2025-03-12', '100'),
            self.observation('2025-04-01', '2025-05-13', '103'),
        ]}
        with patch.object(vintage, 'credential', return_value='x'), patch.object(
            vintage, 'request_json', return_value=payload
        ) as request:
            initial = vintage.fetch_initial_vintages('CPIAUCSL', date(2025, 1, 1), self.cutoff)
        self.assertEqual(initial['initial_value'].tolist(), [100])
        self.assertEqual(request.call_args.kwargs['params']['output_type'], 4)
        self.assertEqual(request.call_args.kwargs['params']['realtime_end'], '2025-04-15')

    def test_comparison_uses_the_requested_vintage_not_a_later_revision(self):
        initial = {'count': 2, 'observations': [
            self.observation('2025-02-01', '2025-03-12', '100'),
            self.observation('2025-01-01', '2025-02-12', '98'),
        ]}
        snapshot = self.comparison_response(
            self.observation('2025-02-01', '2025-04-15', '102'),
            self.observation('2025-02-01', '2025-05-13', '105'),
            self.observation('2025-01-01', '2025-03-11', '99', end='2025-04-14'),
            self.observation('2025-05-01', '2025-04-15', '106'),
        )
        with (
            patch.object(vintage, 'credential', return_value='x'),
            patch.object(vintage, 'VINTAGE_SERIES', ('CPIAUCSL',)),
            patch.object(vintage, 'request_json', side_effect=[initial, snapshot]) as request,
            patch.object(official, 'fetch_fred_series_batch',
                         side_effect=AssertionError('Current FRED data must not be used')),
        ):
            frame = vintage.fetch_vintage_comparison(self.cutoff)

        params = request.call_args.kwargs['params']
        self.assertEqual((params['realtime_start'], params['realtime_end'], params['observation_end']),
                         ('2025-04-15', '2025-04-15', '2025-04-15'))
        self.assertEqual(params['output_type'], 1)
        self.assertEqual(frame['current_value'].tolist(), [102])
        self.assertEqual(frame['revision'].tolist(), [2])
        self.assertEqual(frame['comparison_vintage'].tolist(), ['2025-04-15'])
        self.assertEqual(frame.attrs['errors'], ['CPIAUCSL: 1 initial releases lack a comparison value'])

    def test_bad_comparison_keeps_retained_rows_without_certifying_them(self):
        initial = {'count': 1, 'observations': [self.observation('2025-02-01', '2025-03-12', '100')]}
        wrong_day = self.comparison_response(
            self.observation('2025-02-01', '2025-05-13', '105'), cutoff=date(2025, 5, 13)
        )
        truncated = {**self.comparison_response(self.observation('2025-02-01', '2025-04-15', '102')),
                     'count': 2}
        for response, reason in ((wrong_day, 'does not confirm'), (truncated, 'incomplete')):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as root:
                retained = Path(root) / 'fred_initial_vintages.csv'
                retained.write_text('series_id,observation_date,initial_release_date,comparison_as_of,current_value\n'
                                    'CPIAUCSL,2025-02-01,2025-03-12,2025-04-15,105\n')
                original = retained.read_bytes()
                with (
                    patch.dict(os.environ, {'AI_MACRO_MODE': 'automation', 'AI_MACRO_DISABLE_EXPANDED_LIVE': '0'}),
                    patch.object(vintage, 'credential', return_value='x'),
                    patch.object(vintage, 'VINTAGE_SERIES', ('CPIAUCSL',)),
                    patch.object(vintage, 'request_json', side_effect=[initial, response]),
                ):
                    frame, report = vintage.refresh_vintage_comparison(live=True, as_of=self.cutoff, root=root)
                self.assertEqual(report['source_mode'], 'retained_fallback')
                self.assertIn(reason, report['error'])
                self.assertNotIn('comparison_vintage', frame)
                self.assertEqual(retained.read_bytes(), original)

    def test_successful_replay_corrects_the_same_date_and_retains_other_vintages(self):
        initial = {'count': 1, 'observations': [self.observation('2025-02-01', '2025-03-12', '100')]}
        snapshot = self.comparison_response(self.observation('2025-02-01', '2025-04-15', '102'))
        with tempfile.TemporaryDirectory() as root:
            retained = Path(root) / 'fred_initial_vintages.csv'
            retained.write_text('series_id,observation_date,initial_release_date,comparison_as_of,current_value\n'
                                'CPIAUCSL,2025-02-01,2025-03-12,2025-04-15,105\n'
                                'CPIAUCSL,2025-02-01,2025-03-12,2025-05-13,105\n')
            with (
                patch.dict(os.environ, {'AI_MACRO_MODE': 'automation', 'AI_MACRO_DISABLE_EXPANDED_LIVE': '0'}),
                patch.object(vintage, 'credential', return_value='x'),
                patch.object(vintage, 'VINTAGE_SERIES', ('CPIAUCSL',)),
                patch.object(vintage, 'request_json', side_effect=[initial, snapshot]),
            ):
                _, report = vintage.refresh_vintage_comparison(live=True, as_of=self.cutoff, root=root)
            saved = transport.read_table('fred_initial_vintages', root=root).set_index('comparison_as_of')
        self.assertEqual(report['source_mode'], 'live_refresh')
        self.assertEqual(float(saved.at['2025-04-15', 'current_value']), 102)
        self.assertEqual(saved.at['2025-04-15', 'comparison_vintage'], '2025-04-15')
        self.assertEqual(float(saved.at['2025-05-13', 'current_value']), 105)
        self.assertEqual(saved.at['2025-05-13', 'comparison_vintage'], '')


HEADER='Consolidated Financial Results for the Year Ended March 31, 2026 (U.S. GAAP)\nMay 13, 2026\nOMRON Corporation (6645)'
CASHFLOW='''(4) Consolidated Statements of Cash Flows
(Millions of yen)
Year ended                         Year ended
March 31, 2025                     March 31, 2026
Investing Activities:
1. Proceeds from sale of investment securities      6,258      664
2. Purchases of investment securities              (2,042)    (4,018)
3. Capital expenditures                           (48,993)   (53,105)
4. Business and company acquisitions              (6,316)    (12,377)
Net cash used in investing activities             (47,889)   (70,071)
'''

def omron_zip():
    with ZipFile(BytesIO(edinet_zip())) as z:
        s=z.read(z.namelist()[0]).decode()
    s=s.replace('E01946','E01755').replace('j:NetSales','j:RevenuesUSGAAPSummaryOfBusinessResults').replace('>1000<','>767351000000<').replace('>800<','>715379000000<')
    s=re.sub(r'<j:PurchaseOfPropertyPlantAndEquipmentInvCF[^>]*>[^<]*</j:PurchaseOfPropertyPlantAndEquipmentInvCF>','',s)
    b=BytesIO()
    with ZipFile(b,'w') as z:z.writestr('XBRL/PublicDoc/fixture.xbrl',s)
    return b.getvalue()

FILING={'edinetCode':'E01755','secCode':'66450','docTypeCode':'120','xbrlFlag':'1','docID':'S100YG81','periodStart':'2025-04-01','periodEnd':'2026-03-31','submitDateTime':'2026-06-22 09:00','withdrawalStatus':'0'}

class OmronAndPermitTests(unittest.TestCase):
    def test_omron_exact_usgaap_consolidated_revenue(self):
        f=edinet.extract_native_facts(omron_zip(),PERIOD)
        self.assertEqual(f['Revenue']['concept'],'RevenuesUSGAAPSummaryOfBusinessResults')
        self.assertEqual(f['Revenue']['native_amount'],767351000000)
        self.assertAlmostEqual(f['Revenue']['growth'],767351/715379-1)
        self.assertNotIn('CapEx',f)
    def test_omron_primary_statement_capex(self):
        f=edinet.extract_omron_cashflow_capex(HEADER,[CASHFLOW],PERIOD)
        self.assertEqual(f['native_amount'],53105000000)
        self.assertAlmostEqual(f['growth'],53105/48993-1)
        self.assertEqual(f['source'],'OMRON IR')
    def test_omron_wrong_order_unit_identity_or_conflict_rejected(self):
        for header,pages in [(HEADER.replace('6645','9999'),[CASHFLOW]),(HEADER,[CASHFLOW.replace('Millions of yen','Thousands of yen')]),(HEADER,[CASHFLOW.replace('March 31, 2025','March 31, 2026',1).replace('March 31, 2026','March 31, 2025',1).replace('March 31, 2025                     March 31, 2026','March 31, 2026                     March 31, 2025')]),(HEADER,[CASHFLOW,CASHFLOW.replace('53,105','53,106')])]:
            with self.assertRaises(transport.SourceError):edinet.extract_omron_cashflow_capex(header,pages,PERIOD)
    def test_omron_annual_filing_completes_independent_capex(self):
        capex=edinet.extract_omron_cashflow_capex(HEADER,[CASHFLOW],PERIOD)
        with patch.object(edinet,'annual_index',return_value=[FILING]),patch.object(edinet,'request_bytes',return_value=omron_zip()),patch.object(edinet,'credential',return_value='fixture'),patch.object(edinet,'omron_capex_fallback',return_value=capex) as fallback:
            filing,f=edinet.fetch_annual_filing('OMRNY',DAY)
        self.assertEqual(filing['docID'],'S100YG81');self.assertEqual(set(f),{'Revenue','CapEx'});fallback.assert_called_once();self.assertEqual(fallback.call_args.args,(PERIOD,DAY));self.assertEqual(fallback.call_args.kwargs['filing'],FILING);self.assertIsInstance(fallback.call_args.kwargs['blob'],bytes)
    def test_omron_failed_capex_fallback_preserves_revenue(self):
        with patch.object(edinet,'annual_index',return_value=[FILING]),patch.object(edinet,'request_bytes',return_value=omron_zip()),patch.object(edinet,'credential',return_value='fixture'),patch.object(edinet,'omron_capex_fallback',side_effect=transport.SourceError('fixture unavailable')):
            _,f=edinet.fetch_annual_filing('OMRNY',DAY)
        self.assertEqual(f['Revenue']['native_amount'],767351000000);self.assertIn('capex_fallback_error',f['Revenue']);self.assertNotIn('CapEx',f)
    def test_omron_future_or_unmapped_document_not_requested(self):
        with patch.object(edinet,'request_bytes') as req:
            for period,asof in [(PERIOD,date(2026,5,12)),(date(2027,3,31),date(2027,12,5))]:
                with self.assertRaises(transport.SourceError):edinet.omron_capex_fallback(period,asof)
            req.assert_not_called()
    def test_epa_documented_filter_and_permit_identity(self):
        rows=[{'external_permit_nmbr':'VA1234567','facility_name':'Fixture','state_code':'VA','naics_codes':'518210'}]
        f,_=water._epa_result(rows,DAY,water.EPA_OUTFALL_ZIP)
        self.assertEqual(f.permit_id.tolist(),['VA1234567']);self.assertEqual(f.iloc[0].facility_name,'Fixture');self.assertEqual(f.iloc[0].state,'VA')
    def test_epa_summary_only_and_pagination(self):
        ids=list(range(1,152))
        def feat(i):
            a={k:None for k in water.EPA_FIELDS};a.update(OBJECTID=i,external_permit_nmbr='ME0100064' if i==151 else 'VA1234567',naics_codes='221320' if i==151 else '518210')
            return {'attributes':a}
        with patch.object(water,'request_json',side_effect=[{'objectIdFieldName':'OBJECTID','objectIds':ids},{'features':[feat(i) for i in ids[:150]]},{'features':[feat(151)]}]) as req:
            f,c=water._epa_arcgis(DAY)
        self.assertTrue(f.attrs['complete']);self.assertEqual(len(f),1);self.assertEqual(len(c),1);self.assertEqual(req.call_count,3);self.assertEqual(len(req.call_args_list[1].kwargs['params']['objectIds'].split(',')),150)
    def test_epa_partial_page_preserves_valid_permits(self):
        a={k:None for k in water.EPA_FIELDS};a.update(OBJECTID=1,external_permit_nmbr='VA1234567',naics_codes='518210')
        with patch.object(water,'request_json',side_effect=[{'objectIdFieldName':'OBJECTID','objectIds':[1,2]},{'features':[{'attributes':a}]}]),patch.object(water,'request_bytes',side_effect=transport.SourceError('fixture outage')):
            f=water.fetch_epa_permits(DAY)
        self.assertEqual(len(f),1);self.assertTrue(f.attrs['errors']);self.assertFalse(f.attrs['complete'])
    def test_epa_zero_matches_not_parser_failure(self):
        f,_=water._epa_result([{'external_permit_nmbr':'ME0100064','naics_codes':'221320'}],DAY,water.EPA_OUTFALL_ZIP)
        self.assertTrue(f.empty);self.assertTrue(f.attrs['verified_empty']);self.assertEqual(f.attrs['query_rows'],0)
        f,_=water._epa_result([{'external_permit_nmbr':'ME0100064','naics_codes':'221320'},{'naics_codes':'518210'}],DAY,water.EPA_OUTFALL_ZIP)
        self.assertFalse(f.attrs['verified_empty']);self.assertTrue(f.attrs['errors'])
        with self.assertRaises(transport.SourceError):water._result({'Results':{'Error':{'ErrorMessage':'query limit'}}})
    def test_epa_known_permit_positive_control(self):
        a={k:None for k in water.EPA_FIELDS};a.update(OBJECTID=1,external_permit_nmbr='ME0100064',naics_codes='221320')
        with patch.object(water,'request_json',side_effect=[{'objectIdFieldName':'OBJECTID','objectIds':[1]},{'features':[{'attributes':a}]}]) as req:
            f=water.verify_epa_permit(DAY)
        self.assertEqual(f.permit_id.tolist(),['ME0100064']);self.assertIn("external_permit_nmbr = 'ME0100064'",req.call_args_list[0].kwargs['params']['where'])
    def test_verified_empty_preserves_retained_history(self):
        with tempfile.TemporaryDirectory() as t,patch.dict(os.environ,{'AI_MACRO_DISABLE_EXPANDED_LIVE':'0','AI_MACRO_MODE':'developer'}):
            p=Path(t)/'fixture.csv';p.write_text('permit_id,value\nVA1234567,1\n');original=p.read_bytes();f=pd.DataFrame();f.attrs.update(verified_empty=True,query_rows=0)
            result,report=transport.refresh_table('fixture',lambda:f,['permit_id'],live=True,root=t)
            self.assertEqual(len(result),1);self.assertEqual(report['live_rows'],0);self.assertTrue(report['verified_empty']);self.assertEqual(p.read_bytes(),original)


# Amount, dates, unit, row and subtotal values transcribed from the published
# EDINET S100YG81 consolidated cash-flow table, not an invented financial case.
# https://regfis.com/reports/20260622_S100YG81_E01755_null_010_030000_120
# Corroborated against OMRON 2026-05-13 annual results, PDF p.21 (printed p.18).
HTML='''<h3>⑤【連結キャッシュ・フロー計算書】</h3><table>
<tr><th></th><th>第88期（自2024年4月1日 至2025年3月31日）</th><th>第89期（自2025年4月1日 至2026年3月31日）</th></tr>
<tr><td>区分</td><td>金額（百万円）</td><td>金額（百万円）</td></tr>
<tr><td>営業活動によるキャッシュ・フロー</td><td>55,784</td><td>60,919</td></tr>
<tr><td>Ⅱ 投資活動によるキャッシュ・フロー</td><td></td><td></td></tr>
<tr><td>３ 資本的支出</td><td>△48,993</td><td>△53,105</td></tr>
<tr><td>投資活動によるキャッシュ・フロー</td><td>△47,889</td><td>△70,071</td></tr></table>'''
def archive(html):
    b=BytesIO()
    with ZipFile(b,'w') as z:z.writestr('XBRL/PublicDoc/cashflows.htm',html)
    return b.getvalue()
def row(pid='VA1234567',code='518210',**kwargs):
    a={k:'' for k in water.EPA_FIELDS};a.update(external_permit_nmbr=pid,facility_name='Fixture facility',state_code='VA',naics_codes=code,**kwargs);return a
def bulk(rows,drop=None):
    f=pd.DataFrame(rows);f.columns=[x.upper() for x in f.columns]
    if drop:f=f.drop(columns=[drop])
    b=BytesIO()
    with ZipFile(b,'w') as z:z.writestr('NPDES_OUTFALLS_LAYER.csv',f.to_csv(index=False))
    return b.getvalue()
class EdinetAndEpaFallbackTests(unittest.TestCase):
    def test_real_filing_row_values(self):
        f=edinet.extract_edinet_cashflow_capex(archive(HTML),PERIOD)
        self.assertEqual(f['native_amount'],53105000000);self.assertAlmostEqual(f['growth'],53105/48993-1);self.assertEqual(f['acquisition_method'],'filed_consolidated_cashflow_html')
    def test_reject_nonconsolidated_or_wrong_units(self):
        for text in [HTML.replace('連結キャッシュ','非連結キャッシュ'),HTML.replace('百万円','千円'),HTML.replace('2026年3月31日','2027年3月31日')]:
            with self.assertRaises(transport.SourceError):edinet.extract_edinet_cashflow_capex(archive(text),PERIOD)
    def test_verified_fact_available_even_if_no_html(self):
        with patch.object(edinet,'request_bytes',side_effect=AssertionError('no network allowed')):
            fact=edinet.omron_capex_fallback(PERIOD,DAY,filing=FILING,blob=omron_zip())
        self.assertEqual(fact['native_amount'],53105000000);self.assertEqual(fact['acquisition_method'],'verified_primary_statement_retained');self.assertEqual(fact['publication_date'],'2026-05-13');self.assertEqual(fact['source'],'OMRON IR')
    def test_retained_fact_not_used_for_amendment_or_future(self):
        for filing,day in [({**FILING,'docID':'S100OTHER'},DAY),(FILING,date(2026,6,21)),({**FILING,'edinetCode':'E01946'},DAY)]:
            with self.assertRaises(transport.SourceError):edinet.omron_capex_fallback(PERIOD,day,filing=filing,blob=omron_zip())
    def test_discrepant_html_uses_verified_filing_fact(self):
        f=edinet.omron_capex_fallback(PERIOD,DAY,filing=FILING,blob=archive(HTML.replace('53,105','53,106')))
        self.assertEqual(f['native_amount'],53105000000);self.assertEqual(f['acquisition_method'],'verified_primary_statement_retained')
    def test_actual_production_entry_completes_omron_without_ir_request(self):
        with patch.object(edinet,'annual_index',return_value=[FILING]),patch.object(edinet,'credential',return_value='fixture'),patch.object(edinet,'request_bytes',return_value=omron_zip()) as req:
            filing,f=edinet.fetch_annual_filing('OMRNY',DAY)
        self.assertEqual(filing['docID'],'S100YG81');self.assertEqual(f['CapEx']['native_amount'],53105000000);self.assertEqual(f['Revenue']['native_amount'],767351000000);self.assertEqual(req.call_count,1)
    def test_bulk_exact_industry_and_control(self):
        rows=[row(code='518210; 541512',perm_feature_nmbr='001'),row(code='518210',perm_feature_nmbr='002'),row('VA1234568','1518210'),row('ME0100064','221320')]
        f,c=water._epa_bulk(bulk(rows),DAY)
        self.assertEqual(f.permit_id.tolist(),['VA1234567']);self.assertEqual(f.iloc[0].outfall_count,2);self.assertEqual(f.attrs['source_records'],4);self.assertTrue(f.attrs['complete']);self.assertEqual(len(c),1)
    def test_bulk_zero_is_verified_without_making_up_permit(self):
        f,c=water._epa_bulk(bulk([row('ME0100064','221320')]),DAY)
        self.assertTrue(f.empty);self.assertTrue(f.attrs['verified_empty']);self.assertTrue(f.attrs['complete']);self.assertEqual(f.attrs['valid_permit_rows'],1)
    def test_bulk_bad_schema_and_invalid_table_rejected(self):
        for z in [bulk([row()],drop='NAICS_CODES'),bulk([row('wrong')])]:
            with self.assertRaises(transport.SourceError):water._epa_bulk(z,DAY)
    def test_outfall_not_mislabeled_as_facility(self):
        f,_=water._epa_result([row(latitude83=38,longitude83=-77,latlong_type='Permitted Feature')],DAY,water.EPA_OUTFALL_ZIP)
        self.assertTrue(pd.isna(f.iloc[0].latitude));self.assertEqual(f.iloc[0].coordinate_basis,'facility coordinate unresolved')
    def test_arcgis_error_auto_falls_back_shared_bulk_once(self):
        with acquisition_scope(),patch.object(water,'request_json',return_value={'error':{'code':400}}),patch.object(water,'request_bytes',return_value=bulk([row(),row('ME0100064','221320')])) as req:
            f=water.fetch_epa_permits(DAY);c=water.verify_epa_permit(DAY)
        self.assertEqual(f.permit_id.tolist(),['VA1234567']);self.assertEqual(c.permit_id.tolist(),['ME0100064']);self.assertTrue(f.attrs['complete']);self.assertEqual(req.call_count,1)
    def test_epa_both_routes_fail_cleanly(self):
        with patch.object(water,'request_json',side_effect=transport.SourceError('fixture API unavailable')),patch.object(water,'request_bytes',side_effect=transport.SourceError('fixture bulk unavailable')):
            with self.assertRaisesRegex(transport.SourceError,'API unavailable.*bulk unavailable'):water.fetch_epa_permits(DAY)


class ProviderIntegrationTests(unittest.TestCase):
    def test_fred_partial_auth_fallback(self):
        api_data = pd.DataFrame({"Date": pd.to_datetime(["2026-01-01"]), "Value": [1.0]})

        def api(series_id, *args):
            if series_id == "BAD":
                raise RuntimeError("fixture failed")
            return api_data

        response = Mock(content=b"observation_date,BAD\n2026-01-01,2\n")
        with (
            patch.object(official, "_fred_api_key", return_value="fixture"),
            patch.object(official, "_fetch_api_series", side_effect=api),
            patch.object(official.requests, "get", return_value=response) as request,
            acquisition_scope(),
        ):
            output = official.fetch_fred_series_batch(["GOOD", "BAD"])

        self.assertEqual(output["GOOD"].Value.iloc[0], 1)
        self.assertEqual(output["BAD"].Value.iloc[0], 2)
        self.assertEqual(output.acquisition_methods["BAD"], "public_csv_fallback")
        self.assertEqual(output.errors, {})
        self.assertEqual(output.network_requests, 3)
        self.assertEqual(request.call_args.kwargs["params"]["id"], "BAD")

    def test_fred_no_key_csv_shared(self):
        response = Mock(content=b"observation_date,A\n2026-01-01,3\n")
        with (
            patch.object(official, "_fred_api_key", return_value=""),
            patch.object(official.requests, "get", return_value=response) as request,
            acquisition_scope(),
        ):
            first = official.fetch_fred_series_batch(["A"])
            second = official.fetch_fred_series_batch(["A"])

        request.assert_called_once()
        self.assertEqual(first.network_requests, 1)
        self.assertEqual(second.network_requests, 0)

    def test_btos_bulk_fallback(self):
        national = pd.DataFrame({"Date": pd.to_datetime(["2026-12-01"]), "Cycle": ["fixture"]})
        sector = pd.DataFrame({"Observation Date": pd.to_datetime(["2026-12-01"])})
        with (
            patch.object(adoption, "_refresh_core_btos", side_effect=ValueError("fixture")),
            patch.object(adoption.requests, "get", return_value=Mock(content=b"fixture")),
            patch.object(adoption, "parse_btos_national_workbook", return_value=national),
            patch.object(adoption, "parse_btos_sector_workbook", return_value=sector),
        ):
            records, _, report = adoption._refresh_core_btos_with_workbook_fallback(
                pd.DataFrame(), pd.DataFrame(), today=DAY
            )

        self.assertEqual(report["acquisition"], "official_bulk_fallback")
        self.assertEqual(len(records), 1)

    def test_fx_extended_history_no_lookahead(self):
        rates = pd.DataFrame(
            {"DEXJPUS": [150.0, 160.0]}, index=pd.to_datetime(["2026-01-01", "2026-03-01"])
        )
        rows = pd.DataFrame({
            "Ticker": ["FANUY", "FANUY"],
            "Market Data Date": ["2026-02-01", "2025-12-31"],
            "Date": ["2026-02-01", "2025-12-31"],
            "Revenue": [1500.0, 1500.0],
        })
        with (
            patch.object(fx, "_legacy_rates", return_value=rates),
            patch.object(fx, "_retained_fx_rates", return_value=rates),
        ):
            bounded = fx.normalize_legacy_amounts(rows, extended_history=False)
            extended = fx.normalize_legacy_amounts(rows, extended_history=True)

        self.assertTrue(pd.isna(bounded.loc[0, "Revenue"]))
        self.assertAlmostEqual(extended.loc[0, "Revenue"], 10.0)
        self.assertTrue(pd.isna(extended.loc[1, "Revenue"]))

    def test_edinet_archive_eligible(self):
        payload = {
            "CIK": "0001446596",
            "EDGAR Source": "EDINET Live",
            "EDGAR Status": "OK",
            "Revenue": 100.0,
            "Revenue FY": 2026,
            "CapEx": 20.0,
            "CapEx FY": 2026,
            "Revenue Period End": "2026-03-31",
            "CapEx Period End": "2026-03-31",
        }
        self.assertTrue(edgar_archive.is_archive_eligible_edgar_payload(payload))


if __name__ == "__main__":
    unittest.main(verbosity=2)
