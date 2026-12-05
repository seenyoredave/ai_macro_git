"""Offline regression checks for release 3.0.9.3. No API or archive writes."""
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock
import sys, json, unittest, re
import numpy as np
import pandas as pd

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
from loaders import edgar_facts as facts, edgar_loader as loader, edgar_archive as archive, market_currency as fx
from loaders.edgar_observations import reconcile_edgar_payload, provenance
from loaders import current_context_discovery as discovery, current_context_grounding as grounding
from loaders.news_discovery_sources import syndicated_identity, feed_items, unwrap_bing
from config.current_context_policy import assess_source
from analytics.read_models import GeneratedEditorialSynthesis
from analytics.read_validation import validate_editorial_synthesis
from analytics.read_evidence import evidence_fact_index
from analytics.editorial_numeric_claims import repair_failed_passages

DAY=date(2026,12,5)
ATTEMPT=ROOT/'openai_artifacts/attempts/20261205T170339858910Z_e88e6f46_7582c12b.json'

def annual(year,value,unit='USD',form='10-K',filed=None):
    return dict(start=f'{year}-01-01',end=f'{year}-12-31',val=value,filed=filed or f'{year+1}-02-01',fy=year,fp='FY',form=form,accn=f'fixture-{year}')

def concept(rows,unit='USD'):
    return {'units':{unit:rows}}

def fixture(revenue,capex=(),unit='USD',form='10-K'):
    return {'cik':1394832,'facts':{'us-gaap':{'Revenues':concept(revenue,unit),
               'PaymentsToAcquirePropertyPlantAndEquipment':concept(capex,unit)}}}

