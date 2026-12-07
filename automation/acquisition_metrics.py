"""Bounded, credential-safe acquisition accounting for headless refresh only.

Counts HTTP client operations, not socket-level retransmits or internal redirects.
Request fingerprints stay in memory; no URLs, query strings, bodies or headers
are emitted. Shared acquisition counters separately describe logical reuse.
"""
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from functools import wraps
import hashlib
import re
from threading import Lock
from time import perf_counter
from urllib.parse import urlsplit, parse_qsl
from unittest.mock import patch
import urllib.request

import requests


def _route(host, path):
    if host == 'data.sec.gov':
        return 'companyfacts' if '/companyfacts/' in path else 'submissions' if '/submissions/' in path else 'other'
    if host == 'api.eia.gov':
        parts = path.strip('/').split('/')[:3]
        return '/'.join(parts) if len(parts)==3 and parts[:2]==['v2','electricity'] and parts[2] in {'retail-sales','electric-power-operational-data','operating-generator-capacity'} else 'other'
    if host == 'api.census.gov':
        return 'VIP' if '/eits/vip' in path else 'other'
    if host == 'www.census.gov':
        return 'BTOS API' if '/btos/api/' in path else 'BTOS downloads' if '/btos/downloads/' in path else 'other'
    if host.endswith('.yahoo.com'):
        return next((x for x in ('chart','quoteSummary','fundamentals-timeseries','quote','getcrumb') if '/'+x+'/' in path or path.endswith('/'+x)), 'other')
    if host == 'api.stlouisfed.org':
        return 'observations' if '/observations' in path else 'other'
    return 'other'


class RequestMetrics:
    def __init__(self):
        self.lock = Lock()
        self.buckets = defaultdict(lambda: {'calls':0,'errors':0,'seconds':0.,'duplicates':0,'status_counts':Counter()})
        self.seen = set()
        self.clients = []

    def call(self, client, method, url, invoke, *, body=None, params=None):
        parsed = urlsplit(str(url or ''))
        host = parsed.hostname or 'unknown'
        # The digest is never exported. Include request body and params so
        # different BLS batches or paginated requests are not false duplicates.
        identity = (str(method).upper(), host, parsed.path, tuple(sorted(parse_qsl(parsed.query, keep_blank_values=True))), repr(params), repr(body))
        fingerprint = hashlib.sha256(repr(identity).encode('utf-8', errors='replace')).digest()
        key = (client, host, _route(host, parsed.path))
        started = perf_counter()
        status = 'exception'
        try:
            response = invoke()
            code = getattr(response, 'status_code', None) or getattr(response, 'status', None)
            status = str(code) if isinstance(code, int) else 'unknown'
            return response
        except Exception as exc:
            code = getattr(exc, 'code', None) or getattr(getattr(exc, 'response', None), 'status_code', None)
            status = str(code) if isinstance(code, int) else 'exception'
            raise
        finally:
            with self.lock:
                row = self.buckets[key]
                row['calls'] += 1
                row['seconds'] += perf_counter()-started
                row['errors'] += int(status == 'exception' or (status.isdigit() and int(status)>=400))
                row['status_counts'][status] += 1
                if fingerprint in self.seen:
                    row['duplicates'] += 1
                self.seen.add(fingerprint)

    def summary(self):
        with self.lock:
            rows = [dict(client=c,host=h,route=r,**{**v,'seconds':round(v['seconds'],3),'status_counts':dict(v['status_counts'])}) for (c,h,r),v in sorted(self.buckets.items())]
        return {'measurement':'HTTP client operations; latency sums overlap; duplicate identities include retries', 'clients':list(self.clients), 'calls':sum(r['calls'] for r in rows), 'duplicate_calls':sum(r['duplicates'] for r in rows), 'errors':sum(r['errors'] for r in rows),'by_route':rows}


