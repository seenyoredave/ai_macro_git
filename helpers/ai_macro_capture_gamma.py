#!/usr/bin/env python3
"""Read-only source capture for AI Macro's v3.0.8.8 acquisition repairs.
Run from the project root. No application execution, writes to the repository,
Git, paid API calls, credentials export, or unverified TLS connections.
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timezone
import hashlib
from html.parser import HTMLParser
import importlib.metadata
import json
import os
from pathlib import Path
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler
from zipfile import ZipFile, ZIP_DEFLATED

SEC_INDEX = 'https://www.sec.gov/data-research/investment-management-data'
SEC_BASE = 'https://www.sec.gov/files/investment/'
WSIB_INDEX = 'https://www.sib.wa.gov/reports.html'
CALPERS = 'https://www.calpers.ca.gov/investments/about-investment-office/investment-organization/pep-fund-performance'
CALPERS_ALTERNATES = (CALPERS + '-print', CALPERS.replace('www.calpers.ca.gov/', 'www3.calpers.ca.gov/a/'), CALPERS.replace('www.calpers.ca.gov/', 'www3.calpers.ca.gov/a/')+'-print')
INDEXES = {'acg': 'https://www.acg.org/news-media-brands/press-releases-acg-news', 'kpmg': 'https://kpmg.com/xx/en/media/press-releases.html'}
SEEDS = {'acg': (
 'https://www.acg.org/news-trends/news/gf-data-reports-show-steady-middle-market-deal-flow-amid-more-selective',
 'https://www.acg.org/news-trends/news/gf-data-reports-show-stronger-financing-markets-fueled-ma-gains-q1',
 'https://www.acg.org/news-trends/news/gf-data-releases-q4-2025-ma-and-leverage-reports',
 'https://www.acg.org/news-trends/news/gf-data-releases-q3-2025-ma-and-leverage-reports',
 'https://www.acg.org/news-trends/news/gf-data-releases-q2-2025-ma-and-leverage-reports'),
 'kpmg': (
 'https://kpmg.com/xx/en/media/press-releases/2026/07/global-pe-market-shows-resilience-with-over-1-trillion-in-pe-investment-in-first-half-of-2026.html',
 'https://kpmg.com/xx/en/media/press-releases/2025/07/global-pe-investment-slows-sharply-amid-rising-geopolitical-and-trade-uncertainty.html')}
MERCER = 'https://mercercapital.com/insights/newsletters/middle-market-transaction-update-newsletter/middle-market-transaction-update-spring-2026/'
FEEDS = (
 'https://datacenterrichness.substack.com/feed',
 'https://abnormalreturns.com/feed', 'https://www.techmeme.com/feed.xml',
 'https://www.federalreserve.gov/feeds/press_monetary.xml',
 'https://www.sec.gov/news/pressreleases.rss',
 'https://news.google.com/rss/search?q=data+center+financing+when%3A10d&hl=en-US&gl=US&ceid=US%3Aen',
)
HOSTS = {'www.sec.gov','sec.gov','www.sib.wa.gov','www.calpers.ca.gov','www3.calpers.ca.gov','calpers.ca.gov','www.acg.org','acg.org','kpmg.com','mercercapital.com','www.mercercapital.com','datacenterrichness.substack.com','abnormalreturns.com','www.abnormalreturns.com','www.techmeme.com','techmeme.com','www.federalreserve.gov','federalreserve.gov','news.google.com'}
LOCAL = (
 'ai_macro.py','requirements.txt','loaders/pe_industry_pipeline.py','loaders/pe_industry_parsers.py','loaders/private_capital_loader.py','analytics/private_capital.py','analytics/pe_us_conditions.py',
 'loaders/current_context_discovery.py','loaders/current_context_news.py','loaders/current_context_daily.py','loaders/current_context_grounding.py','loaders/current_context_registry.py','config/current_context_policy.py',
 'automation/research_refresh.py','automation/refresh_graph.py','automation/pe_retrieval.py','config/deployment.py','helpers/atomic_io.py','helpers/pe_industry_pipeline_smoke_test.py','helpers/private_capital_refresh_smoke_test.py','helpers/current_context_deterministic_nlg_smoke_test.py',
 'data/refresh_graph_state.json','data/current_context_refresh_manifest.json','data/private_capital/pe_industry_sec.csv','data/private_capital/pe_industry_kpmg.csv','data/private_capital/pe_industry_acg.csv','data/private_capital/wsib_metadata.json','data/private_capital/wsib_fund_performance.csv','data/private_capital/calpers_metadata.json','data/private_capital/calpers_fund_performance.csv','data/private_capital/metadata.json','data/private_capital/fund_performance.csv',
 'seeds/pe_conditions/pe_industry_sec.csv','seeds/pe_conditions/pe_industry_acg.csv',
)
MAX_BYTES = 32 * 1024 * 1024
MAX_TOTAL = 250 * 1024 * 1024


def now():
    return datetime.now(timezone.utc).isoformat()


def allowed(url):
    p = urlparse(url)
    return p.scheme == 'https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            raise ValueError('Redirect outside approved HTTPS hosts')
        # Don't send SEC contact identity to a different publisher.
        if urlparse(req.full_url).hostname != urlparse(newurl).hostname and urlparse(req.full_url).hostname in {'www.sec.gov','sec.gov'} and urlparse(newurl).hostname not in {'www.sec.gov','sec.gov'}:
            raise ValueError('SEC redirected outside SEC hosts')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.href = None; self.parts = []; self.items = []
    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.href = dict(attrs).get('href'); self.parts = []
    def handle_data(self, data):
        if self.href: self.parts.append(data)
    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            self.items.append((' '.join(' '.join(self.parts).split()), self.href))
            self.href = None; self.parts = []


def links(body, base):
    parser = Links(); parser.feed(body.decode('utf-8', errors='replace'))
    return [(label, urljoin(base, href)) for label, href in parser.items if allowed(urljoin(base,href))]


def news_agent(root):
    # Read only a constant from checked-out Python source, never execute it.
    import ast
    try:
        tree=ast.parse((root/'loaders/current_context_news.py').read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(t,ast.Name) and t.id=='NEWS_USER_AGENT' for t in node.targets):
                value=ast.literal_eval(node.value)
                if isinstance(value,str) and value: return value
    except (OSError,ValueError,SyntaxError): pass
    return 'AI Macro public research'


class Capture:
    def __init__(self,z,root,*,openers=None):
        self.z=z; self.root=root; self.records=[]; self.cache={}; self.total=0
        self.openers = openers or {'system': build_opener(SafeRedirect(),HTTPSHandler(context=ssl.create_default_context()))}
        if openers is None:
            try:
                import certifi
                self.openers['certifi'] = build_opener(SafeRedirect(),HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
            except (ImportError,OSError): pass
        self.sec_agent = os.environ.get('SEC_USER_AGENT','').strip()
        if not self.sec_agent:
            # Only the named contact setting is read; it is never archived or printed.
            try:
                import tomllib
                for p in (root/'.streamlit/secrets.toml', Path.home()/'.streamlit/secrets.toml'):
                    if p.is_file():
                        value=tomllib.loads(p.read_text()).get('SEC_USER_AGENT')
                        if isinstance(value,str) and value.strip():
                            self.sec_agent=value.strip(); break
            except (OSError,ValueError): pass
        self.news_agent=news_agent(root)

    def get(self,url,group,kind='html',*,trust='system',profile='industry'):
        key=(url,trust,profile)
        if key in self.cache: return self.cache[key]
        ident=f'{len(self.records)+1:03d}'
        rec={'url':url,'group':group,'kind':kind,'trust':trust,'profile':profile,'retrieved_at_utc':now(),'ok':False}
        self.records.append(rec); self.cache[key]=b''
        if not allowed(url) or trust not in self.openers:
            rec['error']='Unapproved URL or unavailable verified trust store'; return b''
        ua = {'industry':'AI Macro PE research (public disclosure retrieval)','pension':'AI Macro research refresh (public investment disclosures)','news':self.news_agent}[profile]
        if profile=='industry' and urlparse(url).hostname in {'sec.gov','www.sec.gov'}:
            ua=self.sec_agent or ua
        req=Request(url,headers={'User-Agent':ua,**({'Accept':'text/html,application/pdf,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*'} if profile=='industry' else {})})
        body=b''
        try:
            if urlparse(url).hostname in {'sec.gov','www.sec.gov'}: time.sleep(.3)
            try:
                response=self.openers[trust].open(req,timeout=35)
            except HTTPError as exc:
                response=exc
            with response:
                rec.update(status=int(response.getcode()),final_url=response.geturl(),content_type=response.headers.get('Content-Type',''))
                if not allowed(response.geturl()): raise ValueError('Unapproved response origin')
                body=response.read(MAX_BYTES+1)
            if len(body)>MAX_BYTES or self.total+len(body)>MAX_TOTAL: raise ValueError('Capture size limit exceeded')
            if body:
                path=f'sources/{group}/{ident}.{kind if rec["status"]==200 else "error"}'
                self.z.writestr(path,body); self.total+=len(body)
                rec.update(path=path,bytes=len(body),sha256=hashlib.sha256(body).hexdigest())
            if rec['status']!=200: raise ValueError(f'HTTP {rec["status"]}')
            if not body: raise ValueError('Empty response')
            if kind=='pdf' and not body.startswith(b'%PDF'): raise ValueError('Not a PDF')
            if kind=='xlsx' and not body.startswith(b'PK\x03\x04'): raise ValueError('Not a workbook')
            if kind=='xml':
                import xml.etree.ElementTree as ET
                tag=ET.fromstring(body).tag.rsplit('}',1)[-1].lower()
                if tag not in ('rss','feed','rdf'): raise ValueError('Not an RSS or Atom feed')
            rec['ok']=True; self.cache[key]=body
        except Exception as exc:
            # Do not dump request headers, cookies, environment variables or secrets.
            rec['error']=f'{type(exc).__name__}: {exc}'
        print(f"{group:14} {'OK' if rec['ok'] else rec.get('error','FAILED')} {url}",flush=True)
        return self.cache[key]


def collect(c):
    # Exact SEC discovery response, both workbook vintages, and companion reports.
    body=c.get(SEC_INDEX,'sec')
    chosen=[u for label,u in links(body,SEC_INDEX) if 'private fund statistics supporting data' in label.casefold() and urlparse(u).path.lower().endswith('.xlsx')]
    known=[SEC_BASE+'private-funds-statistics-'+q+'-supporting-data.xlsx' for q in ('2025-q4','2026-q1')]
    for u in dict.fromkeys(chosen+known):
        c.get(u,'sec','xlsx')
        if u.endswith('-supporting-data.xlsx'): c.get(u.replace('-supporting-data.xlsx','.pdf'),'sec','pdf')
    # Exact old and dynamically discovered release pages, not selected snippets.
    for source,index in INDEXES.items():
        found=[]
        for label,u in links(c.get(index,source),index):
            text=(label+' '+u).casefold()
            good=('/media/press-releases/20' in u and bool(re.search(r'private.equity|\bpe\b.{0,20}market',text))) if source=='kpmg' else ('/news-trends/news/' in u and ('gf data' in text or 'gf-data' in text))
            if good: found.append(u)
        for u in list(dict.fromkeys((*SEEDS[source],*found)))[:12]: c.get(u,source)
    c.get(MERCER,'mercer')
    # Latest and prior original WSIB reports, with pypdf layout text from user's installation.
    dates={}
    for _,u in links(c.get(WSIB_INDEX,'wsib',profile='pension'),WSIB_INDEX):
        m=re.fullmatch(r'/docs/reports/quarterly/ir(\d{6})\.pdf',urlparse(u).path,re.I)
        if m and urlparse(u).hostname=='www.sib.wa.gov':
            try: d=datetime.strptime(m.group(1),'%m%d%y').date()
            except ValueError: continue
            if d<=date.today(): dates[d]=u
    urls=list(dict.fromkeys([u for _,u in sorted(dates.items(),reverse=True)[:3]]+[urljoin(WSIB_INDEX,'/docs/reports/quarterly/ir'+q+'.pdf') for q in ('063026','033126','123125')]))
    for u in urls:
        pdf=c.get(u,'wsib','pdf',profile='pension')
        if pdf:
            try:
                from pypdf import PdfReader
                from io import BytesIO
                reader=PdfReader(BytesIO(pdf))
                layout='\n\n'.join(f'--- PAGE {i+1} ---\n'+(p.extract_text(extraction_mode='layout',layout_mode_space_vertically=False) or '') for i,p in enumerate(reader.pages))
                c.z.writestr('extracted/wsib/'+Path(urlparse(u).path).stem+'.txt',layout)
            except Exception as exc:
                c.records[-1]['layout_error']=f'{type(exc).__name__}: {exc}'
    # Test the existing TLS path and verified certifi trust separately; never disable validation.
    for u in (CALPERS,*CALPERS_ALTERNATES):
        c.get(u,'calpers',profile='pension')
        if 'certifi' in c.openers: c.get(u,'calpers',trust='certifi',profile='pension')
    # Capture the failing optional feed and independent controls using the application's user agent.
    for u in FEEDS: c.get(u,'context','xml',profile='news')


def write_capture(root,out,*,openers=None):
    root=root.resolve(); out=out.resolve()
    if out.is_relative_to(root): raise ValueError('Output must be outside the repository')
    if not (root/'ai_macro.py').is_file(): raise ValueError('Run from AI Macro project root')
    out.parent.mkdir(parents=True,exist_ok=True)
    with ZipFile(out,'x',compression=ZIP_DEFLATED,compresslevel=5) as z:
        c=Capture(z,root,openers=openers)
        local=[]
        for rel in LOCAL:
            p=root/rel
            if p.is_file() and p.resolve().is_relative_to(root):
                b=p.read_bytes()
                if len(b)<=MAX_BYTES:
                    z.writestr('local/'+rel,b); local.append({'path':rel,'sha256':hashlib.sha256(b).hexdigest(),'bytes':len(b)})
        packages={}
        for name in ('pandas','numpy','pypdf','beautifulsoup4','lxml','openpyxl','requests','certifi','streamlit'):
            try: packages[name]=importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError: packages[name]='not installed'
        collect(c)
        z.writestr('capture_index.json',json.dumps({'created_utc':now(),'records':c.records,'local':local,'packages':packages,'ssl':ssl.OPENSSL_VERSION,'verified_trust_stores':list(c.openers)},indent=2))
    with ZipFile(out) as z:
        if z.testzip(): raise RuntimeError('Archive integrity check failed')
    return c.records


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--output',type=Path)
    args=p.parse_args(); root=Path.cwd()
    out=args.output or Path.home()/'Downloads'/f'AI_Macro_gamma_capture_{datetime.now():%Y%m%d_%H%M%S}.zip'
    records=write_capture(root,out)
    print(f'\nCaptured {sum(r["ok"] for r in records)}/{len(records)} successful responses; all failures recorded.\nUpload: {out.resolve()}')


if __name__=='__main__': main()
