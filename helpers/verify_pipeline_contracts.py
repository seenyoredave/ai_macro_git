"""Owner-triggered, read-only live contract probes. No OpenAI or publication."""
from datetime import date
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ['AI_MACRO_MODE']='public'
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
import requests
from loaders import eia_api, connectivity_loader, official_series_refresh
from loaders.provider_credentials import require_provider_key
from loaders.acquisition_scope import acquisition_scope

OUT=Path(os.environ.get('PIPELINE_CAPTURE_DIR') or tempfile.mkdtemp(prefix='ai-macro-contracts-'))


def public_json(label,url,params=None):
    # Never print request URLs or transport exception messages containing keys.
    try:
        with requests.get(url,params=params,timeout=90,stream=True,headers={'Accept':'application/json','User-Agent':'ai-macro-contract-verification/1.0'}) as response:
            response.raise_for_status()
            raw=bytearray()
            for chunk in response.iter_content(65536):
                raw.extend(chunk)
                if len(raw)>80*1024*1024:raise ValueError('response exceeds capture bound')
        payload=json.loads(raw)
        for name in ('CENSUS_API_KEY','EIA_API_KEY','BLS_API_KEY','PEERINGDB_API_KEY'):
            value=os.environ.get(name,'')
            if value and value.encode() in raw: raise ValueError('credential unexpectedly present in response')
        if not isinstance(payload,(dict,list)) or not payload:raise ValueError('empty JSON response')
        OUT.mkdir(parents=True,exist_ok=True)
        (OUT/f'{label}.json').write_bytes(raw)
        print(f'{label}: captured {len(raw):,} bytes',flush=True)
        return payload
    except Exception as exc:
        raise RuntimeError(f'{label}: {type(exc).__name__}; request or capture failed') from None


def eia():
    with acquisition_scope():
        candidate=eia_api.fetch_retail()
        old=pd.read_csv(ROOT/'data/energy_retail_market_history.csv',parse_dates=['Date'])
        merged=eia_api.merge_retail(old,candidate)
        if merged.Date.min()!=old.Date.min():raise ValueError('history boundary changed')
    print(f'EIA retail: {len(candidate):,} normalized rows; through {candidate.Date.max().date()}; retained history preserved')


def peeringdb():
    frame=connectivity_loader._fetch_peeringdb_facilities()
    print(f'PeeringDB: {len(frame):,} unique facilities; {frame.Latitude.notna().sum():,} with latitude')


def bls():
    with acquisition_scope() as scope:
        official_series_refresh.configure_bls_plan(workforce=True,economic=True)
        batch=official_series_refresh.fetch_bls_series_batch(scope.bls_plan,start_date='2020-01-01')
        print(f'BLS: {len(batch)}/{len(scope.bls_plan)} series; {batch.network_requests} requests; missing={sorted(batch.errors)}')
        if batch.errors or not batch:raise ValueError('BLS incomplete series coverage')


def vip():
    key=require_provider_key('CENSUS_API_KEY')
    payload=public_json('census-vip','https://api.census.gov/data/timeseries/eits/vip',{'get':'data_type_code,time_slot_id,seasonally_adj,category_code,cell_value,error_data','time':str(date.today().year),'key':key})
    if not isinstance(payload,list) or len(payload)<2:raise ValueError('VIP missing rows')
    print(f'VIP: {len(payload)-1:,} records; columns={payload[0]}')


def btos():
    base='https://www.census.gov/hfp/btos/api/periods'
    periods=public_json('btos-periods',base)
    # The official reference identifies PERIOD_ID. Support object or array
    # envelopes only to choose a sample; do not normalize unknown estimates.
    def ids(obj):
        if isinstance(obj,dict):
            for k,v in obj.items():
                if k.replace('_','').lower() in {'periodid'} and str(v).isdigit():yield int(v)
                elif isinstance(v,(dict,list)):yield from ids(v)
        elif isinstance(obj,list):
            for v in obj:yield from ids(v)
    found=list(ids(periods))
    if not found:raise ValueError('period list captured; period ID schema needs review')
    period=max(found)
    public_json('btos-question-answers',f'{base}/{period}/questions/answers')
    public_json('btos-data',f'{base}/{period}/data')
    print(f'BTOS: period {period} captured; equivalence review required')


def main():
    failures=[]
    for name,check in [('EIA retail',eia),('PeeringDB',peeringdb),('BLS batch',bls),('Census VIP',vip),('Census BTOS',btos)]:
        try:check();print(f'{name}: PASS',flush=True)
        except Exception as exc:
            # Exception types only: providers can include credentials in text.
            print(f'{name}: FAIL ({type(exc).__name__})',flush=True);failures.append(name)
    print(f'Contract probes: {5-len(failures)}/5; Census captures are not an equivalence certification')
    return int(bool(failures))


if __name__=='__main__':raise SystemExit(main())
