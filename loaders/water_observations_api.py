"""USGS monitored water conditions and EPA NPDES evidence. A nearby gauge or
candidate facility is geographic context, not proof of a campus's water use."""
from __future__ import annotations
from collections import Counter
from datetime import date,timedelta
from urllib.parse import urlparse
import hashlib,json,math,re
from io import BytesIO
from zipfile import ZipFile
from loaders.acquisition_scope import acquire
from loaders.free_api_transport import request_bytes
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
    out=[];rejected=Counter();collection,metric,stat=USGS_PARAMETERS[parameter]
    for f in features:
        p=f.get('properties') or {};geometry=f.get('geometry') or {};point=geometry.get('coordinates') or []
        value=finite(p.get('value'));stamp=pd.to_datetime(p.get('time'),utc=True,errors='coerce')
        series=str(p.get('time_series_id') or '');location=str(p.get('monitoring_location_id') or '');unit=str(p.get('unit_of_measure') or '')
        if p.get('parameter_code')!=parameter or (stat and p.get('statistic_id')!=stat):continue
        if not series or not location or not unit:
            rejected['missing series, location or unit']+=1;continue
        if pd.isna(stamp):
            rejected['invalid observation timestamp']+=1;continue
        if stamp.date()>asof:
            rejected['observation after as-of date']+=1;continue
        if value is None:
            rejected['missing or non-finite measurement']+=1;continue
        out.append({'time_series_id':series,'location_id':location,'parameter':parameter,'metric':metric,'statistic':str(p.get('statistic_id') or 'instantaneous'),'time':stamp.isoformat(),'value':value,'unit':unit,'approval_status':str(p.get('approval_status') or ''),'qualifier':json.dumps(p.get('qualifier'),ensure_ascii=False),'latitude':point[1] if geometry.get('type')=='Point' and len(point)>=2 else None,'longitude':point[0] if geometry.get('type')=='Point' and len(point)>=2 else None,'station_name':str(p.get('monitoring_location_name') or ''),'source_url':USGS+collection+'/items','retrieved_at':utc_stamp()})
    frame=pd.DataFrame(out);frame.attrs['errors']=[f'USGS: {parameter}: {reason} ({count} rows)' for reason,count in sorted(rejected.items())];return frame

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
    if not isinstance(result,dict) or result.get('Error') or 'error' in str(result.get('Message','')).casefold():raise SourceError('EPA ECHO: application-level error or unexpected response')
    return result

# Official EPA data sources, both ICIS-NPDES. The first is a selective
# feature-service query; the second is a complete weekly bulk extract.
# https://echo.epa.gov/tools/map-service
# https://echo.epa.gov/tools/data-downloads/icis-npdes-discharge-points-download-summary
EPA_OUTFALL_LAYER='https://services.arcgis.com/cJ9YHowT8TU7DUyn/ArcGIS/rest/services/ECHO_NPDES_Facilities_Outfalls/FeatureServer/0'
EPA_OUTFALL_ZIP='https://echo.epa.gov/files/echodownloads/npdes_outfalls_layer.zip'
EPA_INDUSTRY='518210'
EPA_CONTROL='ME0100064'
EPA_FIELDS=('external_permit_nmbr','facility_name','state_code','naics_codes','latitude83','longitude83','latlong_type','permit_status_code','permit_type_code','perm_feature_nmbr')
EPA_OUTPUT=('permit_id','as_of','facility_name','registry_id','state','latitude','longitude','industry_screen','reported_naics','permit_status_code','permit_type_code','outfall_count','coordinate_basis','source_url','retrieved_at')


def _code_match(value):
    return EPA_INDUSTRY in re.findall(r'(?<![0-9])[0-9]{6}(?![0-9])',str(value or ''))


