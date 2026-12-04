#!/usr/bin/env python3
"""Read-only publisher evidence capture for AI Macro structured-source migration.
Run from the repository root. Output is outside the repository. No app imports,
refreshes, Git writes, API charges, or credential files in the archive.
"""
from __future__ import annotations
import argparse
import getpass
import hashlib
from datetime import datetime, timezone, date, timedelta
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import ssl
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler
from zipfile import ZipFile, ZIP_DEFLATED

GIG = 'https://pub-f870d3776f47481494c1c9936733d6c1.r2.dev/v1/downloads/'
WATER = 'https://www.eia.gov/electricity/data/water/'
PULSE = 'https://pulse-api.internetsociety.org'
PULSE_PAGE = 'https://pulse.internetsociety.org/en/ixp-tracker/country/US/'
NTIA = 'https://utility.arcgis.com/usrsvcs/servers/e2d02c54fda94a0b91c200044d77706b/rest/services/Middle_Mile_Program_Awards_ForTracking_Dashboard/FeatureServer/0'
NTIA_PAGE = 'https://broadbandusa.ntia.gov/news/latest-news/constructing-digital-landscape-highlights-ntias-middle-mile-program'
BTOS = 'https://www.census.gov/hfp/btos/api'
VIP = 'https://api.census.gov/data/timeseries/eits/vip'
HOSTS = {'gigawattmap.com','www.gigawattmap.com',urlsplit(GIG).hostname,'www.eia.gov','eia.gov','pulse.internetsociety.org','pulse-api.internetsociety.org','utility.arcgis.com','broadbandusa.ntia.gov','broadbandusa.ntia.doc.gov','www.census.gov','census.gov','api.census.gov','www2.census.gov'}
MAX_FILE = 32 * 1024 * 1024
MAX_TOTAL = 220 * 1024 * 1024
LOCAL_FILES = ('ai_macro.py','requirements.txt','botreadme.md','automation/research_refresh.py','automation/refresh_graph.py','config/deployment.py','config/load_policy.py','config/market_clock.py','config/debug_config.py','helpers/atomic_io.py','loaders/connectivity_loader.py','loaders/infrastructure_loader.py','loaders/data_center_registry.py','loaders/data_center_inventory_loader.py','loaders/water_loader.py','loaders/adoption_loader.py','loaders/adoption_depth_loader.py','loaders/construction_loader.py','loaders/census.py','helpers/build_infrastructure_ledger.py','helpers/build_universal_data_center_registry.py','helpers/build_water_ledger.py','helpers/connectivity_module_architecture_smoke_test.py','helpers/water_module_architecture_smoke_test.py','helpers/btos_acquisition_smoke_test.py','data/refresh_graph_state.json','data/data_center_locations.csv','data/data_center_construction_history.csv','data/construction_release_calendar.csv','data/adoption_national_history.csv','data/adoption_sector_snapshot.csv','data/adoption_ai_supplement_2026.csv','data/infrastructure/raw/gigawattmap/datacenters.csv','data/infrastructure/derived/gigawatt_verified_us_projects.csv','data/water/source_manifest.csv')
LOCAL_GLOBS = ('water/*.py','data/connectivity/*.csv','data/water/raw/eia/*.xlsx','data/water/raw/usgs/*.xlsx','data/water/derived/*.csv','data/infrastructure/curated/*.csv','data/infrastructure/derived/*.json','data/infrastructure/raw/fractracker/*.csv','rendering/*water*.py','rendering/*connectivity*.py','rendering/*infrastructure*.py','analytics/*water*.py','analytics/*connectivity*.py')

def permitted(url):
    p = urlsplit(url)
    return p.scheme == 'https' and p.hostname in HOSTS and p.port in (None,443) and not p.username and not p.password

class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not permitted(newurl):
            raise ValueError('Redirect outside approved HTTPS hosts')
        if req.has_header('Authorization') and urlsplit(req.full_url).hostname != urlsplit(newurl).hostname:
            raise ValueError('Authenticated request redirected to another host')
        return super().redirect_request(req, fp, code, msg, headers, newurl)

class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.hrefs = []
    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            href = dict(attrs).get('href')
            if href: self.hrefs.append(href)

def water_links(body):
    parser = Links(); parser.feed(body.decode('utf-8','replace'))
    found = {}
    for href in parser.hrefs:
        url = urljoin(WATER, href)
        m = re.search(r'/Cooling_Boiler_Generator_Data_Summary_(\d{4})\.xlsx$',urlsplit(url).path,re.I)
        if m and permitted(url): found[int(m.group(1))] = url
    return found

