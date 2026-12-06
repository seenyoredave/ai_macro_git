"""EIA-930 and ERCOT public-report acquisitions, with independent retained tables.

EIA periods are UTC hour endings; ERCOT keeps its local operating date,
hour/interval and DST flag intact. Sources are never added together.
"""
from __future__ import annotations
from datetime import date, datetime, timedelta, timezone
from threading import RLock
from zoneinfo import ZoneInfo
import time
import pandas as pd
from loaders.free_api_transport import (SourceError,credential,request_json,finite,
    refresh_table,read_table,utc_stamp,safe_error)
from loaders.acquisition_scope import acquire

EIA_BASE='https://api.eia.gov/v2/electricity/rto/'
EIA_ROUTES={
 'eia930_region':('region-data',('respondent','type')),
 'eia930_fuel':('fuel-type-data',('respondent','fueltype')),
 'eia930_subregion':('region-sub-ba-data',('parent','subba')),
 'eia930_interchange':('interchange-data',('fromba','toba')),
}
ERCOT_BASE='https://api.ercot.com/api/public-reports/'
ERCOT_TOKEN='https://ercotb2c.b2clogin.com/ercotb2c.onmicrosoft.com/B2C_1_PUBAPI-ROPC-FLOW/oauth2/v2.0/token'
ERCOT_CLIENT='fec253ea-0d06-4272-a5e6-b478baeecd70'
ERCOT_ROUTES={
 'ercot_load':('np6-345-cd/act_sys_load_by_wzn','operatingDay',('operatingDay','hourEnding','DSTFlag')),
 'ercot_day_ahead':('np4-190-cd/dam_stlmnt_pnt_prices','deliveryDate',('deliveryDate','hourEnding','settlementPoint','DSTFlag')),
 'ercot_real_time':('np6-905-cd/spp_node_zone_hub','deliveryDate',('deliveryDate','deliveryHour','deliveryInterval','settlementPoint','DSTFlag')),
}
# Hub-level prices, not a selection biased by price outcomes. Retain each hub separately.
HUBS=('HB_NORTH','HB_SOUTH','HB_WEST','HB_HOUSTON')
ERCOT_ZONES={'coast':'Coast','east':'East','farwest':'Far West','north':'North','northc':'North Central',
             'southc':'South Central','southern':'Southern','west':'West','total':'System Total'}


