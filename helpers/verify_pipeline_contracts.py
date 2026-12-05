"""Owner-triggered, read-only live contract probes. No OpenAI or publication."""
from datetime import date, datetime, timedelta
import argparse
import re
from unittest.mock import patch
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
from loaders import eia_api, connectivity_loader, official_series_refresh, census
from loaders.provider_credentials import require_provider_key
from loaders.acquisition_scope import acquisition_scope

OUT=Path(os.environ.get('PIPELINE_CAPTURE_DIR') or tempfile.mkdtemp(prefix='ai-macro-contracts-'))


class ProbeFailure(RuntimeError):
    """Only locally constructed, credential-safe diagnostic messages."""


def _write_capture(label, raw):
    if len(raw) > 80 * 1024 * 1024:
        raise ProbeFailure(f'{label}: response exceeds capture bound')
    for name in ('CENSUS_API_KEY', 'EIA_API_KEY', 'BLS_API_KEY', 'PEERINGDB_API_KEY'):
        value = os.environ.get(name, '')
        if value and value.encode() in raw:
            raise ProbeFailure(f'{label}: capture omitted; credential value detected')
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f'{label}.json').write_bytes(raw)
    print(f'{label}: captured {len(raw):,} bytes', flush=True)


def public_json(label, url, params=None):
    # Never print authenticated URLs, provider error messages, or response bodies.
    try:
        with requests.get(url, params=params, timeout=90, stream=True,
                          headers={'Accept':'application/json','User-Agent':'ai-macro-contract-verification/1.0'}) as response:
            print(f'{label}: HTTP {response.status_code}', flush=True)
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_content(65536):
                raw.extend(chunk)
                if len(raw) > 80 * 1024 * 1024:
                    raise ProbeFailure(f'{label}: response exceeds capture bound')
        payload = json.loads(raw)
        if not isinstance(payload, (dict, list)) or not payload:
            raise ProbeFailure(f'{label}: empty JSON response')
        _write_capture(label, raw)
        return payload
    except ProbeFailure:
        raise
    except Exception as exc:
        raise ProbeFailure(f'{label}: {type(exc).__name__}; request or capture failed') from None


class _CapturedEIAResponse:
    """Observe the exact response consumed by the loader, with no extra GET."""
    def __init__(self, response, page):
        self.response = response
        self.label = f'eia-retail-page-{page:03d}'
        print(f'{self.label}: HTTP {response.status_code}', flush=True)

    def raise_for_status(self):
        self.response.raise_for_status()

    def json(self):
        payload = self.response.json()
        # EIA can echo request parameters outside the response object. Capture
        # observations and the declared count only, never request metadata.
        data = payload.get('response') if isinstance(payload, dict) else None
        if isinstance(data, dict):
            sample = {key: data[key] for key in ('total', 'data', 'frequency', 'dateFormat') if key in data}
            _write_capture(self.label, json.dumps(sample, ensure_ascii=False).encode('utf-8'))
        else:
            print(f'{self.label}: response envelope missing', flush=True)
        return payload


def _safe_eia_error(exc):
    # Do not echo arbitrary exceptions. Only the adapter's own static messages
    # and narrowly constrained date / field names are safe to print.
    message = str(exc)
    allowed = (
        r'EIA retail schema incomplete',
        r'EIA retail returned unexpected geography or sector',
        r'EIA retail unexpected (?:sales|revenue|customers|price) units',
        r'EIA retail invalid (?:sales|revenue|customers|price)',
        r'EIA retail duplicate or invalid period',
        r'EIA retail incomplete geographic coverage for \d{4}-\d{2}-\d{2}',
        r'EIA retail incomplete national observations',
        r'EIA retail missing months',
        r'EIA retail count changed during pagination',
        r'EIA retail pagination incomplete',
        r'EIA retail pagination safety bound exceeded',
        r'EIA retail API request failed \([A-Za-z][A-Za-z0-9_]*\)',
        r'EIA retail API release older than retained',
        r'EIA retail API gap after retained history',
        r'EIA retail duplicate retained observation',
        r'EIA retail incomplete state observations without retained values',
        r'EIA retail API overlap inconsistent for (?:Sales MWh|Revenue Thousand Dollars|Customers)',
        r'EIA retail API removed retained (?:Sales MWh|Revenue Thousand Dollars|Customers|Price Cents per kWh) observations',
        r'EIA_API_KEY is not configured',
        r'history boundary changed',
    )
    if any(re.fullmatch(pattern, message) for pattern in allowed):
        # A key can be an arbitrary string. Retain the same privacy boundary.
        if not any(os.environ.get(name) and os.environ[name] in message for name in
                   ('CENSUS_API_KEY', 'EIA_API_KEY', 'BLS_API_KEY', 'PEERINGDB_API_KEY')):
            return message
    return type(exc).__name__


