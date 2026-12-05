"""USGS monitored water conditions and EPA NPDES evidence. A nearby gauge or
candidate facility is geographic context, not proof of a campus's water use."""
from __future__ import annotations
from collections import Counter
from datetime import date,timedelta
from urllib.parse import urlparse
import hashlib,json,math,re
import pandas as pd
from loaders.free_api_transport import SourceError,credential,request_json,finite,refresh_table,utc_stamp,safe_error

USGS='https://api.waterdata.usgs.gov/ogcapi/v1/collections/'
EPA='https://echodata.epa.gov/echo/'
USGS_PARAMETERS={'00060':('latest-daily','Streamflow','00003'),'72019':('latest-continuous','Groundwater depth below land surface',None),'62610':('latest-continuous','Groundwater elevation NAVD88',None)}

def campus_cells(registry,max_cells=12):
    cells=Counter()
    if not isinstance(registry,pd.DataFrame) or not {'Latitude','Longitude'}.issubset(registry):return []
    for lat,lon in zip(registry.Latitude,registry.Longitude):
        lat,lon=finite(lat),finite(lon)
        if lat is not None and lon is not None and 18<=lat<=72 and -180<=lon<=-60:cells[(math.floor(lon),math.floor(lat))]+=1
    return sorted(cells.items(),key=lambda x:(-x[1],x[0]))[:max_cells]

def normalize_usgs(features,parameter,asof):
    out=[];errors=[];collection,metric,stat=USGS_PARAMETERS[parameter]
    for f in features:
        p=f.get('properties') or {};geometry=f.get('geometry') or {};point=geometry.get('coordinates') or []
        value=finite(p.get('value'));stamp=pd.to_datetime(p.get('time'),utc=True,errors='coerce')
        series=str(p.get('time_series_id') or '');location=str(p.get('monitoring_location_id') or '');unit=str(p.get('unit_of_measure') or '')
        if p.get('parameter_code')!=parameter or (stat and p.get('statistic_id')!=stat):continue
        if not series or not location or not unit or value is None or pd.isna(stamp) or stamp.date()>asof:errors.append('USGS: invalid or future observation');continue
        out.append({'time_series_id':series,'location_id':location,'parameter':parameter,'metric':metric,'statistic':str(p.get('statistic_id') or 'instantaneous'),'time':stamp.isoformat(),'value':value,'unit':unit,'approval_status':str(p.get('approval_status') or ''),'qualifier':json.dumps(p.get('qualifier'),ensure_ascii=False),'latitude':point[1] if geometry.get('type')=='Point' and len(point)>=2 else None,'longitude':point[0] if geometry.get('type')=='Point' and len(point)>=2 else None,'station_name':str(p.get('monitoring_location_name') or ''),'source_url':USGS+collection+'/items','retrieved_at':utc_stamp()})
    frame=pd.DataFrame(out);frame.attrs['errors']=sorted(set(errors));return frame

def fetch_usgs_cell(cell,parameter,asof):
    lon,lat=cell;collection,metric,stat=USGS_PARAMETERS[parameter];url=USGS+collection+'/items';key=credential('USGS_API_KEY')
    params={'f':'json','limit':1000,'bbox':f'{lon},{lat},{lon+1},{lat+1}','parameter_code':parameter}
    if stat:params['statistic_id']=stat
    rows=[];errors=[];visited=set()
    while url and len(visited)<20:
        if url in visited:errors.append('USGS: repeated pagination URL');break
        visited.add(url)
        try:
            payload=request_json('USGS',url,params=params,headers={'X-Api-Key':key});features=payload.get('features')
            if not isinstance(features,list):raise SourceError('USGS: malformed feature collection')
            rows.extend(features);url=next((x.get('href') for x in payload.get('links',[]) if x.get('rel')=='next'),None);params=None
            if url and (urlparse(url).scheme!='https' or urlparse(url).netloc!='api.waterdata.usgs.gov' or not urlparse(url).path.startswith('/ogcapi/')):raise SourceError('USGS: invalid continuation endpoint')
        except Exception as exc:errors.append(safe_error(exc));break
    if url and len(visited)>=20:errors.append('USGS: pagination bound reached')
    frame=normalize_usgs(rows,parameter,asof);frame.attrs['errors']=sorted(set(frame.attrs.get('errors',[])+errors));return frame

def fetch_usgs(registry,asof):
    frames=[];errors=[]
    for cell,count in campus_cells(registry):
        for parameter in USGS_PARAMETERS:
            try:
                f=fetch_usgs_cell(cell,parameter,asof);errors.extend(f.attrs.get('errors',[]))
                if not f.empty:frames.append(f)
            except Exception as exc:errors.append(safe_error(exc))
    if not frames:raise SourceError('USGS: no monitored observations in selected campus regions'+(' ('+errors[0]+')' if errors else ''))
    out=pd.concat(frames,ignore_index=True);keys=['time_series_id','parameter','statistic','time','unit'];bad=out.groupby(keys,dropna=False).value.transform('nunique').gt(1)
    if bad.any():errors.append('USGS: conflicting observations')
    out=out.loc[~bad].drop_duplicates(keys);out.attrs['errors']=sorted(set(errors));return out