def _ercot_coverage_errors(frame, name, start, end):
    """Check each required series/day against local 23/24/25-hour coverage."""
    daycol = _col(ERCOT_ROUTES[name][1])
    expected_series = tuple(ERCOT_ZONES.values()) if name == 'ercot_load' else HUBS
    counts = frame.groupby([daycol, 'series']).size().to_dict() if not frame.empty else {}
    central = ZoneInfo('America/Chicago')
    errors = []
    for offset in range((end-start).days+1):
        day = start+timedelta(days=offset)
        left = datetime.combine(day, datetime.min.time(), tzinfo=central).astimezone(timezone.utc)
        right = datetime.combine(day+timedelta(days=1), datetime.min.time(), tzinfo=central).astimezone(timezone.utc)
        hours = int((right-left).total_seconds()//3600)
        expected = hours * (4 if name == 'ercot_real_time' else 1)
        missing = [f'{series} {counts.get((day.isoformat(), series), 0)}/{expected}'
                   for series in expected_series if counts.get((day.isoformat(), series), 0) != expected]
        if missing:
            errors.append(f'ERCOT: incomplete operating day {day.isoformat()}: '+', '.join(missing))
    return errors

def normalize_eia(rows,dimensions,*,start,end,source):
    out=[]
    seen={}
    errors=[]
    for row in rows:
        if not isinstance(row,dict) or any(k not in row for k in ('period','value',*dimensions)):
            errors.append('EIA-930: missing field'); continue
        stamp=pd.to_datetime(row['period'],errors='coerce',utc=True)
        unit=str(row.get('value-units') or '').strip()
        val=finite(row['value'])
        parts=tuple(str(row[k] or '').strip() for k in dimensions)
        if pd.isna(stamp) or not start<=stamp<=end or not all(parts) or not unit or val is None:
            errors.append('EIA-930: missing or invalid observation');continue
        stamp=stamp.isoformat()
        key=(stamp,*parts,unit)
        if key in seen:
            if seen[key]!=val:
                errors.append('EIA-930: conflicting observations for same period/identity');seen[key]=None
            continue
        seen[key]=val
        out.append({'period':stamp,**dict(zip(dimensions,parts)),'unit':unit,'value':val,
                    **{k:str(v) for k,v in row.items() if k.endswith('-name') and v is not None},
                    'source_url':source,'retrieved_at':utc_stamp()})
    frame=pd.DataFrame([r for r in out if seen[(r['period'],*(r[k] for k in dimensions),r['unit'])] is not None])
    frame.attrs['errors']=sorted(set(errors));return frame

def fetch_eia_route(name, start, end):
    route,dimensions=EIA_ROUTES[name];url=EIA_BASE+route+'/data/'
    key=credential('EIA_API_KEY')
    start,end=pd.Timestamp(start,tz='UTC'),pd.Timestamp(end,tz='UTC')
    common=[('api_key',key),('frequency','hourly'),('data[]','value'),
            ('start',start.strftime('%Y-%m-%dT%H')),('end',end.strftime('%Y-%m-%dT%H')),('length',5000)]
    for i,col in enumerate(('period',*dimensions)):
        common.extend([(f'sort[{i}][column]',col),(f'sort[{i}][direction]','asc')])
    # Small revision windows; do not silently call a truncated page a complete dataset.
    rows=[];offset=0;total=None;errors=[]
    page = 1
    while total is None or offset<total:
        if offset>=250000:
            errors.append('EIA-930: bounded request window incomplete');break
        try:
            payload=request_json('EIA-930',url,params=[*common,('offset',offset)])
            response=payload['response'];batch=response['data'];n=int(response['total'])
            if not isinstance(batch,list) or n<0: raise SourceError('EIA-930: unexpected response shape')
            if total is not None and n!=total:
                errors.append('EIA-930: provider total changed during pagination')
            total=n
            if not batch:
                if offset<total: errors.append('EIA-930: incomplete page sequence')
                break
            rows.extend(batch);offset+=len(batch)
            page += 1
        except Exception as exc:
            errors.append(f'page {page}: {safe_error(exc)}')
            break
    frame=normalize_eia(rows,dimensions,start=start,end=end,source=url)
    frame.attrs['errors']=sorted(set(frame.attrs.get('errors',[])+errors));return frame

class ErcotClient:
    """Token stays only in process memory. No password in URL, cache or report."""
    def __init__(self):
        self.key=credential('ERCOT_API_KEY');self.username=credential('ERCOT_USERNAME');self.password=credential('ERCOT_PASSWORD')
        self._token='';self._until=0.;self._lock=RLock()
    def token(self,force=False):
        with self._lock:
            if not force and self._token and time.monotonic()<self._until:return self._token
            body={'username':self.username,'password':self.password,'grant_type':'password',
                  'scope':f'openid {ERCOT_CLIENT} offline_access','client_id':ERCOT_CLIENT,'response_type':'id_token'}
            response=request_json('ERCOT authentication',ERCOT_TOKEN,method='POST',data=body,
                headers={'Content-Type':'application/x-www-form-urlencoded'},attempts=1,limit=1_000_000)
            token=response.get('id_token');lifetime=finite(response.get('expires_in'))
            if not isinstance(token,str) or not token or not lifetime or lifetime<=60:
                raise SourceError('ERCOT authentication: no usable ID token')
            self._token=token;self._until=time.monotonic()+min(3600,lifetime)-60
            return token
    def get(self,path,params):
        for retry in (False,True):
            try:
                return request_json('ERCOT',ERCOT_BASE+path,params=params,
                    headers={'Authorization':'Bearer '+self.token(force=retry),'Ocp-Apim-Subscription-Key':self.key})
            except SourceError as exc:
                if str(exc)!='ERCOT: HTTP 401' or retry: raise
        raise SourceError('ERCOT authentication failed')

def _col(value): return ''.join(c for c in str(value).casefold() if c.isalnum())

def parse_ercot_page(payload):
    fields=[str(f['name']) for f in payload.get('fields',[])]
    data=payload.get('data');meta=payload.get('_meta')
    if not fields or len({_col(x) for x in fields})!=len(fields) or not isinstance(data,list) or not isinstance(meta,dict):
        raise SourceError('ERCOT: unexpected report schema')
    if any(not isinstance(row,list) or len(row)!=len(fields) for row in data):
        raise SourceError('ERCOT: invalid row width')
    pages = int(meta['totalPages'])
    if pages < 0 or (pages == 0 and data):
        raise SourceError('ERCOT: invalid totalPages')
    return [dict(zip((_col(x) for x in fields),r)) for r in data],pages

def fetch_ercot_report(client,name,start,end):
    path,dayfield,keys=ERCOT_ROUTES[name]
    # Use single-hub filters: settlement-point parameters are exact identifiers.
    # Weather-zone load is published for the complete operating day.
    filters=[{}] if name=='ercot_load' else [{'settlementPoint':hub} for hub in HUBS]
    observations=[];errors=[]
    for extra in filters:
        page=1;pages=1;advertised=None;seen=set()
        while page<=pages and page<=30:
            hub = extra.get('settlementPoint')
            request_label = f'page {page} for {hub}' if hub else f'page {page}'
            try:
                payload=client.get(path,{dayfield+'From':str(start),dayfield+'To':str(end),**extra,'page':page,'size':5000})
                rows,reported=parse_ercot_page(payload)
                if advertised is not None and reported != advertised:
                    errors.append(f'{request_label}: ERCOT: totalPages changed from {advertised} to {reported}')
                advertised = reported
                # Do not let a later response erase previously advertised pages.
                pages = max(pages, reported)
                if not rows and (page < pages or reported > 0):
                    errors.append(f'{request_label}: ERCOT: unexpectedly empty page')
                if rows and page > reported:
                    errors.append(f'{request_label}: ERCOT: page exceeds reported totalPages')
                for row in rows:
                    identity = tuple(str(row.get(_col(key))) for key in keys)
                    if identity in seen:
                        errors.append(f'{request_label}: ERCOT: repeated observation identity')
                    seen.add(identity)
                observations.extend(rows);page+=1
            except Exception as exc:
                errors.append(f'{request_label}: {safe_error(exc)}')
                break
        if page<=pages and page>30:errors.append('ERCOT: pagination bound reached')
    fields=tuple(_col(k) for k in keys);output=[]
    zone_names=ERCOT_ZONES
    for row in observations:
        try:
            day=date.fromisoformat(str(row[_col(dayfield)])[:10]);identity={key:str(row[key]) for key in fields if key in row and row[key] is not None}
        except (KeyError,ValueError):errors.append('ERCOT: invalid operating date');continue
        # DST flag is mandatory: two repeated local hours must not be conflated.
        if not start<=day<=end or len(identity)!=len(fields):errors.append('ERCOT: invalid report identity');continue
        identity[_col(dayfield)]=day.isoformat()
        if name=='ercot_load':
            for col,zone in zone_names.items():
                value=finite(row.get(col))
                if value is not None and value>=0:
                    output.append({**identity,'series':zone,'unit':'MW','value':value,'source_url':ERCOT_BASE+path,'retrieved_at':utc_stamp()})
        else:
            val=finite(row.get('settlementpointprice'))
            if val is not None and identity.get('settlementpoint') in HUBS:
                output.append({**identity,'series':identity['settlementpoint'],'unit':'USD/MWh','value':val,'source_url':ERCOT_BASE+path,'retrieved_at':utc_stamp()})
    frame=pd.DataFrame(output)
    if not frame.empty:
        unique=[*fields,'series','unit'];different=frame.groupby(unique,dropna=False)['value'].transform('nunique').gt(1)
        if different.any():errors.append('ERCOT: conflicting duplicate report observations')
        frame=frame.loc[~different].drop_duplicates(unique)
    errors.extend(_ercot_coverage_errors(frame,name,start,end))
    frame.attrs['errors']=sorted(set(errors));return frame

def _window(name,asof,root=None):
    # Reacquire a short overlapping revision window, catch up over a maximum of
    # 14 days in one refresh. Retained observations never disappear.
    # ERCOT requests already cover a date range per hub/route. Re-request the
    # entire bounded window so gaps (including missing days at either edge and
    # partial dates) cannot be hidden by a newer retained observation.
    if name in ERCOT_ROUTES:
        end=asof-timedelta(days=1)
        return end-timedelta(days=13),end
    old=read_table(name,root=root)
    column='period'
    latest=pd.to_datetime(old[column],errors='coerce',utc=True).max() if column in old else pd.NaT
    end=asof-timedelta(days=1)
    start=max(end-timedelta(days=13),latest.date()-timedelta(days=2)) if pd.notna(latest) else end-timedelta(days=6)
    return min(start,end),end

def load_grid_operations(*,live=False,as_of=None,root=None,persist=True):
    asof=as_of or date.today();frames={};reports={};client=None;auth_error=None
    for name,(route,dimensions) in EIA_ROUTES.items():
        def fetch(name=name):
            a,b=_window(name,asof,root);return fetch_eia_route(name,datetime.combine(a,datetime.min.time())+timedelta(hours=1),datetime.combine(b+timedelta(days=1),datetime.min.time()))
        frames[name],reports[name]=refresh_table(name,fetch,('period',*dimensions,'unit'),live=live,root=root,persist=persist)
    for name,(path,dayfield,keys) in ERCOT_ROUTES.items():
        def fetch(name=name):
            nonlocal client,auth_error
            if auth_error:raise SourceError(auth_error)
            if client is None:
                try:client=ErcotClient();client.token()
                except Exception as exc:auth_error=safe_error(exc);raise SourceError(auth_error) from None
            a,b=_window(name,asof,root);return fetch_ercot_report(client,name,a,b)
        frames[name],reports[name]=refresh_table(name,fetch,(*(_col(k) for k in keys),'series','unit'),live=live,root=root,persist=persist)
    return {'tables':frames,'reports':reports}

def eia_daily(frame):
    """Complete UTC day sums and observed-hour coverage. No invented missing hours."""
    if frame.empty or not {'period','respondent','type','unit','value'}.issubset(frame):return pd.DataFrame()
    data=frame.copy();data['time']=pd.to_datetime(data.period,errors='coerce',utc=True);data['value']=pd.to_numeric(data.value,errors='coerce')
    data=data.dropna(subset=['time','value']);data['date']=(data.time-pd.Timedelta(seconds=1)).dt.date.astype(str)
    out=data.groupby(['date','respondent','type','unit']).agg(observed_hours=('time','nunique'),mean_hourly=('value','mean'),peak_hourly=('value','max'),observed_sum=('value','sum')).reset_index()
    out['complete_day']=out.observed_hours.eq(24);return out
