"""Regression tests for OMRON annual statements and EPA ECHO CWA search."""
from datetime import date
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
from unittest.mock import Mock,patch
import os,sys,tempfile,unittest
import pandas as pd
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(Path(__file__).resolve().parent))
from loaders import edinet_api as edinet,water_observations_api as water,free_api_transport as transport
from release_3094_smoke_test import edinet_zip
DAY=date(2026,12,5);PERIOD=date(2026,3,31)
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
    import re
    s=re.sub(r'<j:PurchaseOfPropertyPlantAndEquipmentInvCF[^>]*>[^<]*</j:PurchaseOfPropertyPlantAndEquipmentInvCF>','',s)
    b=BytesIO()
    with ZipFile(b,'w') as z:z.writestr('XBRL/PublicDoc/fixture.xbrl',s)
    return b.getvalue()

FILING={'edinetCode':'E01755','secCode':'66450','docTypeCode':'120','xbrlFlag':'1','docID':'S100YG81','periodStart':'2025-04-01','periodEnd':'2026-03-31','submitDateTime':'2026-06-22 09:00','withdrawalStatus':'0'}

def response(count,rows=None,qid='123'):
    result={'Message':'Success','QueryRows':str(count),'QueryID':qid}
    if rows is not None:result['Facilities']=rows
    return {'Results':result}
def record(permit='VA1234567',code='518210'):
    return {'SourceID':permit,'CWPName':'Fixture campus','RegistryID':'100','CWPState':'VA','CWPNAICSCodes':code,'NPDESIDs':'VA9999999','FacLat':'38.1','FacLong':'-77.1'}

class Corrections(unittest.TestCase):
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

if __name__=='__main__':unittest.main(verbosity=2)
