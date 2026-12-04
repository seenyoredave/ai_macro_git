"""Offline contract tests. Inline markup is reconstructed, not a raw SEC capture.
Published SEC R41 reports (CIK 1652044, accession suffixes 48, 71, 84)
verify the 2026 segment concept, dimension and amounts. No live requests.
Run from repository root: python helpers/commercialization_acquisition_smoke_test.py
"""
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main, mock
import sys
import pandas as pd
from bs4 import BeautifulSoup
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loaders import commercialization_loader as c

DATES = [date(2026,3,31), date(2026,6,30), date(2026,9,30)]
AMOUNTS = [(462.3,467.6),(513.9,519.5),(560.8,567.7)]
URLS = [f'https://www.sec.gov/Archives/edgar/data/1652044/000165204426000{n}/goog-{d:%Y%m%d}.htm' for n,d in zip(('048','071','084'),DATES)]
MS = 'https://www.microsoft.com/en-us/investor/earnings/fy-2026-q4/press-release-webcast'
OLD_MS = MS.replace('q4','q3')
OLD_A = 'https://blog.google/company-news/inside-google/message-ceo/alphabet-earnings-q2-2026'
PRE_A = OLD_A.replace('q2-2026','q4-2025')
BACKLOG = c.PARSER_CONTRACTS['alphabet_q2'][0]
SEATS = c.PARSER_CONTRACTS['microsoft_copilot_seats'][0]


def inline_filing(period, cloud, total, *, issuer='0001652044', extra=''):
    def context(name, member='', instant=period):
        seg = f'<xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">{member}</xbrldi:explicitMember></xbrli:segment>' if member else ''
        return f'<xbrli:context id="{name}"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">{issuer}</xbrli:identifier>{seg}</xbrli:entity><xbrli:period><xbrli:instant>{instant}</xbrli:instant></xbrli:period></xbrli:context>'
    def fact(name, value):
        return f'<ix:nonFraction name="us-gaap:RevenueRemainingPerformanceObligation" contextRef="{name}" unitRef="usd" format="ixt:num-dot-decimal" scale="9" decimals="-8">{value}</ix:nonFraction>'
    html = (context('cloud','goog:GoogleCloudMember') + context('total') + context('other','goog:EquityMethodInvesteeMember') + context('prior','goog:GoogleCloudMember', date(2025,12,31)) + '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>' + fact('cloud',cloud) + fact('total',total) + fact('other',16.8) + fact('prior',240) + extra)
    return BeautifulSoup(html,'html.parser')


def row(key,value,period,url):
    return {**dict(zip(c.KEY_COLUMNS,key)), 'Value':value,'Unit':'USD billions' if key==BACKLOG else 'million paid seats','Observation Date':period,'Source URL':url,'Notes':'Test retained observation','Retrieved':'2026-08-01'}


def history():
    return c._normalize(pd.DataFrame([row(BACKLOG,240,'2025-12-31',PRE_A),row(BACKLOG,514,'2026-06-30',OLD_A),row(SEATS,20,'2026-03-31',OLD_MS)]))


def discover(provider):
    return (URLS,[]) if provider=='Alphabet' else ([MS],[]) if provider=='Microsoft' else ([],[])


def page(provider,url):
    if url in URLS:
        i=URLS.index(url)
        return inline_filing(DATES[i],*AMOUNTS[i]),url
    body = {'Microsoft': 'FY26 Q4. Microsoft 365 Copilot reached over 30 million paid seats.' if url==MS else 'FY26 Q3. Microsoft 365 Copilot reached over 20 million paid seats.', 'Alphabet':'Q2 2026 earnings call. Google Cloud backlog was $514 billion.'}[provider]
    if url==PRE_A: body='Q4 2025 earnings call. Google Cloud backlog was $240 billion.'
    return BeautifulSoup('<main>'+body+' Synthetic non-metric text. '*15+'</main>','html.parser'),url