class ReleaseTests(unittest.TestCase):
    def test_internal_version(self):
        self.assertRegex((ROOT/'ai_macro.py').read_text(),r'(?m)^APP_VERSION = "v3\.0\.9\.6"$')

    def test_annual_foreign_sec_filing_date_and_native_growth(self):
        rates=pd.DataFrame({'date':[date(2025,2,1),date(2026,2,1),date(2026,12,4)],
                            'value':[.75,.70,.90],'source':['fixture']*3,'source_conflict':[False]*3})
        payload=fixture([annual(2024,100,'CAD'),annual(2025,120,'CAD',form='6-K')],
                        [annual(2024,10,'CAD'),annual(2025,15,'CAD',form='6-K')],'CAD')
        with patch.object(facts,'market_date',return_value=DAY),patch.object(fx,'_fx_history',return_value=(rates,[])):
            out=facts.extract_company_metrics(payload)
        self.assertAlmostEqual(out['Revenue'],84.)
        self.assertAlmostEqual(out['Revenue Growth'],.2)
        self.assertAlmostEqual(out['CapEx'],10.5)
        self.assertAlmostEqual(out['CapEx Growth'],.5)
        p=provenance(out)['Revenue']
        self.assertEqual(p['native_amount'],120.)
        self.assertEqual(p['filing_date'],'2026-02-01')
        self.assertEqual(p['fx_date'],'2026-02-01')
        self.assertEqual(p['date_basis'],'SEC_filing_publication_date')

    def test_stale_annual_value_is_available_and_future_filing_is_not(self):
        payload=fixture([annual(2023,100),annual(2025,999,filed='2026-12-06')])
        with patch.object(facts,'market_date',return_value=DAY):
            out=facts.extract_company_metrics(payload)
        self.assertEqual(out['Revenue'],100.)
        self.assertGreater(provenance(out)['Revenue']['period_age_days'],550)

    def test_capex_without_revenue_preserved(self):
        with patch.object(facts,'market_date',return_value=DAY):
            out=facts.extract_company_metrics(fixture([],[annual(2025,25)]))
        self.assertTrue(pd.isna(out['Revenue']))
        self.assertEqual(out['CapEx'],25.)
        self.assertTrue(out['EDGAR Status'].startswith('Partial'))
        out.update({'CIK':1394832,'EDGAR Source':'SEC Live'})
        self.assertTrue(archive.is_archive_eligible_edgar_payload(out))

    def test_same_current_revenue_other_concept_can_supply_growth(self):
        payload=fixture([annual(2025,120)])
        payload['facts']['us-gaap']['SalesRevenueNet']=concept([annual(2024,100),annual(2025,120)])
        with patch.object(facts,'market_date',return_value=DAY):
            out=facts.extract_company_metrics(payload)
        self.assertAlmostEqual(out['Revenue Growth'],.2)
        self.assertEqual(provenance(out)['Revenue']['growth']['basis'],'same_native_amount_alternate_revenue_concept')

    def test_rtx_uctt_reconciliation_and_different_periods(self):
        for ticker,cik,rev,cap,growth,cg,end in [('RTX',101829,88603000000.,2627000000.,.0974138571676286,.0007619047619047,'2025-12-31'),('UCTT',1275014,2054000000.,50300000.,-.0207856598016781,-.2078740157480315,'2025-12-26')]:
            prior={'CIK':cik,'Revenue':rev,'CapEx':cap,'Revenue Growth':growth,'CapEx Growth':cg,'Revenue FY':2025,'CapEx FY':2025,'EDGAR Status':'OK','EDGAR Archive Date':'2026-12-04','EDGAR Source':'Archive Fallback'}
            live={**prior,'Revenue Growth':np.nan,'Revenue Period End':end,'CapEx Period End':end,'CapEx Concept':'PaymentsToAcquirePropertyPlantAndEquipment','EDGAR Source':'SEC Live'}
            fixed,actions,count=reconcile_edgar_payload(live,prior)
            self.assertEqual(count,2); self.assertAlmostEqual(fixed['Revenue Growth'],growth)
            self.assertEqual(fixed['Revenue Period End'],end); self.assertEqual(fixed['EDGAR Source'],'SEC Live')
            self.assertTrue(any(a['field']=='Revenue Growth' for a in actions))
            changed={**live,'Revenue FY':2026,'Revenue Period End':'2026-11-30'}
            fixed,_,_=reconcile_edgar_payload(changed,prior)
            self.assertTrue(pd.isna(fixed['Revenue Growth']))
            changed={**live,'Revenue':rev+1e9}
            fixed,_,_=reconcile_edgar_payload(changed,prior)
            self.assertTrue(pd.isna(fixed['Revenue Growth']))

    def test_legacy_and_live_provenance_round_trip(self):
        with patch.object(facts,'market_date',return_value=DAY):
            out=facts.extract_company_metrics(fixture([annual(2025,120)],[annual(2025,15)]))
        out.update({'CIK':1394832,'EDGAR Source':'SEC Live'})
        snapshot=loader.build_edgar_archive_snapshot({'S':pd.DataFrame({'Ticker':['ATS']})},{'ATS':out})
        self.assertIn('EDGAR Field Provenance',snapshot)
        restored=archive.edgar_archive_rows_to_dict(snapshot)['ATS']
        self.assertEqual(provenance(restored),provenance(out))
        self.assertEqual(str(restored['Revenue Period End']),'2025-12-31')
        from archive.archive_reader import EDGAR_REQUIRED_COLUMNS
        for field in ('EDGAR Field Provenance','Revenue Period End','CapEx Period End','Revenue Concept','CapEx Concept'):
            self.assertIn(field,EDGAR_REQUIRED_COLUMNS)

    def test_syndication_identity_and_exclusions(self):
        html='''<html><script type="application/ld+json">{"@type":"NewsArticle","author":{"name":"Reuters"},"publisher":{"name":"Yahoo Finance"},"datePublished":"2026-12-04"}</script><article><div class="byline">Reuters</div><p>NEW YORK (Reuters) - Nvidia announced a major AI chip investment.</p></article></html>'''
        self.assertEqual(syndicated_identity(html,'https://finance.yahoo.com/news/example.html')[0],'Reuters')
        self.assertEqual(syndicated_identity(html,'https://www.aol.com/news/example.html')[0],'Reuters')
        self.assertEqual(syndicated_identity(html,'https://www.msn.com/en-us/money/example')[0],'Reuters')
        fake='<article><p>Reuters reported that Nvidia announced an investment.</p></article>'
        self.assertIsNone(syndicated_identity(fake,'https://finance.yahoo.com/news/example.html'))
        self.assertIsNone(syndicated_identity(html,'https://unrelated.example/news/'))
        self.assertFalse(assess_source('Associated Press','https://apnews.com','https://www.msn.com/news/example').auto_eligible)
        self.assertTrue(assess_source('Yahoo Finance','https://finance.yahoo.com','https://finance.yahoo.com/news/example').auto_eligible)
        self.assertFalse(assess_source('Yahoo Finance','','https://unrelated.example/news').auto_eligible)

    def test_index_wrappers_and_feed_metadata(self):
        self.assertEqual(unwrap_bing('https://www.bing.com/news/apiclick.aspx?url=https%3A%2F%2Fwww.reuters.com%2Fexample'), 'https://www.reuters.com/example')
        rss=b'<rss><channel><item><title>Nvidia announces AI investment</title><link>https://www.reuters.com/example</link><pubDate>Fri, 04 Dec 2026 12:00:00 GMT</pubDate><source url="https://www.reuters.com">Reuters</source></item></channel></rss>'
        with patch.object(discovery,'_fetch_bytes',return_value=(rss,'')):
            for provider in ('google_news','bing_news','yahoo_finance'):
                rows,error=feed_items(discovery,'AI',provider=provider,days=10,url='https://example.invalid/rss')
                self.assertFalse(error,provider); self.assertEqual(len(rows),1,provider)
                self.assertTrue(rows[0]['discovery_date_unverified']); self.assertEqual(rows[0]['provider'],provider)

    def test_archived_editorial_replay_and_adversarial_repair(self):
        if not ATTEMPT.is_file():self.skipTest("previous local editorial artifact is not available")
        attempt=json.loads(ATTEMPT.read_text())
        original=GeneratedEditorialSynthesis.model_validate(attempt['generated_output']['editorial_synthesis'])
        packets=attempt['evidence_packets']
        args=dict(briefing=attempt['editorial_briefing'],candidate_domains=attempt['candidate_domains'],bootstrap=attempt['bootstrap'])
        valid=validate_editorial_synthesis(original,packets,**args)
        self.assertTrue(valid['passed'],valid)
        bad=original.model_copy(deep=True)
        bad.macro_read.paragraphs[0].text=bad.macro_read.paragraphs[0].text.replace('just above 80% in both industries','just above 85% in both industries',1)
        rejected=validate_editorial_synthesis(bad,packets,**args)
        self.assertFalse(rejected['passed'])
        repaired,log=repair_failed_passages(bad,evidence_fact_index(packets),rejected)
        self.assertIsNotNone(repaired); self.assertEqual(len(log),1)
        self.assertTrue(validate_editorial_synthesis(repaired,packets,**args)['passed'])
        self.assertEqual(repaired.domain_reads,original.domain_reads)
        self.assertEqual(repaired.macro_read.paragraphs[1:],original.macro_read.paragraphs[1:])
        bad=original.model_copy(deep=True)
        bad.macro_read.paragraphs[0].text=bad.macro_read.paragraphs[0].text.replace('with capacity utilization just above 80% in both industries','with automotive capacity utilization just above 80%',1)
        rejected=validate_editorial_synthesis(bad,packets,**args)
        self.assertFalse(rejected['passed'])
        self.assertIsNone(repair_failed_passages(bad,evidence_fact_index(packets),rejected)[0])

if __name__=='__main__': unittest.main(verbosity=2)
