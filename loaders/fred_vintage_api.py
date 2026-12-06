"""Separate official rate cache and initial-release comparison; no archive rewrite."""
from datetime import date
import pandas as pd
from loaders.free_api_transport import credential,request_json,SourceError,finite,refresh_table,utc_stamp,safe_error,timestamp

FRED_URL='https://api.stlouisfed.org/fred/series/observations'
VINTAGE_SERIES=('CPIAUCSL','PAYEMS','INDPRO','GDPC1')

def fetch_fx_observations(asof):
    from loaders.market_currency import FX_SERIES
    from loaders.official_series_refresh import fetch_fred_series_batch
    ids=list(dict.fromkeys(s for s,_ in FX_SERIES.values()));batch=fetch_fred_series_batch(ids);out=[];issues=[]
    for sid in ids:
        frame=batch.get(sid)
        if frame is None or frame.empty:issues.append(sid+': rate unavailable');continue
        for day,raw in zip(frame.Date,frame.Value):
            day=pd.to_datetime(day,errors='coerce');v=finite(raw)
            if pd.notna(day) and day.date()<=asof and v is not None and v>0:out.append({'date':day.date().isoformat(),'series_id':sid,'value':v,'source':'Federal Reserve H.10 via FRED','retrieved_at':utc_stamp()})
    result=pd.DataFrame(out);result.attrs['errors']=issues;return result

def refresh_fx_history(*,live=False,as_of=None,root=None,persist=True):
    frame,report=refresh_table('fred_fx',lambda:fetch_fx_observations(as_of or date.today()),('date','series_id'),live=live,root=root,persist=persist)
    return frame,report

def _vintage_observations(sid, start, asof, *, initial):
    cutoff = asof.isoformat()
    payload = request_json('ALFRED', FRED_URL, params={
        'api_key': credential('FRED_API_KEY'),
        'file_type': 'json',
        'series_id': sid,
        'observation_start': start.isoformat(),
        'observation_end': cutoff,
        'realtime_start': '1776-07-04' if initial else cutoff,
        'realtime_end': cutoff,
        'output_type': 4 if initial else 1,
        'limit': 100000,
    })
    rows = payload.get('observations') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or int(payload.get('count', len(rows))) != len(rows):
        raise SourceError('ALFRED: incomplete vintage response')
    if not initial and (payload.get('realtime_start'), payload.get('realtime_end')) != (cutoff, cutoff):
        raise SourceError('ALFRED: response does not confirm the requested comparison date')
    return rows


def fetch_initial_vintages(sid, start, asof):
    rows = []
    for raw in _vintage_observations(sid, start, asof, initial=True):
        observation = timestamp(raw.get('date'))
        release = timestamp(raw.get('realtime_start'))
        value = finite(raw.get('value'))
        if value is None or observation is None or release is None:
            continue
        if not start <= observation.date() <= release.date() <= asof:
            continue
        rows.append({
            'series_id': sid, 'observation_date': observation.date().isoformat(),
            'initial_release_date': release.date().isoformat(), 'initial_value': value,
            'comparison_as_of': asof.isoformat(), 'source_url': FRED_URL,
        })
    return pd.DataFrame(rows)


def _fetch_comparison_vintage(sid, start, asof):
    rows = []
    for raw in _vintage_observations(sid, start, asof, initial=False):
        observation = timestamp(raw.get('date'))
        first_valid = timestamp(raw.get('realtime_start'))
        last_valid = timestamp(raw.get('realtime_end'))
        value = finite(raw.get('value'))
        if any(day is None for day in (observation, first_valid, last_valid)) or value is None:
            continue
        if start <= observation.date() <= asof and first_valid.date() <= asof <= last_valid.date():
            rows.append((observation.date().isoformat(), value))
    return pd.DataFrame(rows, columns=['observation_date', 'current_value']).drop_duplicates()


def fetch_vintage_comparison(asof):
    start = date(asof.year - 1, 1, 1)
    frames, errors = [], []
    for sid in VINTAGE_SERIES:
        try:
            initial = fetch_initial_vintages(sid, start, asof).drop_duplicates()
            if initial.empty:
                raise SourceError('ALFRED: no usable initial releases')
            comparison = _fetch_comparison_vintage(sid, start, asof)
            paired = initial.merge(comparison, on='observation_date', how='inner', validate='one_to_one')
            if paired.empty:
                raise SourceError('ALFRED: no matched values for the requested comparison date')
            if len(paired) < len(initial):
                errors.append(f'{sid}: {len(initial) - len(paired)} initial releases lack a comparison value')
            paired['comparison_vintage'] = asof.isoformat()
            paired['revision'] = paired['current_value'] - paired['initial_value']
            frames.append(paired)
        except Exception as exc:
            errors.append(f'{sid}: {safe_error(exc)}')
    if not frames:
        raise SourceError('ALFRED: no comparison observations. ' + '; '.join(errors))
    out = pd.concat(frames, ignore_index=True)
    out.attrs['errors'] = errors
    return out

def refresh_vintage_comparison(*,live=False,as_of=None,root=None,persist=True):
    return refresh_table('fred_initial_vintages',lambda:fetch_vintage_comparison(as_of or date.today()),('series_id','observation_date','initial_release_date','comparison_as_of'),live=live,root=root,persist=persist)
