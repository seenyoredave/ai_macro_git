"""Offline regressions for the final cross-provider acquisition contracts."""
from datetime import date
from pathlib import Path
from types import SimpleNamespace
import sys
import json
from urllib.parse import parse_qs, urlparse
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
if 'yfinance' not in sys.modules:
    module = types.ModuleType('yfinance')
    module.Ticker = Mock(side_effect=AssertionError('unexpected live Yahoo access'))
    sys.modules['yfinance'] = module
import numpy as np
import pandas as pd
from loaders import market_currency as currency, market_loader as market, market_freshness as freshness
from loaders import edgar_archive as edgar, edgar_facts as facts, edgar_client as client
from loaders import official_series_refresh as official, current_context_grounding as grounding
from loaders import current_context_discovery as discovery
from archive.archive_reader import load_yf_history
from loaders.company_fundamentals import calc_forward_revenue
from loaders.acquisition_scope import acquisition_scope
from archive.archive import build_yf_archive_snapshot
from automation.research_refresh import _node_outcome

DAY = date(2026, 12, 4)


def annual(start, end, value, filed):
    return dict(start=start, end=end, val=value, filed=filed, fy=int(end[:4]), fp='FY', form='10-K')


def unit(rows):
    return {'units': {'USD': rows}}


class FinalIntegrityTests(unittest.TestCase):
    def test_native_yen_currency_matches_usd_market_cap(self):
        data = pd.DataFrame({'Date': pd.to_datetime(['2026-12-02', '2026-12-05']), 'Value': [150., 200.]})
        history = pd.DataFrame({'Close': [10., 10.], 'Adj Close': [10., 10.], 'High': [11., 11.], 'Low': [9., 9.], 'Volume': [100.,100.]}, index=pd.to_datetime(['2026-12-03','2026-12-04']))
        ticker = SimpleNamespace(info={'currency':'USD','financialCurrency':'JPY','sharesOutstanding':100}, history=Mock(return_value=history))
        with patch.object(currency, 'fetch_fred_series_batch', return_value={'DEXJPUS':data}) as fetch, \
             patch.object(market.yf, 'Ticker', return_value=ticker), \
             patch.object(market, 'extract_fundamental_fields', return_value={'Revenue':150000.,'Net Debt':-15000.,'Forward EBIT':15000.,'Operating Margin':.1}), \
             acquisition_scope():
            result = market._fetch_company_attempt('FANUY','Fixture')['result']
            other = currency.normalize_financial_amounts({'Revenue':150000}, ticker.info, DAY)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result['Market Cap'],1000.)
        self.assertAlmostEqual(result['Revenue'],1000.)
        self.assertAlmostEqual(result['Enterprise Value'],900.)
        self.assertAlmostEqual(result['Forward EV/EBIT'],9.)
        self.assertEqual(result['Operating Margin'],.1)
        self.assertEqual(result['Financial FX Date'],'2026-12-02')
        self.assertAlmostEqual(other['Revenue'],1000.)
        fetch.assert_called_once()

    def test_direct_currency_rate_and_no_usd_request(self):
        data = pd.DataFrame({'Date':pd.to_datetime(['2026-12-03']), 'Value':[1.2]})
        with patch.object(currency, 'fetch_fred_series_batch', return_value={'DEXUSEU':data}) as fetch:
            eur = currency.normalize_financial_amounts({'Revenue':100.,'Operating Margin':.3}, {'currency':'USD','financialCurrency':'EUR'}, DAY)
            usd = currency.normalize_financial_amounts({'Revenue':100.}, {'currency':'USD','financialCurrency':'USD'}, DAY)
        self.assertEqual(eur['Revenue'],120.)
        self.assertEqual(eur['Operating Margin'],.3)
        self.assertEqual(usd['Revenue'],100.)
        fetch.assert_called_once()

    def test_missing_currency_and_old_future_or_failed_rates(self):
        # The retained source is isolated here so each acquisition case is explicit.
        with patch.object(currency, '_legacy_rates', return_value=pd.DataFrame()):
            old = pd.DataFrame({'Date':pd.to_datetime(['2026-11-01']), 'Value':[150.]})
            with patch.object(currency,'fetch_fred_series_batch',return_value={'DEXJPUS':old}):
                result = currency.normalize_financial_amounts({'Revenue':100.,'Revenue Growth':.2}, {'currency':'USD','financialCurrency':'JPY'}, DAY)
            self.assertAlmostEqual(result['Revenue'],100./150.)
            self.assertEqual(result['Financial FX Date'],'2026-11-01')
            self.assertEqual(json.loads(result['Financial FX Provenance'])['Revenue']['status'],'approximation')
            for rates in (pd.DataFrame({'Date':pd.to_datetime(['2026-12-05']), 'Value':[150.]}),
                          pd.DataFrame({'Date':pd.to_datetime(['2026-12-03']), 'Value':[-1.]})):
                with patch.object(currency,'fetch_fred_series_batch',return_value={'DEXJPUS':rates}):
                    result = currency.normalize_financial_amounts({'Revenue':100.,'Revenue Growth':.2}, {'currency':'USD','financialCurrency':'JPY'}, DAY)
                self.assertTrue(pd.isna(result['Revenue']))
                self.assertEqual(result['Revenue Growth'],.2)
                self.assertEqual(result['Financial Currency Status'],'exchange_rate_unavailable')
                self.assertEqual(json.loads(result['Financial FX Provenance'])['Revenue']['native_amount'],100.)
        with patch.object(currency,'fetch_fred_series_batch') as fetch:
            missing = currency.normalize_financial_amounts({'Revenue':100.},{'currency':'USD'},DAY)
            self.assertTrue(pd.isna(missing['Revenue']))
            fetch.assert_not_called()
        with self.assertRaises(ValueError):
            currency.normalize_financial_amounts({'Revenue':100.},{'currency':'JPY','financialCurrency':'JPY'},DAY)

    def test_foreign_estimate_uses_unitless_growth_not_unknown_amount(self):
        obj = SimpleNamespace(revenue_estimate=pd.DataFrame({'avg':[500.], 'growth':[.2]}, index=['+1y']))
        self.assertEqual(calc_forward_revenue(obj,{},1000.,allow_absolute=True),500.)
        self.assertEqual(calc_forward_revenue(obj,{},1000.,allow_absolute=False),1200.)

    def test_new_currency_provenance_persists_and_blocks_legacy_splice(self):
        row={'Ticker':'FANUY','Market Data Date':'2026-12-04','Price':10.,'Revenue':np.nan,'Financial Currency':'JPY','Financial USD Rate':1/150,'Financial FX Date':'2026-12-02','Financial Currency Status':'converted','Quote Currency':'USD'}
        old={'Ticker':'FANUY','Market Data Date':'2026-12-03','Price':10.,'Revenue':9e11}
        columns=list(row)
        merged=freshness.merge_live_with_archive(pd.DataFrame([row]),pd.DataFrame([old]),['FANUY'],required_columns=columns)
        self.assertTrue(pd.isna(merged['Revenue'].iloc[0]))
        self.assertEqual(merged['Financial FX Date'].iloc[0],'2026-12-02')
        self.assertIn('FANUY: Revenue',merged.attrs['load_report']['archive_field_backfills_blocked_details'])
        snapshot=build_yf_archive_snapshot(merged,{'Example':pd.DataFrame({'Ticker':['FANUY']})})
        self.assertEqual(snapshot['Financial Currency Status'].iloc[0],'converted')
        self.assertEqual(snapshot['Financial Currency'].iloc[0],'JPY')
        compatible = {**row, 'Revenue':100.,'Market Data Date':'2026-12-03'}
        merged=freshness.merge_live_with_archive(pd.DataFrame([row]),pd.DataFrame([compatible]),['FANUY'],required_columns=columns)
        self.assertEqual(merged['Revenue'].iloc[0],100.)

    def test_normalized_retained_field_survives_different_fx_dates(self):
        row={'Ticker':'FANUY','Market Data Date':'2026-12-04','Price':10.,'Revenue':np.nan,'Financial Currency':'JPY','Financial USD Rate':1/150,'Financial FX Date':'2026-12-02','Financial Currency Status':'converted','Quote Currency':'USD'}
        old={**row,'Market Data Date':'2026-12-03','Revenue':100.,'Financial USD Rate':1/155,'Financial FX Date':'2026-11-27'}
        merged=freshness.merge_live_with_archive(pd.DataFrame([row]),pd.DataFrame([old]),['FANUY'],required_columns=list(row))
        self.assertEqual(merged['Revenue'].iloc[0],100.)
        self.assertEqual(json.loads(merged['Financial FX Provenance'].iloc[0])['Revenue']['retained_market_date'],'2026-12-03')
        self.assertTrue(pd.isna(merged['Financial USD Rate'].iloc[0]))

    def test_recovered_financials_keep_latest_market_and_derive_missing_valuation(self):
        old={'Ticker':'FANUY','Date':'2026-12-03','Market Data Date':'2026-12-03','Price':9.,'Market Cap':900.,'Revenue':100.,'Net Debt':-20.,'Forward EBIT':10.,'Financial Currency':'JPY','Financial Currency Status':'converted','Financial USD Rate':1/150.,'Financial FX Date':'2026-11-27'}
        new={**old,'Date':'2026-12-05','Market Data Date':'2026-12-04','Price':10.,'Market Cap':1000.,'Revenue':np.nan,'Net Debt':np.nan,'Forward EBIT':np.nan,'Enterprise Value':np.nan,'Forward EV/EBIT':np.nan,'Financial Currency Status':'exchange_rate_unavailable','Financial USD Rate':np.nan,'Financial FX Date':None}
        future={**old,'Date':'2026-12-06','Market Data Date':'2026-12-06','Revenue':999.}
        history=pd.DataFrame([old,new,future])
        result=currency.restore_latest_financial_fields(pd.DataFrame([new]),history).iloc[0]
        self.assertEqual(result['Revenue'],100.)
        self.assertEqual(result['Price'],10.)
        self.assertEqual(result['Enterprise Value'],980.)
        self.assertEqual(result['Forward EV/EBIT'],98.)
        self.assertEqual(json.loads(result['Financial FX Provenance'])['Revenue']['retained_market_date'],'2026-12-03')
        self.assertTrue(currency.monetary_backfill_compatible(new,result,'Revenue'))
        merged=freshness.merge_live_with_archive(pd.DataFrame([new]),pd.DataFrame([old]),['FANUY'],required_columns=list(new))
        self.assertEqual(merged['Enterprise Value'].iloc[0],980.)
        self.assertEqual(merged['Forward EV/EBIT'].iloc[0],98.)

    def test_actual_legacy_history_converted_without_changing_original(self):
        path=ROOT/'archive/yf_history.csv'
        data=pd.read_csv(path, low_memory=False)
        prior=data.copy(deep=True)
        result=currency.normalize_legacy_amounts(data)
        pd.testing.assert_frame_equal(prior,data)
        pd.testing.assert_frame_equal(result,currency.normalize_legacy_amounts(result))
        foreign=result[result['Ticker'].isin(currency.LEGACY_NON_USD)]
        self.assertGreater(len(foreign),0)
        raw_latest=market._latest_valid_market_rows(result,list(currency.LEGACY_NON_USD))
        with patch.object(market,'load_yf_history',return_value=result):
            latest=market.read_latest_yf_history(list(currency.LEGACY_NON_USD))
        pd.testing.assert_series_equal(latest['Price'],raw_latest['Price'])
        pd.testing.assert_series_equal(latest['Market Data Date'],raw_latest['Market Data Date'])
        self.assertEqual(len(latest),9)
        self.assertTrue(latest['Revenue'].gt(0).all())
        self.assertTrue(latest['Enterprise Value'].notna().all())
        self.assertTrue(latest['Price'].gt(0).all())
        old=prior[(prior.Ticker=='FANUY') & (prior.Date=='2026-12-04')].iloc[0]
        new=result.loc[old.name]
        self.assertAlmostEqual(new['Revenue']/old['Revenue'],1/159.52)
        self.assertEqual(new['Financial FX Date'],'2026-11-27')
        self.assertEqual(new['Market Cap'],old['Market Cap'])
        self.assertAlmostEqual(new['Enterprise Value'],new['Market Cap']+new['Net Debt'],places=2)
        old=prior[(prior.Ticker=='SPOT') & (prior.Date=='2026-12-04')].iloc[0]
        self.assertAlmostEqual(result.loc[old.name,'Revenue']/old['Revenue'],1.0939)
        june=result[result.Date.eq('2026-06-15')].set_index('Ticker')
        self.assertEqual(june.loc['BABA','Revenue'],148401000000.)
        self.assertEqual(june.loc['HSAI','Revenue'],432937000.)
        self.assertEqual(june.loc['HSAI','CapEx'],44239000.)
        self.assertTrue(pd.isna(june.loc['BABA','EBITDA']))
        self.assertAlmostEqual(june.loc['HSAI','Cash'],1663492000./6.7570,places=2)
        normalized=load_yf_history()
        self.assertEqual(normalized.loc[normalized.Ticker.eq('FANUY') & normalized.Date.astype(str).eq('2026-12-04'),'Revenue'].iloc[0],new['Revenue'])

    def test_legacy_currency_does_not_use_future_exchange_rate(self):
        row=pd.DataFrame([{'Ticker':'FANUY','Date':'2026-06-01','Market Data Date':'2026-06-01','Revenue':100.,'Market Cap':500.,'Price':10.}])
        result=currency.normalize_legacy_amounts(row,extended_history=False).iloc[0]
        self.assertTrue(pd.isna(result['Revenue']))
        self.assertEqual(result['Financial Currency Status'],'legacy_currency_unverified')
        self.assertEqual(result['Price'],10.)

    def test_news_index_shared_by_all_discovery_lanes(self):
        payload=json.dumps({'articles':[{'url':'https://www.reuters.com/technology/example/','title':'Nvidia raises AI chip sales forecast','seendate':'20261204T120000Z'}]}).encode()
        empty_rss=b'<rss><channel><title>Fixture</title></channel></rss>'
        def transport(url):
            if url.startswith(discovery.GDELT_ENDPOINT):
                return payload,''
            return empty_rss,''
        token=discovery._RUN_FEEDS.set(discovery._RunFeedCache())
        try:
            with patch.object(discovery,'_fetch_bytes_uncached',side_effect=transport) as get:
                for domain in discovery.DOMAIN_KEYS:
                    discovery.discover_domain(domain,as_of=DAY,ground_candidates=False)
                discovery.discover_global(as_of=DAY,ground_candidates=False)
                discovery.discover_approved_sources(as_of=DAY,ground_candidates=False)
                calls=[call.args[0] for call in get.call_args_list]
                self.assertEqual(len(calls),len(set(calls)))
                index=[url for url in calls if url.startswith(discovery.GDELT_ENDPOINT)]
                self.assertEqual(len(index),1)
                self.assertTrue(any('news.google.com' in url for url in calls))
                self.assertTrue(any('bing.com/news/search' in url for url in calls))
                self.assertTrue(any('finance.yahoo.com' in url for url in calls))
                self.assertEqual(parse_qs(urlparse(index[0]).query)['mode'],['artlist'])
        finally:
            discovery._RUN_FEEDS.reset(token)
        with patch.object(discovery,'_fetch_bytes',return_value=(payload,'')):
            items,error=discovery.fetch_news_index('AI',days=10)
        self.assertFalse(error)
        self.assertEqual(items[0]['link'],'https://www.reuters.com/technology/example/')
        self.assertTrue(items[0]['discovery_date_unverified'])
        direct={**items[0],'discovery_date_unverified':False,'provider':'publisher_feed','published':pd.Timestamp('2026-12-03')}
        self.assertEqual(discovery._dedupe_items(items+[direct])[0]['published'],pd.Timestamp('2026-12-03'))
        for response in ((b'', 'HTTP 429'),(b'not json','')):
            with patch.object(discovery,'_fetch_bytes',return_value=response):
                items,error=discovery.fetch_news_index('AI',days=10)
                self.assertFalse(items);self.assertTrue(error)

    def test_index_timestamp_is_not_publisher_date(self):
        title='Palantir earnings beat expectations as AI demand drives outlook'
        body=("Revenue in the three months ended June 30 increased 93% year over year, totaling $1.94 billion, compared with the $1.801 billion that analysts were expecting. "
              "Palantir blew past Wall Street's financial targets in its second quarter and forecast strong growth in the coming months, sending its stock surging 13% in after-hours trading on Monday. "
              "The company said demand for its artificial intelligence software remained strong across commercial and government customers.")
        url='https://www.reuters.com/technology/palantir/'
        candidate={'discovery_title':title,'source_url':url,'publisher_url':'https://reuters.com','source_name':'Reuters','event_date':'2026-12-04','lookback_days':10,'qualification_tier':'A','priority':90,'discovery_date_unverified':True,'discovery_as_of':'2026-12-04','discovery_provider':'gdelt_doc'}
        for published in ('','2026-11-01','2026-12-05','2026-12-03'):
            doc=grounding.SourceDocument(url,url,title,'',body,'fixture',published_date=published)
            row,result=grounding.ground_candidate(candidate,domain='market',fetcher=lambda *a,**kw:doc)
            if published=='2026-12-03':
                self.assertTrue(result.accepted,result.reason)
                self.assertEqual(row['event_date'],published)
            else:
                self.assertIsNone(row)
                self.assertIn('verified publisher publication date',result.reason)

    def test_legacy_sec_nonfinancial_fy_and_unavailable_rows_do_not_shadow(self):
        old=pd.DataFrame([{'Ticker':'MET','Revenue':2.559e9,'Revenue FY':2.436e9,'Revenue Growth':.12,'CapEx':2.,'CapEx FY':2025,'EDGAR Status':'OK'},
                          {'Ticker':'FANUY','Revenue':9e11,'Revenue FY':2025,'EDGAR Status':'Unavailable'},
                          {'Ticker':'AAPL','Revenue':1e11,'Revenue FY':2025,'CapEx':1e9,'CapEx FY':2025,'EDGAR Status':'OK'}])
        restored=edgar.edgar_archive_rows_to_dict(old)
        self.assertTrue(pd.isna(restored['MET']['Revenue']))
        self.assertTrue(pd.isna(restored['FANUY']['Revenue']))
        self.assertEqual(restored['AAPL']['Revenue'],1e11)

    def test_capex_growth_does_not_compare_incompatible_concepts(self):
        company={'facts':{'us-gaap':{'Revenues':unit([annual('2024-01-01','2024-12-31',100,'2025-02-01'),annual('2025-01-01','2025-12-31',120,'2026-02-01')]),
                'PaymentsToAcquirePropertyPlantAndEquipment':unit([annual('2025-01-01','2025-12-31',20,'2026-02-01')]),
                'PaymentsToAcquireProductiveAssets':unit([annual('2024-01-01','2024-12-31',10,'2025-02-01'),annual('2025-01-01','2025-12-31',40,'2026-03-01')])}}}
        with patch.object(facts,'market_date',return_value=DAY):
            r=facts.extract_company_metrics(company)
        self.assertEqual(r['CapEx'],20)
        self.assertTrue(pd.isna(r['CapEx Growth']))

    def test_future_annual_period_rejected(self):
        company={'facts':{'us-gaap':{'Revenues':unit([annual('2025-01-01','2025-12-31',100,'2026-02-01'),annual('2026-01-01','2026-12-31',900,'2027-02-01')])}}}
        with patch.object(facts,'market_date',return_value=DAY):
            result=facts.extract_company_metrics(company)
        self.assertEqual(result['Revenue'],100.)

    def test_invalid_ticker_mapping_rejected(self):
        response=Mock();response.json.return_value={'0':{'ticker':'A','cik_str':''},'1':{'ticker':'B','cik_str':0},'2':{'ticker':'C','cik_str':-1},'3':{'ticker':'D','cik_str':123}}
        with patch.object(client.requests,'get',return_value=response):
            result=client.load_ticker_cik_map()
        self.assertEqual(result,{'D':'0000000123'})

    def test_keyless_fred_request_shared_within_transaction(self):
        response=Mock(content=b'observation_date,A,B\n2026-12-03,1,2\n')
        with patch.object(official,'_fred_api_key',return_value=''),patch.object(official.requests,'get',return_value=response) as get,acquisition_scope():
            first=official.fetch_fred_series_batch(['A','B'])
            second=official.fetch_fred_series_batch(['B','A'])
            self.assertEqual(first.network_requests,1)
            self.assertEqual(second.network_requests,0)
            pd.testing.assert_frame_equal(first['A'],second['A'])
        get.assert_called_once()

    def test_publisher_page_shared_only_within_refresh(self):
        with patch.object(grounding,'_fetch_html',return_value=('text','https://publisher.example','')) as fetch:
            with acquisition_scope():
                grounding._request_html('https://publisher.example')
                grounding._request_html('https://publisher.example')
            grounding._request_html('https://publisher.example')
        self.assertEqual(fetch.call_count,2)

    def test_missing_financial_currency_or_filing_check_is_partial(self):
        for key in ('financial_currency_failures','filing_check_failed_tickers'):
            self.assertEqual(_node_outcome({'source_mode':'live_complete',key:['EXAMPLE']},attempted_live=True)[0],'partial')


if __name__=='__main__':
    unittest.main(verbosity=2)
