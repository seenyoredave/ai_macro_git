"""Integrated regressions and read-only historical FX comparison."""
from pathlib import Path
from datetime import date
import os,sys,unittest
from unittest.mock import patch,Mock
import pandas as pd
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
from loaders import official_series_refresh as official, market_currency as fx, adoption_loader as adoption, edgar_archive, edgar_loader,edinet_api
from loaders.acquisition_scope import acquisition_scope

class IntegratedTests(unittest.TestCase):
    def test_version(self):self.assertIn('APP_VERSION = "v3.0.9.7"',(ROOT/'ai_macro.py').read_text())
    def test_fred_partial_auth_fallback(self):
        df=pd.DataFrame({'Date':pd.to_datetime(['2026-01-01']),'Value':[1.]})
        def api(sid,*args):
            if sid=='BAD':raise RuntimeError('fixture failed')
            return df
        response=Mock();response.content=b'observation_date,BAD\n2026-01-01,2\n'
        with patch.object(official,'_fred_api_key',return_value='fixture'),patch.object(official,'_fetch_api_series',side_effect=api),patch.object(official.requests,'get',return_value=response) as call,acquisition_scope():
            out=official.fetch_fred_series_batch(['GOOD','BAD']);self.assertEqual(out['GOOD'].Value.iloc[0],1);self.assertEqual(out['BAD'].Value.iloc[0],2);self.assertEqual(out.acquisition_methods['BAD'],'public_csv_fallback');self.assertEqual(out.errors,{});self.assertEqual(out.network_requests,3);self.assertEqual(call.call_args.kwargs['params']['id'],'BAD')
    def test_fred_no_key_csv_shared(self):
        response=Mock();response.content=b'observation_date,A\n2026-01-01,3\n'
        with patch.object(official,'_fred_api_key',return_value=''),patch.object(official.requests,'get',return_value=response) as call,acquisition_scope():
            a=official.fetch_fred_series_batch(['A']);b=official.fetch_fred_series_batch(['A']);self.assertEqual(call.call_count,1);self.assertEqual(a.network_requests,1);self.assertEqual(b.network_requests,0)
    def test_btos_bulk_fallback(self):
        national=pd.DataFrame({'Date':pd.to_datetime(['2026-12-01']),'Cycle':['fixture']});sector=pd.DataFrame({'Observation Date':pd.to_datetime(['2026-12-01'])})
        with patch.object(adoption,'_refresh_core_btos',side_effect=ValueError('fixture')),patch.object(adoption.requests,'get',return_value=Mock(content=b'fixture')),patch.object(adoption,'parse_btos_national_workbook',return_value=national),patch.object(adoption,'parse_btos_sector_workbook',return_value=sector):
            n,s,r=adoption._refresh_core_btos_with_workbook_fallback(pd.DataFrame(),pd.DataFrame(),today=date(2026,12,5));self.assertEqual(r['acquisition'],'official_bulk_fallback');self.assertEqual(len(n),1)
    def test_fx_extended_history_no_lookahead(self):
        series=pd.DataFrame({'DEXJPUS':[150.,160.]},index=pd.to_datetime(['2026-01-01','2026-03-01']));raw=pd.DataFrame({'Ticker':['FANUY','FANUY'],'Market Data Date':['2026-02-01','2025-12-31'],'Date':['2026-02-01','2025-12-31'],'Revenue':[1500.,1500.]})
        with patch.object(fx,'_legacy_rates',return_value=series),patch.object(fx,'_retained_fx_rates',return_value=series):
            old=fx.normalize_legacy_amounts(raw,extended_history=False);new=fx.normalize_legacy_amounts(raw,extended_history=True);self.assertTrue(pd.isna(old.loc[0,'Revenue']));self.assertAlmostEqual(new.loc[0,'Revenue'],10.);self.assertTrue(pd.isna(new.loc[1,'Revenue']))
    def test_edinet_archive_eligible(self):
        p={'CIK':'0001446596','EDGAR Source':'EDINET Live','EDGAR Status':'OK','Revenue':100.,'Revenue FY':2026,'CapEx':20.,'CapEx FY':2026,'Revenue Period End':'2026-03-31','CapEx Period End':'2026-03-31'};self.assertTrue(edgar_archive.is_archive_eligible_edgar_payload(p))

def compare_history():
    path=ROOT/'archive/yf_history.csv'
    if not path.exists():print('Historical FX comparison: no archive present');return
    raw=pd.read_csv(path,low_memory=False);base=fx.normalize_legacy_amounts(raw,extended_history=False);candidate=fx.normalize_legacy_amounts(raw,extended_history=True)
    fields=sorted(fx.TRANSLATED_FIELDS.intersection(raw.columns));recovered=changed=lost=0
    for field in fields:
        a=pd.to_numeric(base[field],errors='coerce');b=pd.to_numeric(candidate[field],errors='coerce');recovered+=int((a.isna()&b.notna()).sum());lost+=int((a.notna()&b.isna()).sum());changed+=int((a.notna()&b.notna()&(a-b).abs().gt(1e-6)).sum())
    print(f'Parallel historical FX comparison: {len(raw):,} rows; {recovered:,} recovered fields, {changed:,} changed paired fields, {lost:,} lost fields. Original archive unchanged.',flush=True)
    if lost:raise AssertionError('Extended history lost retained monetary values')

if __name__=='__main__':
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(IntegratedTests));
    if not result.wasSuccessful():raise SystemExit(1)
    compare_history()
