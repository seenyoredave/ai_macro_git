"""Offline structured-source and release contract regression tests."""
from datetime import date,datetime,timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
from unittest.mock import patch,Mock
import json,os,sys,tempfile,unittest
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from loaders import free_api_transport as transport, grid_operations_api as grid, edinet_api as edinet, water_observations_api as water, fred_vintage_api as vintage

DAY=date(2026,12,5)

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

class StructuredTests(unittest.TestCase):
    def test_missing_row_preserved(self):
        a=pd.DataFrame([{'id':'a','value':1.,'label':'A'},{'id':'b','value':2.,'label':'B'}]);b=pd.DataFrame([{'id':'a','value':3.,'label':None}])
        out=transport.merge_observations(a,b,['id']).set_index('id');self.assertEqual(out.loc['a','label'],'A');self.assertEqual(out.loc['b','value'],2);self.assertEqual(out.loc['a','value'],3)
    def test_conflicting_identity_rejected(self):
        with self.assertRaises(transport.SourceError):transport.merge_observations(pd.DataFrame(),pd.DataFrame([{'id':'a','value':1},{'id':'a','value':2}]),['id'])
    def test_provider_failure_preserves_old(self):
        with tempfile.TemporaryDirectory() as t:
            pd.DataFrame([{'id':'x','value':5}]).to_csv(Path(t)/'fixture.csv',index=False)
            with patch.dict(os.environ,{'AI_MACRO_DISABLE_EXPANDED_LIVE':'0'}):
                out,report=transport.refresh_table('fixture',Mock(side_effect=transport.SourceError('fixture outage')),['id'],live=True,root=t,persist=False)
            self.assertEqual(out.iloc[0].value,'5');self.assertEqual(report['source_mode'],'retained_fallback')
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
    def test_usgs_region_selection(self):
        f=pd.DataFrame({'Latitude':[38.1,38.2,45.1,None],'Longitude':[-77.2,-77.3,-120.1,-77]});self.assertEqual(water.campus_cells(f,max_cells=1),[((-78,38),2)])
    def test_epa_only_explicit_permits(self):
        f=pd.DataFrame({'Water Permit or Utility Record':['NPDES VA1234567','utility reference XY1234567','NPDES VA1234567']});self.assertEqual(water.explicit_permits(f),['VA1234567'])
    def test_epa_permit_search_keeps_identity(self):
        p={'Results':{'Message':'Success','QueryRows':'1','Facilities':[{'CWPIDs':'VA1234567','FacName':'Fixture','RegistryID':'100','FacState':'VA'}]}}
        with patch.object(water,'request_json',return_value=p):f=water.fetch_epa_permits(DAY)
        self.assertEqual(f.iloc[0].permit_id,'VA1234567');self.assertEqual(f.iloc[0].industry_screen,'NAICS 518210')
    def test_alfred_initial_release_no_future(self):
        p={'count':2,'observations':[{'date':'2026-01-01','realtime_start':'2026-02-01','value':'3'},{'date':'2026-11-01','realtime_start':'2026-12-06','value':'5'}]}
        with patch.object(vintage,'credential',return_value='x'),patch.object(vintage,'request_json',return_value=p) as m:
            f=vintage.fetch_initial_vintages('CPIAUCSL',date(2026,1,1),DAY);self.assertEqual(len(f),1);self.assertEqual(m.call_args.kwargs['params']['output_type'],4)
    def test_public_mode_no_writes(self):
        with tempfile.TemporaryDirectory() as t,patch.dict(os.environ,{'AI_MACRO_MODE':'public'}):
            f=transport.write_table('fixture',pd.DataFrame([{'id':'x','value':1}]),['id'],root=t,persist=True);self.assertEqual(len(f),1);self.assertFalse((Path(t)/'fixture.csv').exists())
    def test_isolated_persistence(self):
        with tempfile.TemporaryDirectory() as t,patch.dict(os.environ,{'AI_MACRO_MODE':'developer'}):
            transport.write_table('fixture',pd.DataFrame([{'id':'x','value':1}]),['id'],root=t,persist=True);self.assertEqual(transport.read_table('fixture',root=t).iloc[0].value,'1')

if __name__=='__main__':unittest.main(verbosity=2)
