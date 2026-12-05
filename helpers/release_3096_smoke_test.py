"""Regression tests for the OMRON and EPA replacement paths."""
from datetime import date
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
from unittest.mock import patch
import sys,unittest
import pandas as pd
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT));sys.path.insert(0,str(Path(__file__).resolve().parent))
from loaders import edinet_api as edinet,water_observations_api as water,free_api_transport as transport
from loaders.acquisition_scope import acquisition_scope
from release_3095_smoke_test import FILING,PERIOD,DAY,omron_zip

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
class SourceReplacementTests(unittest.TestCase):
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
if __name__=='__main__':unittest.main(verbosity=2)