class Capture:
    def __init__(self, z, token='', opener=None):
        self.z=z; self.token=token; self.records=[]; self.total=0
        self.opener=opener or build_opener(SafeRedirect(), HTTPSHandler(context=ssl.create_default_context()))
    def store(self, name, body):
        if len(body)>MAX_FILE or self.total+len(body)>MAX_TOTAL:
            raise ValueError('Capture size limit exceeded')
        if self.token and self.token.encode() in body:
            raise ValueError('Response contains authentication token; not archived')
        self.z.writestr(name,body); self.total+=len(body)
        return {'path':name,'bytes':len(body),'sha256':hashlib.sha256(body).hexdigest()}
    def get(self, name, url, params=None, *, authenticated=False, accept='*/*'):
        if params: url += '?' + urlencode(params)
        if not permitted(url): raise ValueError('URL outside approved HTTPS hosts')
        if authenticated and urlsplit(url).hostname != urlsplit(PULSE).hostname:
            raise ValueError('Invalid token destination')
        row={'label':name,'url':url,'retrieved_at_utc':datetime.now(timezone.utc).isoformat()}
        self.records.append(row)
        if authenticated and not self.token:
            row['status']='skipped_no_token'; print(name, row['status'],flush=True); return None
        headers={'User-Agent':'AI Macro public-source validation/1.0','Accept':accept}
        if authenticated: headers['Authorization']='Bearer '+self.token
        try:
            try: response=self.opener.open(Request(url,headers=headers),timeout=60)
            except HTTPError as exc: response=exc
            with response:
                row['http_status']=response.getcode(); row['final_url']=response.geturl()
                row['content_type']=response.headers.get('Content-Type','')
                for field in ('ETag','Last-Modified'):
                    if response.headers.get(field): row[field]=response.headers[field]
                body=response.read(MAX_FILE+1)
            row.update(self.store('responses/'+name,body))
            row['status']='ok' if 200<=row['http_status']<300 else 'http_error'
            print(name,row['http_status'],len(body),flush=True)
            return body if row['status']=='ok' else None
        except Exception as exc:
            # Never include arbitrary exception strings that may echo credentials.
            row['status']='error'; row['error_type']=type(exc).__name__
            reason=str(exc)
            if self.token: reason=reason.replace(self.token,'[REDACTED]')
            row['error']=reason[:500]
            print(name,row['error_type'],flush=True); return None
    def local(self, root):
        paths={root/p for p in LOCAL_FILES}
        for pat in LOCAL_GLOBS: paths.update(root.glob(pat))
        for path in sorted(paths):
            if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root): continue
            name=path.relative_to(root).as_posix()
            row={'label':name,'status':'local'}; self.records.append(row)
            try: row.update(self.store('local/'+name,path.read_bytes()))
            except Exception as exc: row.update(status='error',error_type=type(exc).__name__)
    def finish(self):
        # A publisher may echo a token into metadata. Never export it.
        encoded=json.dumps(self.records,indent=2,ensure_ascii=False)
        if self.token: encoded=encoded.replace(self.token,'[REDACTED]')
        self.z.writestr('capture_index.json',encoded.encode('utf-8'))

def run(c,root, *, verified_info=False):
    c.local(root)
    c.get('gigawatt/data.html','https://gigawattmap.com/data')
    c.get('gigawatt/manifest.json',GIG+'manifest.json',accept='application/json')
    c.get('gigawatt/datacenters.csv',GIG+'datacenters.csv',accept='text/csv')
    c.get('gigawatt/openapi.json','https://gigawattmap.com/api/v1/openapi.json',accept='application/json')
    page=c.get('water/index.html',WATER)
    candidates=water_links(page) if page else {}
    # These are publisher links verified on the index, not manufactured data.
    for year,url in {2024:WATER+'xls/Cooling_Boiler_Generator_Data_Summary_2024.xlsx',2023:WATER+'archive/xls/Cooling_Boiler_Generator_Data_Summary_2023.xlsx',2022:WATER+'archive/xls/Cooling_Boiler_Generator_Data_Summary_2022.xlsx'}.items():
        candidates.setdefault(year,url)
    for year in sorted(candidates,reverse=True)[:3]:
        c.get(f'water/summary_{year}.xlsx',candidates[year])
    c.get('pulse/api_docs.html','https://pulse.internetsociety.org/api/docs')
    c.get('pulse/ixp_country_page.html',PULSE_PAGE)
    c.get('pulse/resilience_page.html','https://pulse.internetsociety.org/en/resilience/US/')
    capture_pulse(c,verified_info=verified_info)
    c.get('ntia/program.html',NTIA_PAGE)
    c.get('ntia/layer.json',NTIA,{'f':'json'})
    c.get('ntia/count.json',NTIA+'/query',{'f':'json','where':'1=1','returnCountOnly':'true'})
    c.get('ntia/attributes.json',NTIA+'/query',{'f':'json','where':'1=1','outFields':'*','returnGeometry':'false'})
    c.get('btos/periods.json',BTOS+'/periods',accept='application/json')
    c.get('btos/questions.json',BTOS+'/questions',accept='application/json')
    c.get('btos/answers.json',BTOS+'/questions/answers',accept='application/json')
    c.get('btos/strata.json',BTOS+'/strata',accept='application/json')
    # Actual published release identifiers from the existing workbook capture.
    for period in ('202620','202623','202624'):
        c.get(f'btos/{period}_questions_answers.json',BTOS+f'/periods/{period}/questions/answers',accept='application/json')
        c.get(f'btos/{period}_data.json',BTOS+f'/periods/{period}/data',accept='application/json')
    c.get('btos/National.xlsx','https://www.census.gov/hfp/btos/downloads/National.xlsx')
    c.get('btos/Sector.xlsx','https://www.census.gov/hfp/btos/downloads/Sector.xlsx')
    c.get('construction/variables.json',VIP+'/variables.json',accept='application/json')
    c.get('construction/latest.json',VIP,{'get':'data_type_code,time_slot_id,seasonally_adj,category_code,cell_value,error_data','time':'2026'},accept='application/json')
    c.finish()

