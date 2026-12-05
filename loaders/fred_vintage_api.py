"""Separate official rate cache and initial-release comparison; no archive rewrite."""
from datetime import date,timedelta
import pandas as pd
from loaders.free_api_transport import credential,request_json,SourceError,finite,refresh_table,utc_stamp,safe_error
from loaders.acquisition_scope import acquire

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

def fetch_initial_vintages(sid,start,asof):
    key=credential('FRED_API_KEY')
    payload=request_json('ALFRED',FRED_URL,params={'api_key':key,'file_type':'json','series_id':sid,'observation_start':str(start),'observation_end':str(asof),'realtime_start':'1776-07-04','realtime_end':str(asof),'output_type':4,'limit':100000})
    raw=payload.get('observations')
    if not isinstance(raw,list) or int(payload.get('count',len(raw)))>len(raw):raise SourceError('ALFRED: incomplete vintage response')
    rows=[]
    for r in raw:
        obs=pd.to_datetime(r.get('date'),errors='coerce');release=pd.to_datetime(r.get('realtime_start'),errors='coerce');v=finite(r.get('value'))
        if v is None or pd.isna(obs) or pd.isna(release) or not obs.date()<=release.date()<=asof:continue
        rows.append({'series_id':sid,'observation_date':obs.date().isoformat(),'initial_release_date':release.date().isoformat(),'initial_value':v,'comparison_as_of':asof.isoformat(),'source_url':FRED_URL})
    return pd.DataFrame(rows)

def fetch_vintage_comparison(asof):
    from loaders.official_series_refresh import fetch_fred_series_batch
    start=date(asof.year-1,1,1);current=fetch_fred_series_batch(VINTAGE_SERIES,start_date=start.isoformat());frames=[];errors=[]
    for sid in VINTAGE_SERIES:
        try:
            initial=fetch_initial_vintages(sid,start,asof)
            if initial.empty:raise SourceError('ALFRED: no usable initial releases')
            latest=current.get(sid,pd.DataFrame())
            if not latest.empty:
                latest=latest.assign(observation_date=pd.to_datetime(latest.Date).dt.date.astype(str)).rename(columns={'Value':'current_value'})
                initial=initial.merge(latest[['observation_date','current_value']],on='observation_date',how='left',validate='many_to_one')
                initial['revision']=initial.current_value-initial.initial_value
            frames.append(initial)
        except Exception as exc:errors.append(sid+': '+safe_error(exc))
    if not frames:raise SourceError('ALFRED: no comparison observations')
    out=pd.concat(frames,ignore_index=True);out.attrs['errors']=errors;return out

def refresh_vintage_comparison(*,live=False,as_of=None,root=None,persist=True):
    return refresh_table('fred_initial_vintages',lambda:fetch_vintage_comparison(as_of or date.today()),('series_id','observation_date','initial_release_date','comparison_as_of'),live=live,root=root,persist=persist)
