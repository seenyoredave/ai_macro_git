"""Offline contract tests for shared provider acquisition; no live calls or writes."""
from pathlib import Path
import sys
import types
import unittest
from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
if 'yfinance' not in sys.modules:
    sys.modules['yfinance'] = types.SimpleNamespace(Ticker=Mock())
import pandas as pd
from loaders import official_series_refresh as official, eia_api as eia, connectivity_loader as connectivity, edgar_loader as edgar, edgar_client, market_loader as market
from loaders.acquisition_scope import acquisition_scope, acquire


class Reply:
    def __init__(self, payload): self.payload = payload
    def raise_for_status(self): pass
    def json(self): return self.payload


def retail_rows(day='2025-01'):
    return [dict(period=day, stateid=state, sectorid=sector, sales='2', revenue='0.2', customers='10', price='10',
        **{'sales-units':'million kilowatthours','revenue-units':'million dollars','customers-units':'number of customers','price-units':'cents per kilowatthour'})
        for state in (*eia.STATES,'US') for sector in eia.SECTORS]


class PipelineTests(unittest.TestCase):
    def test_singleflight_across_threads_and_reset(self):
        fetch=Mock(return_value={'x':[1]})
        with acquisition_scope() as scope:
            with ThreadPoolExecutor(5) as pool:
                results=list(pool.map(lambda _:acquire('test',fetch,scope=scope),range(10)))
            self.assertEqual(sum(called for _,called in results),1)
            results[0][0]['x'].append(2)
            self.assertEqual(acquire('test',fetch)[0],{'x':[1]})
        with acquisition_scope(): acquire('test',fetch)
        self.assertEqual(fetch.call_count,2)

    def test_shared_fred_full_window(self):
        data=pd.DataFrame({'Date':pd.to_datetime(['2010-01-01','2025-01-01']),'Value':[1.,2.]})
        with acquisition_scope(), patch.object(official,'_fred_api_key',return_value='fixture'),patch.object(official,'_fetch_api_series',return_value=data) as f:
            a=official.fetch_fred_series_batch(['CPIAUCSL'],start_date='2020-01-01')
            b=official.fetch_fred_series_batch(['CPIAUCSL'])
        self.assertEqual(f.call_count,1); self.assertEqual(len(a['CPIAUCSL']),1);self.assertEqual(len(b['CPIAUCSL']),2)
        self.assertEqual(a.network_requests+b.network_requests,1)

    def test_shared_failed_fred(self):
        with (
            acquisition_scope(),
            patch.object(official, '_fred_api_key', return_value='fixture'),
            patch.object(official, '_fetch_api_series', side_effect=ValueError('bad data')) as api,
            patch.object(official.requests, 'get', side_effect=ValueError('bad CSV')) as csv,
        ):
            first = official.fetch_fred_series_batch(['NFCI'])
            second = official.fetch_fred_series_batch(['NFCI'])
        api.assert_called_once()
        csv.assert_called_once()
        self.assertEqual((first.network_requests, second.network_requests), (2, 0))
        self.assertEqual(second.errors['NFCI'], 'FRED API: ValueError; FRED CSV: ValueError')

    def test_market_universe_refreshes_cape_only_on_authorized_market_refresh(self):
        reading = {'source_mode': 'live_refresh', 'as_of_date': '2026-12-01'}
        with (
            patch.object(market, 'describe_yf_archive_status', return_value={}),
            patch.object(market, 'describe_edgar_archive_status', return_value={}),
            patch.object(market, 'load_yfinance', return_value=pd.DataFrame()),
            patch.object(market, 'load_edgar_with_report', return_value=({}, {})),
            patch.object(market, 'refresh_market_valuation_context', return_value=reading) as refresh,
        ):
            for force, allow in [(False, False), (True, False), (False, True)]:
                market.load_market_universe({}, force_yfinance_refresh=force, allow_yfinance_live=allow)
            refresh.assert_not_called()
            result = market.load_market_universe({}, force_yfinance_refresh=True, allow_yfinance_live=True)
        refresh.assert_called_once_with()
        self.assertEqual(result['_load_report']['cape'], reading)

    def test_bls_registered_union(self):
        ids=('CES2023713001','CES2023713003')
        response=Reply({'status':'REQUEST_SUCCEEDED','Results':{'series':[{'seriesID':sid,'data':[{'year':'2025','period':'M01','value':'12'}]} for sid in ids]}})
        with acquisition_scope() as scope,patch.object(official,'provider_key',return_value='fixture'),patch.object(official.requests,'post',return_value=response) as post:
            scope.bls_plan=ids
            a=official.fetch_bls_series_batch(ids[:1],start_date='2020-01-01');b=official.fetch_bls_series_batch(ids[1:],start_date='2020-01-01')
        self.assertEqual(post.call_count,1);self.assertEqual(post.call_args.args[0],official.BLS_API_URL)
        self.assertEqual(post.call_args.kwargs['json']['seriesid'],list(ids));self.assertEqual(a.network_requests+b.network_requests,1)
        self.assertEqual(set(a),set(ids[:1]));self.assertEqual(set(b),set(ids[1:]))

    def test_eia_units_and_coverage(self):
        frame=eia.normalize_retail(retail_rows(),start='2025-01')
        self.assertEqual(len(frame),260);self.assertEqual(frame.iloc[0]['Sales MWh'],2000)
        self.assertEqual(frame.iloc[0]['Revenue Thousand Dollars'],200)
        with self.assertRaises(ValueError):eia.normalize_retail(retail_rows()[:-1],start='2025-01')
        with self.assertRaises(ValueError):eia.normalize_retail(retail_rows()+retail_rows()[:1],start='2025-01')
        merged=eia.merge_retail(pd.DataFrame(),frame)
        self.assertEqual(merged[merged.Geography.eq('United States')].iloc[0]['Sales MWh'],102000)

    def test_eia_same_fetch_for_both_consumers(self):
        with acquisition_scope(),patch.object(eia,'_fetch_retail',return_value=pd.DataFrame({'x':[1]})) as fetch:
            eia.fetch_retail();eia.fetch_retail()
        self.assertEqual(fetch.call_count,1)

    def test_peeringdb_all_pages(self):
        rows=[{'id':i,'name':f'Facility {i}','country':'US','state':'WA','latitude':47.,'longitude':-122.} for i in range(501)]
        pages=[Reply({'data':rows[:250]}),Reply({'data':rows[250:500]}),Reply({'data':rows[500:]})]
        with patch.object(connectivity,'require_provider_key',return_value='fixture'),patch.object(connectivity.requests,'get',side_effect=pages) as get:
            frame=connectivity._fetch_peeringdb_facilities()
        self.assertEqual(len(frame),501);self.assertEqual([c.kwargs['params']['skip'] for c in get.call_args_list],[0,250,500])
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'],'Api-Key fixture')

    def test_peeringdb_repeated_page_rejected(self):
        rows=[{'id':i,'name':f'Facility {i}','country':'US'} for i in range(250)]
        with patch.object(connectivity,'require_provider_key',return_value='fixture'),patch.object(connectivity.requests,'get',return_value=Reply({'data':rows})):
            with self.assertRaises(ValueError):connectivity._fetch_peeringdb_facilities()

    def test_sec_same_issuer_shared(self):
        with acquisition_scope(),patch.object(edgar_client,'_sec_json',return_value={'facts':{}}) as get:
            edgar_client.fetch_company_facts('0000000001');edgar_client.fetch_company_facts('1')
        self.assertEqual(get.call_count,1)

    def test_sec_filing_eligibility(self):
        facts={'CIK':'0000000001','Revenue':100.,'Revenue Growth':.2,'CapEx':10.,'CapEx Growth':.1,'Revenue FY':2025,'CapEx FY':2025,'EDGAR Status':'OK'}
        payload={'cik':1,'filings':{'recent':{'accessionNumber':['0001'],'form':['10-K'],'filingDate':['2026-01-01']}}}
        fp=edgar._filing_fingerprint(payload,'1');now=date.today()
        record={'filing_fingerprint':fp,'facts_signature':edgar._facts_signature(facts),'facts_date':now.isoformat()}
        self.assertTrue(edgar._can_retain_facts(record,facts,fp,now))
        self.assertFalse(edgar._can_retain_facts(record,{**facts,'Revenue':101.},fp,now))
        self.assertFalse(edgar._can_retain_facts(record,facts,'new',now))
        self.assertFalse(edgar._can_retain_facts(record,facts,fp,now+timedelta(days=7)))

    def test_yahoo_single_history(self):
        index=pd.date_range('2024-01-01',periods=500,freq='D')
        raw=pd.DataFrame({'Close':100.,'Adj Close':90.,'High':101.,'Low':99.,'Volume':1000.},index=index)
        class Ticker:
            info={'sharesOutstanding':10,'beta':1.1,'trailingPE':12}
            history=Mock(return_value=raw)
            @property
            def fast_info(self):raise AssertionError('redundant fast_info access')
        with patch.object(market.yf,'Ticker',return_value=Ticker()),patch.object(market,'extract_fundamental_fields',return_value={}):
            result=market._fetch_company_attempt('AAA','AAA')
        self.assertIsNotNone(result['result'],result['error']);self.assertEqual(Ticker.history.call_count,1)
        self.assertEqual(result['result']['Price'],100.);self.assertEqual(result['result']['Market Cap'],1000.)


if __name__=='__main__':unittest.main(verbosity=2)