def _epa_result(rows,asof,url,*,complete=True,errors=(),require_control=False):
    """Normalize by permit, without treating an outfall coordinate as facility location."""
    groups={};control=[];issues=list(errors);seen=0;valid=0
    for r in rows:
        seen+=1
        if not isinstance(r,dict):raise SourceError('EPA outfall: malformed record')
        pid=str(r.get('external_permit_nmbr') or '').strip().upper()
        match=_code_match(r.get('naics_codes'))
        if not re.fullmatch(r'[A-Z]{2}[A-Z0-9]{7}',pid):
            if match:issues.append('EPA outfall: matched industry row missing valid permit identity')
            continue
        valid+=1
        if pid==EPA_CONTROL:control.append(r)
        if match:groups.setdefault(pid,[]).append(r)
    if not valid and seen:raise SourceError('EPA outfall: no valid permit identities')
    if require_control and not control:
        issues.append('EPA outfall: known permit control absent')
    stamp=utc_stamp();out=[]
    for pid,items in sorted(groups.items()):
        def text(field):
            return '; '.join(sorted({str(r.get(field)).strip() for r in items if r.get(field) is not None and str(r.get(field)).strip()}))
        # Only an explicitly labelled facility point, if unique, supplies the
        # permit table's coordinates. All other points are outfall context.
        points=set()
        for r in items:
            kind=str(r.get('latlong_type') or '').casefold().strip()
            lat,lon=finite(r.get('latitude83')),finite(r.get('longitude83'))
            if kind in {'facility','facility location','facility coordinates'} and lat is not None and lon is not None and -90<=lat<=90 and -180<=lon<=180:
                points.add((lat,lon))
        lat,lon=next(iter(points)) if len(points)==1 else (None,None)
        features={str(r.get('perm_feature_nmbr')).strip() for r in items if r.get('perm_feature_nmbr') is not None and str(r.get('perm_feature_nmbr')).strip()}
        out.append(dict(permit_id=pid,as_of=asof.isoformat(),facility_name=text('facility_name'),registry_id='',state=text('state_code'),latitude=lat,longitude=lon,industry_screen='NAICS '+EPA_INDUSTRY,reported_naics=text('naics_codes'),permit_status_code=text('permit_status_code'),permit_type_code=text('permit_type_code'),outfall_count=len(features),coordinate_basis='facility NAD83' if len(points)==1 else 'facility coordinate unresolved',source_url=url,retrieved_at=stamp))
    frame=pd.DataFrame(out,columns=EPA_OUTPUT)
    frame.attrs.update(errors=sorted(set(issues)),query_rows=len(out),verified_empty=bool(complete and not issues and not out),complete=bool(complete and not issues),control_verified=bool(control),source_records=seen,valid_permit_rows=valid,acquisition_url=url)
    return frame,control


def _arcgis_json(params):
    result=request_json('EPA outfall ArcGIS',EPA_OUTFALL_LAYER+'/query',params={'f':'json',**params},timeout=45,attempts=1)
    if not isinstance(result,dict) or result.get('error'):raise SourceError('EPA outfall ArcGIS: application-level query error')
    return result


def _epa_arcgis(asof):
    # Standard ArcGIS returnIdsOnly avoids transfer-limit truncation. Include
    # a real EPA permit in the same selection to detect ignored filters.
    where=f"naics_codes LIKE '%{EPA_INDUSTRY}%' OR external_permit_nmbr = '{EPA_CONTROL}'"
    ids=_arcgis_json({'where':where,'returnIdsOnly':'true','returnGeometry':'false'})
    raw=ids.get('objectIds')
    if ids.get('objectIdFieldName','').casefold()!='objectid' or not isinstance(raw,list) or any(type(x)!=int for x in raw) or len(set(raw))!=len(raw) or ids.get('exceededTransferLimit'):
        raise SourceError('EPA outfall ArcGIS: invalid or incomplete object-ID selection')
    rows=[];issues=[];seen=set();keys=['OBJECTID',*EPA_FIELDS]
    for i in range(0,len(raw),150):
        part=raw[i:i+150]
        try:
            payload=_arcgis_json({'objectIds':','.join(map(str,part)),'outFields':','.join(keys),'returnGeometry':'false'})
            features=payload.get('features')
            if not isinstance(features,list) or payload.get('exceededTransferLimit'):raise SourceError('EPA outfall ArcGIS: incomplete feature response')
            for f in features:
                a=f.get('attributes') if isinstance(f,dict) else None
                if not isinstance(a,dict) or not set(keys)<=set(a) or a.get('OBJECTID') not in part or a['OBJECTID'] in seen:
                    issues.append('EPA outfall ArcGIS: invalid or repeated feature identity');continue
                seen.add(a['OBJECTID'])
                if a['external_permit_nmbr']!=EPA_CONTROL and not _code_match(a['naics_codes']):
                    issues.append('EPA outfall ArcGIS: nonmatching feature returned');continue
                rows.append(a)
        except Exception as exc:issues.append(safe_error(exc))
    if seen!=set(raw):issues.append('EPA outfall ArcGIS: selected feature coverage incomplete')
    return _epa_result(rows,asof,EPA_OUTFALL_LAYER+'/query',complete=not issues,errors=issues,require_control=True)


