"""Free structured-source transport. No URLs with credentials in diagnostics."""
from __future__ import annotations
import json
import math
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
import requests
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / 'data' / 'structured_sources'

class SourceError(RuntimeError):
    pass

def expanded_live_enabled(live):
    return bool(live) and os.getenv("AI_MACRO_DISABLE_EXPANDED_LIVE", "") != "1"

def credential(name):
    from loaders.provider_credentials import provider_key
    value = provider_key(name)
    if not value:
        raise SourceError(f'{name} not configured')
    return value

def safe_error(exc):
    if isinstance(exc, SourceError):
        return str(exc)
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    return type(exc).__name__ + (f' (HTTP {status})' if isinstance(status, int) else '')

def request_bytes(provider, url, *, params=None, headers=None, data=None, method='GET',
                  timeout=35, limit=40_000_000, attempts=2):
    if urlparse(url).scheme != 'https':
        raise SourceError(f'{provider}: non-HTTPS endpoint rejected')
    for attempt in range(attempts):
        try:
            with requests.request(method, url, params=params, data=data,
                                  headers={'User-Agent':'AI Macro research client/3.0.9.4', **(headers or {})},
                                  timeout=(10, timeout), allow_redirects=False, stream=True) as response:
                if response.status_code != 200:
                    if response.status_code in (429, 500, 502, 503, 504) and attempt+1 < attempts:
                        retry = response.headers.get('Retry-After','')
                        # Do not hammer a rate-limited public API.
                        if retry.isdigit() and int(retry)>10:
                            raise SourceError(f'{provider}: HTTP {response.status_code}; retry deferred')
                        time.sleep(min(10,max(1,int(retry))) if retry.isdigit() else 2)
                        continue
                    raise SourceError(f'{provider}: HTTP {response.status_code}')
                if str(response.headers.get('Content-Length','')).isdigit() and int(response.headers['Content-Length']) > limit:
                    raise SourceError(f'{provider}: response exceeded size limit')
                result = bytearray()
                for chunk in response.iter_content(65536):
                    result.extend(chunk)
                    if len(result)>limit:
                        raise SourceError(f'{provider}: response exceeded size limit')
                return bytes(result)
        except SourceError:
            raise
        except requests.RequestException as exc:
            if attempt+1==attempts:
                raise SourceError(f'{provider}: {type(exc).__name__}') from None
            time.sleep(1)
    raise SourceError(f'{provider}: request unsuccessful')

def request_json(provider, url, **kwargs):
    try:
        return json.loads(request_bytes(provider,url,**kwargs))
    except (ValueError, UnicodeError):
        raise SourceError(f'{provider}: invalid JSON') from None

def finite(x):
    try:
        v=float(x)
        return v if math.isfinite(v) else None
    except (TypeError,ValueError,OverflowError):
        return None

def timestamp(value):
    try:
        v=pd.Timestamp(value)
        return None if pd.isna(v) else v
    except (TypeError,ValueError,OverflowError):
        return None

def utc_stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def read_table(name, *, root=None):
    path=(Path(root) if root is not None else SOURCE_ROOT)/f'{name}.csv'
    if not path.is_file():
        return pd.DataFrame()
    return pd.read_csv(path,dtype=str,keep_default_na=False,low_memory=False)

def merge_observations(old,new,keys):
    """Last valid observation by natural key; independently retain missing fields.

    A null, blank or missing column in a new release cannot erase an existing
    observation. Keys include provider, period, unit and any geography necessary
    to prevent incompatible observations from being spliced together.
    """
    if new.empty:
        return old.copy()
    keys = list(keys)
    if any(k not in new for k in keys):
        raise SourceError('missing observation key')
    def indexed(frame):
        result=frame.copy()
        for k in keys:
            if k not in result or result[k].isna().any() or result[k].astype(str).str.strip().eq('').any():
                raise SourceError('invalid observation identity')
            result[k]=result[k].astype(str)
        if result.duplicated(keys).any():
            # Repeated identical rows are harmless; conflicting keys are not.
            result=result.drop_duplicates()
            if result.duplicated(keys).any():
                raise SourceError('conflicting duplicate observation identity')
        return result.replace('',pd.NA).set_index(keys)
    newer=indexed(new)
    if old.empty:
        return newer.reset_index()
    older=indexed(old)
    result=newer.combine_first(older)
    # Re-fetching an identical observation is not a new vintage. Keep its
    # original retrieval timestamp unless the provider changed a data field.
    if 'retrieved_at' in result and 'retrieved_at' in older:
        common=result.index.intersection(older.index)
        columns=[c for c in result.columns if c!='retrieved_at' and c in older]
        if len(common) and columns:
            a = result.loc[common, columns].astype('string').fillna('')
            b = older.loc[common, columns].astype('string').fillna('')
            equal=a.eq(b).all(axis=1)
            same=common[equal.to_numpy()]
            result.loc[same,'retrieved_at']=older.loc[same,'retrieved_at']
    return result.reset_index().sort_values(keys,kind='stable').reset_index(drop=True)

def write_table(name, frame, keys, *, root=None, persist=False):
    from helpers.atomic_io import atomic_write_bytes, synchronized_path
    from config.deployment import repository_writes_enabled
    base=Path(root) if root is not None else SOURCE_ROOT
    path=base/f'{name}.csv'
    if not persist or not repository_writes_enabled():
        return merge_observations(read_table(name,root=base),frame,keys)
    with synchronized_path(path):
        result=merge_observations(read_table(name,root=base),frame,keys)
        # No new file or modification for an unchanged acquisition.
        encoded=result.to_csv(index=False).encode('utf-8')
        if not path.is_file() or path.read_bytes()!=encoded:
            atomic_write_bytes(encoded,path,lock=False)
        return result

def refresh_table(name, fetcher, keys, *, live=False, root=None, persist=True):
    """A provider failure is scoped to its dataset and never deletes retained data."""
    try:
        old=read_table(name,root=root)
    except Exception as exc:
        # A corrupt retained file is an explicit error; do not silently overwrite it.
        return pd.DataFrame(),{'source_mode':'failed','error':safe_error(exc),'rows':0}
    if not expanded_live_enabled(live):
        return old,{'source_mode':'retained' if len(old) else 'unavailable','rows':len(old)}
    issues = []
    try:
        fresh=fetcher()
        if not isinstance(fresh, pd.DataFrame):
            raise SourceError('no usable observations returned')
        issues = list(fresh.attrs.get('errors', []))
        if fresh.empty and fresh.attrs.get('verified_empty') is True and fresh.attrs.get('query_rows')==0:
            # A successful, explicit zero-match query is not a provider outage.
            # Keep earlier dated observations; never publish a fabricated zero-valued record.
            return old,{'source_mode':'retained_current','rows':len(old),'live_rows':0,'query_rows':0,'verified_empty':True,'errors':[]}
        if fresh.empty:
            raise SourceError('no usable observations returned')
        result=write_table(name,fresh,keys,root=root,persist=persist)
        report = {'source_mode':'partial_refresh' if issues else 'live_refresh',
                  'rows':len(result),'live_rows':len(fresh),'errors':issues}
        if issues:
            # Count older observations that were absent from this response.
            fresh_keys = fresh[list(keys)].astype(str).drop_duplicates()
            report['retained_rows'] = len(result) - len(fresh_keys)
        return result, report
    except Exception as exc:
        report = {'source_mode':'retained_fallback' if len(old) else 'unavailable',
                  'rows':len(old),'retained_rows':len(old),'error':safe_error(exc)}
        if issues:
            report['errors'] = issues
        return old, report
