"""Offline checks for the isolated refresh and request accounting contracts."""
from datetime import date
from pathlib import Path
from types import SimpleNamespace
import json
import os
import sys
import unittest
from unittest.mock import Mock, patch
from concurrent.futures import ThreadPoolExecutor

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
import requests
from automation.acquisition_metrics import RequestMetrics, measure_requests, source_diagnostics
from loaders.acquisition_scope import acquisition_scope, acquire
from loaders import adoption_loader as adoption, adoption_depth_loader as depth, census, edgar_loader as edgar


class ReliabilityTests(unittest.TestCase):
    def test_force_does_not_rebuild_current_btos(self):
        n=pd.DataFrame({'Date':pd.to_datetime(['2026-12-03'])})
        s=pd.DataFrame({'Observation Date':pd.to_datetime(['2026-12-03'])})
        with patch.dict(os.environ,{'AI_MACRO_MODE':'automation','AI_MACRO_FORCE_FULL_REFRESH':'true'}), patch.object(adoption.requests,'get') as get, patch.object(adoption.btos_api,'fetch_json') as api:
            result=adoption._refresh_core_btos(n,s,today=date(2026,12,4))
        self.assertEqual(result[2]['acquisition'],'no_release_due');get.assert_not_called();api.assert_not_called()

    def test_fixed_supplement_retained_even_in_full_refresh(self):
        retained=depth._load_retained();self.assertFalse(retained.empty)
        with patch.dict(os.environ,{'AI_MACRO_MODE':'automation','AI_MACRO_FORCE_FULL_REFRESH':'true'}),patch.object(depth.requests,'get') as get:
            result=depth.load_adoption_depth(force_refresh=True,allow_live=True)
        self.assertEqual(result['load_report']['source_mode'],'retained_official');get.assert_not_called()
        pd.testing.assert_frame_equal(result['table'],retained)

    def test_suppression_reporting_is_period_independent(self):
        sector=pd.DataFrame({'Sector Code':['11','21','55'], 'Current AI Use':[float('nan'),15.2,float('nan')], 'Expected AI Use':[float('nan'),18.5,float('nan')]})
        before=sector.copy()
        self.assertEqual(adoption._sector_diagnostics(sector),{'sector_rows':3,'suppressed_current_sectors':['11','55'],'suppressed_expected_sectors':['11','55']})
        pd.testing.assert_frame_equal(sector,before)

    def test_vip_failure_is_safe_and_not_retried(self):
        response=Mock(status_code=503)
        response.raise_for_status.side_effect=requests.HTTPError('https://api.census.gov/?key=private',response=response)
        with patch('loaders.provider_credentials.require_provider_key',return_value='private'),patch('requests.get',return_value=response) as get,acquisition_scope() as scope:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError,'HTTP 503') as caught:census.fetch_public_vip(2024)
                self.assertNotIn('private',str(caught.exception))
            self.assertEqual(scope.summary()['Census'],{'unique':1,'shared':1,'failed':1})
        get.assert_called_once();self.assertEqual(get.call_args.kwargs['timeout'],(10,45))

    def test_network_counts_and_no_secret_emission(self):
        m=RequestMetrics(); url='https://api.eia.gov/v2/electricity/retail-sales/data/?api_key=secret&offset=0'
        for _ in range(2):m.call('requests','GET',url,lambda:Mock(status_code=200))
        m.call('requests','GET',url.replace('offset=0','offset=1'),lambda:Mock(status_code=503))
        for body in ('batch-a','batch-b'):m.call('requests','POST','https://api.bls.gov/publicAPI/v2/timeseries/data/',lambda:Mock(status_code=200),body=body)
        with self.assertRaises(requests.ConnectionError):m.call('requests','GET','https://www.census.gov/',lambda:(_ for _ in ()).throw(requests.ConnectionError('secret')))
        summary=m.summary();self.assertEqual((summary['calls'],summary['duplicate_calls'],summary['errors']),(6,1,2));self.assertNotIn('secret',json.dumps(summary));self.assertNotIn('offset=',json.dumps(summary));self.assertNotIn('batch-a',json.dumps(summary))

    def test_request_wrapper_restores_and_counts_threads(self):
        def fake_send(session,request,**kwargs):return Mock(status_code=200)
        with patch.object(requests.Session,'send',fake_send):
            with measure_requests() as m,ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda _: requests.get('https://api.census.gov/data/timeseries/eits/vip?key=private'),range(3)))
            self.assertIs(requests.Session.send,fake_send)
        self.assertEqual(m.summary()['calls'],3);self.assertEqual(m.summary()['duplicate_calls'],2)

    def test_shared_failure_counts(self):
        with acquisition_scope() as scope:
            fetch=Mock(side_effect=RuntimeError('secret'))
            for _ in range(2):
                with self.assertRaises(RuntimeError):acquire(('SEC','facts','a'),fetch)
            self.assertEqual(scope.summary(),{'SEC':{'unique':1,'shared':1,'failed':1}})
        fetch.assert_called_once()

    def test_edgar_failure_diagnostics(self):
        with patch.object(edgar,'automation_mode',return_value=False),patch.object(edgar,'fetch_company_facts',side_effect=requests.HTTPError('private',response=Mock(status_code=429))):
            _,r=edgar._fetch_live_edgar_subset(['AAA','BBB'],{'AAA':'0000000001'}, {})
        self.assertEqual(r['live_failed_tickers'],['AAA','BBB'])
        self.assertEqual(r['live_failure_details']['AAA'],{'type':'HTTPError','http_status':429,'stage':'companyfacts'})
        self.assertEqual(r['live_failure_details']['BBB']['stage'],'ticker_mapping')
        self.assertNotIn('private',json.dumps(r))

    def test_selected_context_diagnostics(self):
        b=SimpleNamespace(reports={'market':{'edgar':{'live_failed_tickers':['AAA'],'irrelevant':'secret'},'yfinance':{'statements_reused':2}},'current_context':{'fetch_errors':[{'domain':'finance','provider':'example source','query':'secret','error':'HTTP Error 403: Forbidden'}]}})
        r=source_diagnostics(b);self.assertEqual(r['current_context_fetch_failures'],[{'domain':'finance','provider':'example source','http_status':403}]);self.assertNotIn('secret',json.dumps(r));self.assertEqual(r['yfinance']['statements_reused'],2)

    def test_private_equity_diagnostics_remain_available(self):
        pe = {'source':'kpmg','status':'unchanged','unparsed_releases':2,
              'sample_issues':['Off-window release'],'rows':5,'unused':'secret'}
        notice = {'year':2025,'page':3,'message':'Rotated text discovered. Output will be incomplete.'}
        ret = {'source':'cambridge_return','status':'unchanged','pdf_layout_warnings':[notice]}
        b = SimpleNamespace(reports={'pe_industry':{'results':[pe]},'pe_us_liquidity':{'results':[ret]}})
        d = source_diagnostics(b)['private_equity']
        self.assertEqual(d['pe_industry'][0]['sample_issues'],pe['sample_issues'])
        self.assertEqual(d['pe_us_liquidity'][0]['pdf_layout_warnings'],[notice])
        self.assertNotIn('secret',json.dumps(d))

    def test_terminal_summary_retains_complete_status_and_real_failures(self):
        from automation import runner
        from io import StringIO
        from contextlib import redirect_stdout
        status={'run_id':'fixture','paid_calls':{},'phases':{
            'deterministic_refresh':{'acquisition':{'http':{'calls':3512,'errors':34,'by_route':[{'host':'verbose-route-fixture'}]},'source_details':{'private_equity':{'pe_industry':[{'sample_issues':['private-equity-diagnostic-fixture']}]}}},'refresh_graph':{'failed_nodes':[]}},
            'openai':{'validation':{'hard_failures':[{'label':'water.body','message':'Unsupported number','numeric_tokens':['218']}]}},
            'publication':{'read_status':'prior_read_retained'}},
            'errors':[],'warnings':['actual refresh warning'],'changed_paths':['verbose-path-fixture']}
        with patch.object(runner,'write_status') as write, patch.object(runner,'append_run') as append, \
             patch.object(runner,'paid_calls_for_local_date',return_value=1), patch.object(runner,'paid_calls_for_run',return_value=1), \
             patch.object(runner,'request_attempts_for_run',return_value=1), patch.object(runner,'submitted_requests_for_run',return_value=1), \
             redirect_stdout(StringIO()) as console:
            runner._finish(status,result='publish_ready',publish_ready=True)
        write.assert_called_once_with(status); append.assert_called_once_with(status)
        log=console.getvalue()
        for value in ('prior_read_retained','3,512 HTTP operations','34 HTTP errors','water.body','218','actual refresh warning','automation_artifacts/status.json'):
            self.assertIn(value,log)
        for value in ('verbose-route-fixture','verbose-path-fixture','private-equity-diagnostic-fixture'):
            self.assertNotIn(value,log);self.assertIn(value,json.dumps(status))
        self.assertLess(len(log.splitlines()),8)

if __name__=='__main__':unittest.main(verbosity=2)