def _epa_bulk(blob,asof):
    # EPA publishes exactly NPDES_OUTFALLS_LAYER.csv. Parse in bounded memory;
    # do not load the entire national table into a dataframe or retain it.
    with ZipFile(BytesIO(blob)) as z:
        files=[i for i in z.infolist() if i.filename.rsplit('/',1)[-1].upper()=='NPDES_OUTFALLS_LAYER.CSV']
        if len(files)!=1 or files[0].file_size>1_500_000_000:raise SourceError('EPA outfall bulk: missing or oversized documented CSV')
        required={x.upper() for x in EPA_FIELDS};rows=[];total=0;valid=0
        # The archive is published as CSV; cp1252 is a lossless fallback for
        # legacy agency text. A decode error restarts the complete parse.
        for encoding in ('utf-8-sig','cp1252'):
            rows=[];total=valid=0
            try:
                with z.open(files[0]) as f:
                    for chunk in pd.read_csv(f,dtype=str,keep_default_na=False,usecols=lambda x:x.strip().upper() in required,chunksize=40_000,encoding=encoding):
                        chunk.columns=[x.strip().lower() for x in chunk.columns]
                        if not set(EPA_FIELDS)<=set(chunk.columns):raise SourceError('EPA outfall bulk: documented CSV columns missing')
                        total+=len(chunk);ident=chunk.external_permit_nmbr.str.strip().str.upper()
                        valid+=int(ident.str.fullmatch(r'[A-Z]{2}[A-Z0-9]{7}').sum())
                        # Keep industry and independent control rows only.
                        match=chunk.naics_codes.str.contains(r'(?<![0-9])518210(?![0-9])',regex=True)|ident.eq(EPA_CONTROL)
                        rows.extend(chunk.loc[match].to_dict('records'))
                break
            except UnicodeDecodeError:
                if encoding=='cp1252':raise SourceError('EPA outfall bulk: CSV encoding invalid') from None
        if total==0 or valid==0:raise SourceError('EPA outfall bulk: national table contains no valid permit records')
    frame,control=_epa_result(rows,asof,EPA_OUTFALL_ZIP)
    frame.attrs.update(source_records=total,valid_permit_rows=valid,source_sha256=hashlib.sha256(blob).hexdigest())
    return frame,control


def _epa_acquire(asof):
    def fetch():
        partial=None;errors=[]
        try:
            frame,control=_epa_arcgis(asof)
            if frame.attrs.get('complete'):return frame,control
            partial=(frame,control);errors.extend(frame.attrs.get('errors',[]))
        except Exception as exc:errors.append(safe_error(exc))
        try:
            blob=request_bytes('EPA outfall bulk',EPA_OUTFALL_ZIP,timeout=90,limit=150_000_000,attempts=1)
            frame,control=_epa_bulk(blob,asof)
            frame.attrs['alternate_source_notes']=errors
            if partial is not None and not partial[0].empty and (not frame.attrs.get('complete') or not partial[0].permit_id.isin(frame.permit_id).all()):
                # A complete bulk scan may still contain invalid industry rows.
                # Keep compatible valid permits independently from either route.
                other=partial[0].loc[~partial[0].permit_id.isin(frame.permit_id)]
                merged=pd.concat([frame,other],ignore_index=True)
                merged.attrs.update(frame.attrs);merged.attrs['query_rows']=len(merged)
                merged.attrs['verified_empty']=False;merged.attrs['complete']=False;merged.attrs['errors']=sorted(set(frame.attrs.get('errors',[])+errors+['EPA outfall: alternate extracts differ or incomplete; valid permits retained']))
                return merged,control or partial[1]
            return frame,control
        except Exception as exc:
            errors.append(safe_error(exc))
            if partial is not None and not partial[0].empty:
                partial[0].attrs['errors']=sorted(set(errors));return partial
            raise SourceError('EPA outfall acquisition failed: '+'; '.join(errors)) from None
    return acquire(('EPA','ICIS-NPDES-outfalls',asof.isoformat()),fetch)[0]


def fetch_epa_permits(asof):
    return _epa_acquire(asof)[0]


def verify_epa_permit(asof):
    _,control=_epa_acquire(asof)
    return pd.DataFrame([{'permit_id':r['external_permit_nmbr'],'facility_name':r.get('facility_name')} for r in control]).drop_duplicates() if control else pd.DataFrame(columns=['permit_id','facility_name'])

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