def eia():
    real_get = eia_api.requests.get
    page = 0

    def capture_get(*args, **kwargs):
        nonlocal page
        page += 1
        return _CapturedEIAResponse(real_get(*args, **kwargs), page)

    stage = 'acquisition/normalization'
    try:
        with acquisition_scope(), patch.object(eia_api.requests, 'get', side_effect=capture_get):
            candidate = eia_api.fetch_retail()
            print(f'EIA retail: normalized {len(candidate):,} rows', flush=True)
            stage = 'retained-history reconciliation'
            old = pd.read_csv(ROOT / 'data/energy_retail_market_history.csv', parse_dates=['Date'])
            merged = eia_api.merge_retail(old, candidate)
            if merged.Date.min() != old.Date.min():
                raise ValueError('history boundary changed')
    except Exception as exc:
        raise ProbeFailure(f'{stage}: {_safe_eia_error(exc)}; {page} GET attempts') from None
    print(f'EIA retail: {len(candidate):,} normalized rows; through {candidate.Date.max().date()}; retained history preserved')
    window = merged.loc[merged.Date.ge(candidate.Date.min())]
    print(f'EIA retail: {window["Data Status"].eq(eia_api.RETAINED_STATUS).sum()} retained state rows; '
          f'{window["Data Status"].eq(eia_api.MIXED_STATUS).sum()} mixed-vintage national rows')



def eia_supply():
    """Capture generation overlap and generator metadata/sample, not retained writes."""
    key = require_provider_key('EIA_API_KEY')
    base = 'https://api.eia.gov/v2/electricity/'

    def capture(label, route, params):
        try:
            response = requests.get(base + route, params={**params, 'api_key':key}, timeout=90)
            print(f'{label}: HTTP {response.status_code}', flush=True)
            response.raise_for_status()
            payload = response.json()['response']
            if not isinstance(payload, dict) or not payload:
                raise ValueError('invalid response')
            _write_capture(label, json.dumps(payload, ensure_ascii=False).encode('utf-8'))
            return payload
        except ProbeFailure:
            raise
        except Exception as exc:
            raise ProbeFailure(f'{label}: {type(exc).__name__}; request or capture failed') from None

    # EIA's technical-documentation example contains an extra "ity" in
    # this route. Use the route exposed by the actual EIA API browser.
    failures = []

    def check_generation(freq, start, end):
        result = capture(f'eia-generation-{freq}', 'electric-power-operational-data/data/', {
            'frequency':freq, 'data[]':['generation'], 'facets[location][]':['US'],
            'facets[sectorid][]':['99'], 'start':start, 'end':end,
            'sort[0][column]':'period','sort[0][direction]':'asc','length':5000})
        if not result.get('data') or int(result['total']) != len(result['data']):
            raise ProbeFailure(f'eia-generation-{freq}: incomplete observation capture')
        print(f'EIA generation {freq}: {len(result["data"]):,} rows')

    def check_inventory():
        meta = capture('eia-generator-capacity-metadata','operating-generator-capacity/',{})
        columns = list(meta.get('data',{}))
        end = meta.get('endPeriod')
        if not columns or not end:
            raise ProbeFailure('eia-generator-capacity: metadata contract incomplete')
        result = capture('eia-generator-capacity-sample','operating-generator-capacity/data/',{
            'frequency':'monthly','start':end,'end':end,'data[]':columns,'length':50})
        if not result.get('data') or int(result['total']) < len(result['data']):
            raise ProbeFailure('eia-generator-capacity: sample incomplete')
        print(f'EIA generator inventory: {len(result["data"])} sample rows; {result["total"]} total records; metadata captured')

    # Each independent contract gets exactly one attempt. Preserve successful
    # captures even if another contract fails; the overall probe still fails.
    checks = (
        ('generation monthly', lambda: check_generation('monthly','2024-01',date.today().strftime('%Y-%m'))),
        ('generation annual', lambda: check_generation('annual','2016',str(date.today().year-1))),
        ('generator inventory', check_inventory),
    )
    for label, check in checks:
        try:
            check()
            print(f'EIA supply {label}: PASS', flush=True)
        except ProbeFailure as exc:
            print(f'EIA supply {label}: FAIL ({exc})', flush=True)
            failures.append(label)
        except Exception as exc:
            print(f'EIA supply {label}: FAIL ({type(exc).__name__})', flush=True)
            failures.append(label)
    if failures:
        raise ProbeFailure(f'EIA supply incomplete: {", ".join(failures)}')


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