class CommercializationTests(TestCase):
    def test_reported_segment_contract(self):
        for d,(cloud,total) in zip(DATES,AMOUNTS):
            self.assertEqual(c._sec_backlog(inline_filing(d,cloud,total),d),cloud)

    def test_scope_date_currency_and_issuer(self):
        soup=inline_filing(DATES[2],*AMOUNTS[2]);self.assertIsNone(c._sec_backlog(soup,DATES[1]));self.assertIsNone(c._sec_backlog(soup,date(2025,12,31)))
        self.assertIsNone(c._sec_backlog(inline_filing(DATES[2],*AMOUNTS[2],issuer='123'),DATES[2]))
        for old,new in [('goog:GoogleCloudMember','goog:OtherMember'),('iso4217:USD','iso4217:EUR')]:
            self.assertIsNone(c._sec_backlog(BeautifulSoup(str(soup).replace(old,new),'html.parser'),DATES[2]))

    def test_invalid_and_conflicting_facts_rejected(self):
        for cloud,total in [(600,500),(-5,500),(0,500)]:
            with self.assertRaises(ValueError): c._sec_backlog(inline_filing(DATES[2],cloud,total),DATES[2])
        soup=inline_filing(DATES[2],*AMOUNTS[2]);fact=soup.find('ix:nonfraction');fact.insert_after(BeautifulSoup(str(fact).replace('560.8','560.9'),'html.parser'))
        with self.assertRaises(ValueError): c._sec_backlog(soup,DATES[2])
        soup=inline_filing(DATES[2],*AMOUNTS[2]);soup.find('ix:nonfraction')['format']='ixt:num-comma-decimal'
        with self.assertRaises(ValueError): c._sec_backlog(soup,DATES[2])

    def test_paid_seat_scope(self):
        parse=lambda s:c._parse_contract('microsoft_copilot_seats',s)[SEATS]
        self.assertEqual(parse('Microsoft 365 Copilot reached over 30 million paid seats'),30)
        self.assertEqual(parse('over 30 million paid Microsoft 365 Copilot seats'),30)
        for s in ['GitHub Copilot has 30 million paid seats','Microsoft 365 Copilot reached 30 million monthly active users','Microsoft 365 Copilot reached 30 million paid seats. 31 million paid Microsoft 365 Copilot seats.','We are not updating the seat count this quarter.']:
            self.assertIsNone(parse(s))
        self.assertEqual(c._release_period('Microsoft',MS,'Earnings Release FY26 Q4'),DATES[1])

    def test_discovery_preserves_structured_budget(self):
        links=''.join(f'<a href="https://abc.xyz/investor/events/event-details/2026/2026-Q3-Earnings-Call-test{i}/default.aspx">link</a>' for i in range(30))
        with mock.patch.object(c,'_page',return_value=(BeautifulSoup(links,'html.parser'),'https://abc.xyz/')), mock.patch.object(c,'_alphabet_sec_urls',return_value=URLS):
            urls,errors=c._discover('Alphabet')
        self.assertEqual(urls[:3],URLS);self.assertLessEqual(len(urls),12);self.assertFalse(errors)

    def test_history_reconciliation_and_reuse(self):
        old=history()
        with mock.patch.object(c,'_discover',side_effect=discover),mock.patch.object(c,'_page',side_effect=page):
            updated,errors,reports,n=c._refresh_history(old,pd.DataFrame())
        self.assertEqual(n,4)
        self.assertFalse(any(k.startswith(('Alphabet:','Microsoft:')) for k in errors),errors)
        for r in old.to_dict('records'):
            prior=updated.loc[(updated['Source URL']==r['Source URL']) & (updated['Observation Date']==r['Observation Date'])]
            self.assertEqual(len(prior),1);self.assertEqual(prior.iloc[0]['Value'],r['Value']);self.assertEqual(prior.iloc[0]['Retrieved'],r['Retrieved'])
        q2=updated.loc[(updated['Metric']=='Backlog')&(updated['Observation Date']=='2026-06-30')]
        self.assertEqual(sorted(q2['Value']),[513.9,514]);self.assertEqual(c._latest(q2).iloc[0]['Value'],513.9)
        latest=c._latest(updated).set_index('Metric');self.assertEqual(latest.loc['Backlog','Value'],560.8);self.assertEqual(latest.loc['Paid seats','Value'],30)
        self.assertNotIn(' / '.join(SEATS),c._retained_only_metrics(latest.reset_index()))
        with mock.patch.object(c,'_discover',side_effect=discover),mock.patch.object(c,'_page',side_effect=page) as fetch:
            again,errors,reports,n=c._refresh_history(updated,pd.DataFrame())
        self.assertEqual(n,0);pd.testing.assert_frame_equal(again,updated);self.assertEqual(reports['Alphabet']['discovered_pages_reused'],3);self.assertFalse(any(call.args[1] in URLS for call in fetch.call_args_list))

    def test_no_narrative_substitution_when_sec_fails(self):
        url=OLD_A.replace('q2-2026','q3-2026')
        def unavailable(provider): return ([url],['Alphabet SEC submissions: unavailable']) if provider=='Alphabet' else ([],[])
        def release(provider,u):
            if u==url: return BeautifulSoup('<main>Q3 2026 earnings call. Google Cloud backlog was $561 billion. '+ 'test text '*20+'</main>','html.parser'),u
            return page(provider,u)
        with mock.patch.object(c,'_discover',side_effect=unavailable),mock.patch.object(c,'_page',side_effect=release):
            updated,errors,reports,n=c._refresh_history(history(),pd.DataFrame())
        self.assertEqual(c._latest(updated).set_index('Metric').loc['Backlog','Value'],514);self.assertIn('Alphabet:structured_discovery',errors)

    def test_conflict_preserves_existing(self):
        old=history();old.loc[old['Value']==514,'Value']=500
        with mock.patch.object(c,'_discover',side_effect=discover),mock.patch.object(c,'_page',side_effect=page):
            updated,errors,reports,n=c._refresh_history(old,pd.DataFrame())
        self.assertIn('Alphabet:Backlog:2026-06-30',errors);self.assertEqual(updated.loc[(updated['Metric']=='Backlog')&(updated['Observation Date']=='2026-06-30'),'Value'].tolist(),[500])

    def test_persistence_and_reader(self):
        loader=getattr(c.load_commercialization_data,'__wrapped__',c.load_commercialization_data)
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/'ledger.csv';old=history();old.to_csv(p,index=False);raw=p.read_bytes()
            with mock.patch.object(c,'LEDGER_PATH',p),mock.patch.object(c,'MANIFEST_PATH',Path(tmp)/'manifest.csv'),mock.patch.object(c,'_discover',side_effect=discover),mock.patch.object(c,'_page',side_effect=page),mock.patch.object(c,'repository_writes_enabled',return_value=True),mock.patch.object(c,'atomic_write_csv',side_effect=OSError('fixture write failure')):
                result=loader(force_refresh=True,allow_live=True)
            self.assertEqual(result['source_mode'],'retained_fallback');self.assertEqual(result['load_report']['updated_metrics'],0);self.assertIn('persistence',result['load_report']['errors']);self.assertEqual(p.read_bytes(),raw);self.assertEqual(result['summary']['alphabet_cloud_backlog_b'],514)
            with mock.patch.object(c,'LEDGER_PATH',p),mock.patch.object(c,'MANIFEST_PATH',Path(tmp)/'manifest.csv'),mock.patch.object(c,'_discover',side_effect=AssertionError('reader network')):
                self.assertEqual(loader(force_refresh=True,allow_live=False)['source_mode'],'retained')

if __name__=='__main__': main(verbosity=2)
