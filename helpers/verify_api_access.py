"""One-shot credential and structured-response checks; no retained-state writes."""
from __future__ import annotations

import json
import math
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

TIMEOUT = 30
MAX_BYTES = 8 * 1024 * 1024


class ProbeFailure(Exception):
    """Only fixed, credential-free messages may be emitted by this script."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_json(url, *, params=None, body=None, headers=None):
    if params:
        url += '?' + urlencode(params)
    request = Request(
        url,
        data=json.dumps(body).encode('utf-8') if body is not None else None,
        headers={
            'Accept': 'application/json',
            'User-Agent': 'AI-Macro-API-Access-Check/1.0',
            **({'Content-Type': 'application/json'} if body is not None else {}),
            **(headers or {}),
        },
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise ProbeFailure(f'HTTP {response.status}')
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ProbeFailure('response exceeded size limit')
    except HTTPError as exc:
        # HTTP exceptions can embed credential-bearing URLs. Never print them.
        raise ProbeFailure(f'HTTP {exc.code}') from None
    except (URLError, TimeoutError, OSError):
        raise ProbeFailure('network or timeout failure') from None
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise ProbeFailure('response was not valid JSON') from None


def finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def eia(key):
    payload = fetch_json('https://api.eia.gov/v2/electricity/retail-sales/data/', params={
        'api_key': key, 'frequency': 'monthly', 'data[]': 'price',
        'facets[stateid][]': 'CO', 'facets[sectorid][]': 'RES',
        'sort[0][column]': 'period', 'sort[0][direction]': 'desc', 'length': 1,
    })
    rows = payload.get('response', {}).get('data', [])
    if payload.get('error') or not rows or not any(
        r.get('stateid') == 'CO' and r.get('sectorid') == 'RES'
        and r.get('period') and finite(r.get('price')) for r in rows
    ):
        raise ProbeFailure('missing expected retail electricity observation')
    return 'retail-sales: valid observation'


def census(key):
    # Documented VIP example shape; stable completed historical month.
    payload = fetch_json('https://api.census.gov/data/timeseries/eits/vip', params={
        'get': 'data_type_code,time_slot_id,seasonally_adj,category_code,cell_value,error_data',
        'time': '2024-01', 'key': key,
    })
    if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[0], list):
        raise ProbeFailure('missing construction spending observations')
    header = payload[0]
    required = {'data_type_code', 'time_slot_id', 'seasonally_adj', 'category_code', 'cell_value'}
    if not required.issubset(header):
        raise ProbeFailure('construction spending schema mismatch')
    col = header.index('cell_value')
    if not any(isinstance(row, list) and len(row) == len(header) and finite(row[col])
               for row in payload[1:]):
        raise ProbeFailure('no numeric construction spending observations')
    return 'VIP: valid observations'


def bls(key):
    series_id = 'CES0000000001'
    payload = fetch_json('https://api.bls.gov/publicAPI/v2/timeseries/data/', body={
        'seriesid': [series_id], 'startyear': '2024', 'endyear': '2024',
        'registrationkey': key,
    })
    # BLS can return HTTP 200 and an application-level error or key warning.
    if payload.get('status') != 'REQUEST_SUCCEEDED' or payload.get('message'):
        raise ProbeFailure('BLS reported an application error or warning')
    series = payload.get('Results', {}).get('series', [])
    if not any(s.get('seriesID') == series_id and any(
        r.get('year') == '2024' and r.get('period') in {f'M{i:02d}' for i in range(1, 13)}
        and finite(r.get('value')) for r in s.get('data', [])
    ) for s in series):
        raise ProbeFailure('missing expected employment observation')
    return 'CES: valid observation'


def peeringdb(key):
    payload = fetch_json('https://www.peeringdb.com/api/fac', params={
        'country': 'US', 'limit': 1, 'depth': 0, 'fields': 'id,name,country',
    }, headers={'Authorization': f'Api-Key {key}'})
    rows = payload.get('data', [])
    if not any(r.get('id') and r.get('name') and r.get('country') == 'US' for r in rows):
        raise ProbeFailure('missing expected US facility observation')
    return 'fac: valid US facility'


PROBES = (
    ('EIA', 'EIA_API_KEY', eia),
    ('Census', 'CENSUS_API_KEY', census),
    ('BLS', 'BLS_API_KEY', bls),
    ('PeeringDB', 'PEERINGDB_API_KEY', peeringdb),
)


def main():
    passed = 0
    for name, variable, probe in PROBES:
        key = os.getenv(variable, '').strip()
        if not key:
            print(f'{name}: FAIL — {variable} missing', flush=True)
            continue
        try:
            result = probe(key)
        except ProbeFailure as exc:
            print(f'{name}: FAIL — {exc}', flush=True)
        except Exception:
            # Do not emit arbitrary provider payloads, tracebacks or request URLs.
            print(f'{name}: FAIL — unexpected response or probe error', flush=True)
        else:
            print(f'{name}: PASS — {result}', flush=True)
            passed += 1
    print(f'API access checks passed: {passed}/{len(PROBES)}', flush=True)
    return 0 if passed == len(PROBES) else 1


if __name__ == '__main__':
    raise SystemExit(main())