def capture_pulse(c, *, verified_info=False):
    since=(date.today()-timedelta(days=90)).isoformat()
    for label,endpoint,params in [('info','ixp/info',{'country':'US'}),('country','ixp/country',{'country':'US','start_date':since}),('stats','ixp/stats',{'country':'US','start_date':since}),('resilience','resilience',{'country':'US'})]:
        if label == 'info' and verified_info:
            continue
        c.get('pulse/'+label+'.json',PULSE+'/'+endpoint,params,authenticated=True,accept='application/json')


def verify_pulse(c):
    body=c.get('pulse/info.json',PULSE+'/ixp/info',{'country':'US'},authenticated=True,accept='application/json')
    if body is None:
        row=c.records[-1]
        print('Pulse authentication NOT verified. HTTP:',row.get('http_status','unavailable'),flush=True)
        if row.get('http_status')==401:
            print('Pulse rejected the token. Check the generated API key (not the account password).',flush=True)
        return False
    try:
        payload=json.loads(body)
        if not isinstance(payload,(dict,list)) or not payload or (isinstance(payload,dict) and ('detail' in payload or 'error' in payload)):
            raise ValueError('Unexpected API response')
    except (ValueError,TypeError):
        print('Pulse returned an unexpected JSON response; authentication not verified.',flush=True)
        return False
    print('Pulse authentication confirmed: HTTP 200, structured JSON received.',flush=True)
    return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pulse',action='store_true',help='Enter and verify a Pulse API token')
    parser.add_argument('--pulse-only',action='store_true',help='Capture only Pulse API responses; no other downloads')
    parser.add_argument('--hide-token',action='store_true',help='Optional: hide token while typing or pasting')
    args=parser.parse_args(); root=Path.cwd().resolve()
    if not (root/'ai_macro.py').is_file() or not (root/'loaders/connectivity_loader.py').is_file():
        parser.error('Run from the AI Macro repository root')
    token=os.environ.get('PULSE_API_TOKEN','').strip()
    if args.pulse or args.pulse_only:
        # Explicit interactive input must not silently reuse an old environment value.
        if not args.hide_token:
            print('Your key will be visible in this local terminal. Do not share the terminal or its transcript.',flush=True)
        prompt='Paste Pulse API key, then press Enter: '
        token=(getpass.getpass(prompt) if args.hide_token else input(prompt)).strip()
        if not token or any(ch.isspace() for ch in token) or token.lower().startswith('bearer '):
            parser.error('Enter the API key only, without a Bearer prefix or internal whitespace.')
        print(f'Key received: {len(token)} characters. Checking with Pulse...',flush=True)
    outdir=Path.home()/'Downloads'
    if not outdir.is_dir() or outdir.resolve().is_relative_to(root): outdir=Path.home()
    if outdir.resolve().is_relative_to(root): parser.error('No safe output directory outside repository')
    prefix='AI_Macro_pulse_capture' if args.pulse_only else 'AI_Macro_infrastructure_capture'
    out=outdir/f'{prefix}_{datetime.now():%Y%m%d_%H%M%S}.zip'
    ok=True
    with ZipFile(out,'x',ZIP_DEFLATED,compresslevel=6) as z:
        c=Capture(z,token)
        if token and not verify_pulse(c):
            ok=False
        elif args.pulse_only:
            capture_pulse(c,verified_info=True)
            c.finish()
        else:
            # The full capture shares the validated preflight response.
            run(c,root,verified_info=bool(token))
    if not ok:
        out.unlink(missing_ok=True)
        return 1
    print('\nUpload:',out,flush=True)
    return 0

if __name__=='__main__': raise SystemExit(main())