@contextmanager
def measure_requests():
    """Temporarily wrap synchronous HTTP entry points, including worker threads."""
    metrics = RequestMetrics()
    with ExitStack() as stack:
        original = requests.Session.send
        @wraps(original)
        def send(session, request, *args, **kwargs):
            return metrics.call('requests',request.method,request.url,lambda:original(session,request,*args,**kwargs),body=request.body)
        stack.enter_context(patch.object(requests.Session,'send',send))
        metrics.clients.append('requests')
        original_open = urllib.request.AbstractHTTPHandler.do_open
        @wraps(original_open)
        def do_open(handler,http_class,req,**kwargs):
            return metrics.call('urllib',req.get_method(),req.full_url,lambda:original_open(handler,http_class,req,**kwargs),body=req.data)
        stack.enter_context(patch.object(urllib.request.AbstractHTTPHandler,'do_open',do_open))
        metrics.clients.append('urllib')
        try:
            from curl_cffi.requests import Session
        except ImportError:
            pass
        else:
            original_curl = Session.request
            @wraps(original_curl)
            def curl_request(session, method, url, *args, **kwargs):
                return metrics.call('curl_cffi',method,url,lambda:original_curl(session,method,url,*args,**kwargs),params=kwargs.get('params'),body=(kwargs.get('data'),kwargs.get('json')))
            stack.enter_context(patch.object(Session,'request',curl_request))
            metrics.clients.append('curl_cffi')
        yield metrics


def _safe_label(value):
    text = str(value or '')[:120]
    return text if re.fullmatch(r'[A-Za-z0-9 ._&()/+-]*',text) else 'unavailable'


def source_diagnostics(bundle):
    """Expose only selected structured fields, never entire provider payloads."""
    reports = bundle.reports
    market = reports.get('market') or {}
    edgar = market.get('edgar') or {}
    yf = market.get('yfinance') or {}
    cape = market.get('cape') or {}
    adoption = (reports.get('adoption') or {}).get('datasets') or {}
    context = reports.get('current_context') or {}
    failures = []
    for row in context.get('fetch_errors') or []:
        if isinstance(row,dict):
            match = re.search(r'\b(?:HTTP(?: Error)?\s+)(\d{3})\b', str(row.get('error') or ''))
            entry = {'domain':_safe_label(row.get('domain')), 'provider':_safe_label(row.get('provider')), 'http_status':int(match.group(1)) if match else None}
            try:
                query = urlsplit(str(row.get('query') or ''))
                if query.scheme in ('http','https') and query.hostname:
                    entry['source_host'] = query.hostname
            except ValueError:
                pass
            failures.append(entry)
    business = adoption.get('business') or {}
    context = getattr(bundle, 'context', None)
    grid = (getattr(context, 'energy_data', None) or {}).get('grid_operations') or {}
    water = (getattr(context, 'water_data', None) or {}).get('structured_water') or {}
    structured_failures = []
    vintage = (reports.get('fred') or {}).get('initial_vintage_comparison') or {}
    # The ALFRED loader already supplies credential-safe per-series errors.
    # Surface them through the same run-journal contract as other structured sources.
    for payload in (grid, water, {'reports': {'fred_initial_vintages': vintage}}):
        for dataset, report in (payload.get('reports') or {}).items():
            errors = list(report.get('errors') or [])
            if report.get('error'):
                errors.append(report['error'])
            if errors:
                structured_failures.append({
                    'dataset': dataset,
                    'outcome': report.get('source_mode'),
                    'errors': list(dict.fromkeys(errors)),
                    'retained_rows': report.get('retained_rows', 0),
                })
    # These public-source reports previously dumped JSON to stdout. Retain
    # the bounded source outcomes and parser notices in the existing status.
    pe_fields = ('source', 'status', 'latest_period', 'latest_year', 'rows',
                 'release_vintage', 'conflicting_periods', 'verified_revised_periods',
                 'unparsed_releases', 'sample_issues', 'error', 'pdf_layout_warnings')
    pe_sources = {node: [{k: row[k] for k in pe_fields if k in row}
                         for row in (reports.get(node) or {}).get('results', [])
                         if isinstance(row, dict)]
                  for node in ('pe_industry', 'pe_us_liquidity')}
    fields = ('live_failed_tickers','live_rejected_quality_tickers','filing_check_failed_tickers','verified_unchanged_tickers','live_attempted_tickers','live_succeeded_tickers','live_failure_details','quality_rejection_details','filing_failure_details','ticker_map_failure')
    return {'edgar':{k:edgar[k] for k in fields if k in edgar},
            'yfinance':{k:yf[k] for k in ('statements_reused','statements_fetched','statements_failed','statement_failures','provider_fetch_attempts','provider_retry_rounds','provider_rate_limit_events','provider_failed_tickers','returned_tickers') if k in yf},
            'cape':cape,
            'private_equity':pe_sources,
            'adoption':{k:business[k] for k in ('acquisition','latest_publication_date','sector_rows','suppressed_current_sectors','suppressed_expected_sectors') if k in business},
            'current_context_fetch_failures':failures,
            'structured_source_failures':structured_failures}