def _result(payload):
    result=payload.get('Results') if isinstance(payload,dict) else None
    if not isinstance(result,dict) or 'error' in str(result.get('Message','')).casefold():raise SourceError('EPA ECHO: unexpected application response')
    return result

def fetch_epa_permits(asof):
    # 518210 = computing infrastructure providers, data processing, web hosting.
    # Facilities are candidates from EPA's industry filter, not assigned campus permits.
    url=EPA+'cwa_rest_services.get_facilities'
    payload=_result(request_json('EPA ECHO',url,params={'output':'JSON','p_naics':'518210','responseset':500}))
    facilities=payload.get('Facilities') or payload.get('Facility') or [];qid=payload.get('QueryID');errors=[]
    if isinstance(facilities,dict):facilities=[facilities]
    try:count=int(payload.get('QueryRows') or len(facilities))
    except (TypeError,ValueError):count=len(facilities)
    if qid and count>len(facilities):
        records=[]
        for page in range(1,min(20,(count+499)//500)+1):
            try:
                p=_result(request_json('EPA ECHO',EPA+'cwa_rest_services.get_qid',params={'output':'JSON','qid':qid,'pageno':page,'responseset':500}));batch=p.get('Facilities') or p.get('Facility') or []
                if isinstance(batch,dict):batch=[batch]
                if not batch:break
                records.extend(batch)
            except Exception as exc:errors.append(safe_error(exc));break
        if records:facilities=records
    out=[]
    for f in facilities:
        if not isinstance(f,dict):continue
        ids=re.findall(r'\b[A-Z]{2}[A-Z0-9]{7}\b',str(f.get('CWPIDs') or f.get('NPDESIDs') or f.get('SourceID') or f.get('NPDESID') or ''))
        for permit in ids:
            out.append({'permit_id':permit,'as_of':asof.isoformat(),'facility_name':str(f.get('FacName') or ''),'registry_id':str(f.get('RegistryID') or ''),'state':str(f.get('FacState') or ''),'latitude':finite(f.get('FacLat')),'longitude':finite(f.get('FacLong')),'industry_screen':'NAICS 518210','source_url':url,'retrieved_at':utc_stamp()})
    frame=pd.DataFrame(out)
    if not frame.empty:frame=frame.drop_duplicates(['permit_id','as_of'])
    if count>len(facilities):errors.append('EPA ECHO: facility search coverage incomplete')
    frame.attrs['errors']=sorted(set(errors));return frame

def explicit_permits(registry):
    result=set()
    if 'Water Permit or Utility Record' not in registry:return []
    for text in registry['Water Permit or Utility Record'].fillna('').astype(str):
        if 'npdes' in text.casefold():result.update(re.findall(r'\b[A-Z]{2}[A-Z0-9]{7}\b',text.upper()))
    return sorted(result)

def fetch_epa_discharges(registry,asof):
    # Preserve the published chart payload with permit, period and parameter identity.
    # Do not infer numerical discharge quantities from unknown response fields.
    url=EPA+'eff_rest_services.get_effluent_chart';start=asof-timedelta(days=365);out=[];errors=[]
    for permit in explicit_permits(registry)[:20]:
        try:
            p=request_json('EPA ECHO',url,params={'output':'JSON','p_id':permit,'parameter_code':'50050','start_date':start.strftime('%m/%d/%Y'),'end_date':asof.strftime('%m/%d/%Y')});result=_result(p)
            if not result or not any(isinstance(v,(dict,list)) and v for v in result.values()):raise SourceError('EPA ECHO: no discharge chart observations')
            encoded=json.dumps(result,ensure_ascii=False,sort_keys=True,separators=(',',':'))
            out.append({'permit_id':permit,'parameter_code':'50050','start_date':start.isoformat(),'end_date':asof.isoformat(),'chart_json':encoded,'source_url':url,'retrieved_at':utc_stamp()})
        except Exception as exc:errors.append(safe_error(exc))
    frame=pd.DataFrame(out);frame.attrs['errors']=sorted(set(errors));return frame

def load_water_observations(registry,*,live=False,as_of=None,root=None,persist=True):
    asof=as_of or date.today();tables={};reports={}
    sources={'usgs_water':(lambda:fetch_usgs(registry,asof),('time_series_id','parameter','statistic','time','unit')),'epa_permits':(lambda:fetch_epa_permits(asof),('permit_id','as_of')),'epa_discharge_charts':(lambda:fetch_epa_discharges(registry,asof),('permit_id','parameter_code','start_date','end_date'))}
    for name,(fn,keys) in sources.items():
        tables[name],reports[name]=refresh_table(name,fn,keys,live=live and (name!='epa_discharge_charts' or bool(explicit_permits(registry))),root=root,persist=persist)
    return {'tables':tables,'reports':reports,'selected_cells':len(campus_cells(registry)),'selected_campuses':sum(n for _,n in campus_cells(registry))}