def vip_public():
    old = pd.read_csv(ROOT / 'data/infrastructure_construction_history.csv', parse_dates=['Observation Date'])
    start_year = census.public_vip_start_year(old)
    key = require_provider_key('CENSUS_API_KEY')
    payload = public_json('census-vip-public-window', census.VIP_URL,
                          {**census.public_vip_params(start_year), 'key':key})
    candidate = census.normalize_public_vip(payload, start_year=start_year)
    merged = census.merge_construction_history(old, candidate, columns=list(census.VIP_PUBLIC_SERIES.values()))
    print(f'VIP public: {len(candidate)} months; through {candidate["Observation Date"].max().date()}; {len(merged)} retained history months')


def select_btos_period(periods, *, as_of=None):
    """Select a completed, plausibly released collection period, never max ID.

    The normal Thursday release follows the Sunday collection close by four
    days. This is a probe eligibility rule, not a production release calendar.
    The actual API data response is still required to establish availability.
    """
    cutoff = (as_of or date.today()) - timedelta(days=4)
    if not isinstance(periods, list):
        raise ValueError('BTOS unexpected period list schema')
    eligible = []
    for row in periods:
        try:
            period = int(row['PERIOD_ID'])
            end = datetime.strptime(row['COLLECTION_END'].split()[0], '%d-%b-%y').date()
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            raise ValueError('BTOS invalid period metadata') from None
        if end <= cutoff:
            eligible.append((end, period))
    if not eligible:
        raise ValueError('BTOS no eligible released period')
    return max(eligible)[1]


def btos():
    base='https://www.census.gov/hfp/btos/api/periods'
    periods=public_json('btos-periods',base)
    period=select_btos_period(periods)
    print(f'BTOS: selected completed period {period}', flush=True)
    public_json('btos-question-answers',f'{base}/{period}/questions/answers')
    public_json('btos-data',f'{base}/{period}/data')
    print(f'BTOS: period {period} captured; equivalence review required')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only live pipeline contract checks')
    parser.add_argument('--checks', choices=('all', 'failed', 'eia', 'btos', 'census', 'vip-public', 'eia-supply'), default='all')
    choice = parser.parse_args(argv).checks
    all_checks = [('EIA retail', eia), ('PeeringDB', peeringdb), ('BLS batch', bls),
                  ('Census VIP public', vip_public), ('Census BTOS', btos), ('EIA supply', eia_supply)]
    selections = {'eia-supply': {'EIA supply'}, 'eia': {'EIA retail'}, 'btos': {'Census BTOS'},
                  'failed': {'EIA retail', 'Census BTOS'},
                  'census': {'Census VIP public', 'Census BTOS'}, 'vip-public': {'Census VIP public'}}
    checks = all_checks if choice == 'all' else [(name, check) for name, check in all_checks if name in selections[choice]]
    failures = []
    for name, check in checks:
        try:
            check()
            print(f'{name}: PASS', flush=True)
        except ProbeFailure as exc:
            print(f'{name}: FAIL ({exc})', flush=True)
            failures.append(name)
        except Exception as exc:
            print(f'{name}: FAIL ({type(exc).__name__})', flush=True)
            failures.append(name)
    print(f'Contract probes: {len(checks)-len(failures)}/{len(checks)}; captures are not an equivalence certification')
    return int(bool(failures))


if __name__=='__main__':raise SystemExit(main())
