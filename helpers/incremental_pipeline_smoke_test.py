"""Offline incremental acquisition tests; optional actual Census capture ZIP."""
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
from openpyxl import Workbook
from loaders import adoption_loader as a, btos_api as b, yahoo_statement_cache as y, energy_market_loader as e
from loaders import edgar_client
from loaders.acquisition_scope import acquisition_scope

CAPTURE=Path(sys.argv.pop(1)) if len(sys.argv)>1 and sys.argv[1].endswith('.zip') else None
TODAY=date(2026,12,4)

class IncrementalTests(unittest.TestCase):
    def test_btos_off_cycle_no_requests(self):
        national=pd.DataFrame({'Date':[pd.Timestamp('2026-12-03')]})
        sector=pd.DataFrame({'Observation Date':[pd.Timestamp('2026-12-03')]})
        with patch.object(a,'automation_mode',return_value=True),patch.object(a,'force_full_refresh_requested',return_value=False),patch.object(b,'fetch_json') as api,patch.object(a.requests,'get') as get:
            n,s,report=a._refresh_core_btos(national,sector,today=TODAY)
        self.assertIsNone(n);self.assertIsNone(s);self.assertEqual(report['acquisition'],'no_release_due');api.assert_not_called();get.assert_not_called()

    def test_calendar_holiday_and_gap(self):
        catalog=[(114,date(2026,11,16),date(2026,11,29)),(115,date(2026,11,30),date(2026,12,13)),(116,date(2026,12,14),date(2027,1,3))]
        dates={'202624':pd.Timestamp('2026-12-03'),'202625':pd.Timestamp('2026-12-17'),'202701':pd.Timestamp('2027-01-07')}
        self.assertEqual([x[2] for x in b.map_releases(catalog,dates,retained_date='2026-12-03',today=date(2027,1,7))],[115,116])
        with self.assertRaises(ValueError):b.map_releases(catalog,{'202701':dates['202701']},retained_date='2026-12-03',today=date(2027,1,7))

    @unittest.skipUnless(CAPTURE,'supply actual capture ZIP to replay')
    def test_actual_btos_incremental_replay(self):
        with ZipFile(CAPTURE) as z:
            periods=json.loads(z.read('btos-periods.json'));payload=json.loads(z.read('btos-data.json'))
        old=pd.read_csv(a.NATIONAL_HISTORY_PATH,parse_dates=['Date']);sector=pd.read_csv(a.SECTOR_SNAPSHOT_PATH,parse_dates=['Observation Date'],dtype={'Sector Code':str})
        prior=old.iloc[:-1].copy(); prior_sector=sector.assign(**{'Observation Date':prior.Date.max()})
        dates={str(row.Cycle):row.Date for row in old.itertuples()}
        wb=Workbook();sheet=wb.active;sheet.title='Collection and Reference Dates';sheet.append(['Smpdt','Publication Date'])
        for cycle,day in dates.items():sheet.append([int(cycle),day.to_pydatetime()])
        raw=BytesIO();wb.save(raw)
        with patch.object(a,'automation_mode',return_value=True),patch.object(a,'force_full_refresh_requested',return_value=False),patch.object(b,'fetch_json',side_effect=[periods,payload]) as api,patch.object(a.requests,'get',return_value=Mock(content=raw.getvalue())) as get:
            n,s,report=a._refresh_core_btos(prior,prior_sector,today=TODAY)
        self.assertEqual(report['period_ids'],[114]);self.assertEqual(api.call_count,2);get.assert_called_once();self.assertEqual(get.call_args.args[0],a.BTOS_NATIONAL_URL)
        fields=['Current AI Use','Expected AI Use','Current AI Use SE','Expected AI Use SE']
        pd.testing.assert_frame_equal(n[fields].reset_index(drop=True),old.iloc[-1:][fields].reset_index(drop=True),check_dtype=False)
        pd.testing.assert_frame_equal(s.set_index('Sector Code')[fields].sort_index(),sector.set_index('Sector Code')[fields].sort_index(),check_dtype=False)
        self.assertEqual(s[fields].notna().sum().sum()+n[fields].notna().sum().sum(),76)
        self.assertTrue(n['Current AI Use Question ID'].eq('').all())
        combined,_=a._merge_national_history(prior,n);self.assertEqual(len(combined),len(old))
        pd.testing.assert_frame_equal(combined[fields].reset_index(drop=True),old[fields].reset_index(drop=True),check_dtype=False)
        catalog=b.period_catalog(periods);self.assertEqual(len(catalog),132)
        pid,start,end=next(x for x in catalog if x[0]==114)
        duplicate=next(row for row in payload if row['OPTION_TEXT'] in ('AI current','AI future') and row['ANSWER']=='Yes' and all(row[k] is None for k in ('STATE','MSA','NAICS3','EMPSIZE')))
        with self.assertRaisesRegex(ValueError,'duplicate core observation'):
            b.normalize_period(payload+[duplicate],period=pid,start=start,end=end,cycle='202624',publication_date=old.Date.max(),sector_names=a.NAICS_SECTORS,question_metric=a._question_metric)

    def test_statement_reuse_and_invalidation(self):
        frame=pd.DataFrame([[1234567890.125,2.,float('nan')]],index=['Capital Expenditure'],columns=pd.to_datetime(['2026-09-30','2026-06-30','2026-03-31']))
        ticker=Mock();ticker.cashflow=frame;ticker.revenue_estimate=pd.DataFrame({'avg':[20.]})
        first=y.StatementView(ticker,{},fingerprint='abc',quarter='123',today=TODAY)
        self.assertIs(first.cashflow,frame);self.assertEqual(first.fetched,1)
        second=y.StatementView(ticker,first.pending,fingerprint='abc',quarter='123',today=TODAY+timedelta(days=1))
        pd.testing.assert_frame_equal(second.cashflow,frame,check_dtype=False)
        self.assertEqual(second.reused,1);self.assertEqual(second.fetched,0)
        self.assertIs(second.revenue_estimate,ticker.revenue_estimate)
        for kwargs in ({'fingerprint':'new'},{'quarter':'456'},{'today':TODAY+timedelta(days=7)},{'force':True},{'fingerprint':None}):
            params={'fingerprint':'abc','quarter':'123','today':TODAY+timedelta(days=1),**kwargs}
            view=y.StatementView(ticker,first.pending,**params);self.assertIs(view.cashflow,frame);self.assertEqual(view.fetched,1)

    def test_empty_statement_does_not_advance(self):
        ticker=Mock(cashflow=pd.DataFrame());view=y.StatementView(ticker,{},fingerprint='a',quarter='1',today=TODAY)
        self.assertTrue(view.cashflow.empty);self.assertEqual(view.failed,1);self.assertFalse(view.pending)

    def test_cache_persist_only_coherent_symbols(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(y,'PATH',Path(tmp)/'state.json'),patch.dict(os.environ,{'AI_MACRO_MODE':'automation'}):
            plan=y.StatementPlan({},today=TODAY)
            for symbol in ('AAA','BBB'):
                v=y.StatementView(Mock(cashflow=pd.DataFrame({'2026-09-30':[1]})),{},fingerprint='a',quarter='1',today=TODAY)
                _=v.cashflow;plan.accept(symbol,v)
            plan.persist({'AAA'});self.assertEqual(set(y._read()),{'AAA'})
            with patch.dict(os.environ,{'AI_MACRO_MODE':'public'}):plan.persist({'BBB'})
            self.assertEqual(set(y._read()),{'AAA'})

    def test_sec_mapping_shared(self):
        response=Mock();response.json.return_value={'0':{'ticker':'AAA','cik_str':1}}
        with acquisition_scope(),patch.object(edgar_client.requests,'get',return_value=response) as get:
            self.assertEqual(edgar_client.load_ticker_cik_map(),{'AAA':'0000000001'});edgar_client.load_ticker_cik_map()
        get.assert_called_once()

    def test_generation_section_classification(self):
        wb=Workbook();s=wb.active;s.append(['Period','Coal','Natural Gas','Nuclear','Hydroelectric Conventional','Estimated Total Solar','Renewable Sources Excluding Hydroelectric and Solar','Other'])
        s.append(['Annual Totals']);s.append([2025,*([120]*7)]);s.append(['Year 2025'])
        for m in pd.date_range('2025-01-01',periods=12,freq='MS'):s.append([m.strftime('%B'),*([10]*7)])
        s.append(['Year 2026']);s.append(['January',*([9]*7)]);s.append(['Year to Date']);s.append([2025,*([10]*7)]);s.append(['Rolling 12 Months Ending January']);s.append([2026,*([119]*7)])
        raw=BytesIO();wb.save(raw)
        with patch.object(e,'market_date',return_value=TODAY):f=e._parse_generation(raw.getvalue())
        annual=f[f['Period Type'].eq('Annual')];self.assertEqual(len(annual),7);self.assertTrue(annual['Generation GWh'].eq(120).all());self.assertEqual(len(f),98)

    def test_bad_retained_years_are_excluded(self):
        old=pd.read_csv(e.PATHS['generation_history'],parse_dates=['Date'])
        with patch.object(e,'market_date',return_value=TODAY):result=e._valid_generation_history(old)
        # The baseline retained source has 3 corrupt calendar-year labels.
        # If an authorized refresh has already repaired it, accept correct years.
        for year in (2024,2025):
            monthly=old[(old['Period Type']=='Monthly') & (old.Date.dt.year==year)]
            annual=result[(result['Period Type']=='Annual') & (result.Date.dt.year==year)]
            if len(monthly)==84 and not annual.empty:
                sums=monthly.groupby('Source')['Generation GWh'].sum()
                self.assertTrue((annual.set_index('Source')['Generation GWh'].sub(sums).abs()<=20).all())
        self.assertFalse(((result['Period Type']=='Annual') & (result.Date.dt.year>=2026)).any())
        pd.testing.assert_frame_equal(result[result['Period Type']=='Monthly'],old[old['Period Type']=='Monthly'])

if __name__=='__main__':unittest.main(verbosity=2)
