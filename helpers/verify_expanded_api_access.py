"""Read-only, credential-safe probes for the additional free endpoints."""
from datetime import date,timedelta,datetime
from pathlib import Path
import sys
import argparse
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from loaders.free_api_transport import credential,request_json,finite,SourceError,safe_error
from loaders.grid_operations_api import ErcotClient,fetch_ercot_report,fetch_eia_route
from loaders.edinet_api import fetch_annual_filing, load_japanese_annual_metrics
from loaders.water_observations_api import fetch_usgs_cell,fetch_epa_permits,verify_epa_permit
from loaders.fred_vintage_api import fetch_initial_vintages
from loaders.acquisition_scope import acquisition_scope

def nonempty(frame,label):
    if frame.empty:raise SourceError(label+': no usable observations')
    return f'{len(frame)} observations'

def fred():
    p=request_json('FRED','https://api.stlouisfed.org/fred/series/observations',params={'api_key':credential('FRED_API_KEY'),'series_id':'CPIAUCSL','file_type':'json','sort_order':'desc','limit':2})
    if not any(finite(r.get('value')) is not None for r in p.get('observations',[])):raise SourceError('FRED: no numeric observations')
    return 'valid CPI observation'

def pulse():
    from loaders.connectivity_loader import _pulse_data
    p=_pulse_data('/ixp/country',credential('PULSE_API_TOKEN'),{'country':'US','start_date':(date.today()-timedelta(days=90)).isoformat()})
    if not p:raise SourceError('Pulse: no US exchange observations')
    return 'valid US exchange response'

def sec():
    from loaders.edgar_client import fetch_company_facts
    credential('SEC_USER_AGENT');p=fetch_company_facts('0000320193')
    if not p.get('facts'):raise SourceError('SEC: missing company facts')
    return 'valid company facts'

def alpha():
    # Exactly one private verification request; no values retained or published.
    p=request_json('Alpha Vantage','https://www.alphavantage.co/query',params={'function':'GLOBAL_QUOTE','symbol':'IBM','apikey':credential('ALPHA_VANTAGE_API_KEY')},attempts=1)
    if not isinstance(p.get('Global Quote'),dict) or finite(p['Global Quote'].get('05. price')) is None:raise SourceError('Alpha Vantage: free quote unavailable')
    return 'valid private quote response (not retained)'

def edinet(ticker):
    filing,observations=fetch_annual_filing(ticker,date.today())
    if not observations:raise SourceError('EDINET: no consolidated financial observations')
    missing={'Revenue','CapEx'}-set(observations)
    if missing:
        note=observations.get('Revenue',{}).get('capex_fallback_error','missing annual fact')
        raise SourceError('EDINET: partial annual facts ('+', '.join(sorted(observations))+'); missing '+', '.join(sorted(missing))+'; '+note)
    return ', '.join(m+' ['+observations[m].get('source','EDINET')+'; '+observations[m].get('acquisition_method','tagged XBRL')+']' for m in sorted(observations))+' annual native facts; '+filing['periodEnd']

def omron_repair(today):
    # Validate the actual production path, including the FRED USD conversion,
    # not just presence of two keys in an extraction dictionary. Scope shares
    # the catalog and downloaded ZIP with any other consumers.
    import json
    result=load_japanese_annual_metrics('OMRNY',today,force=True)
    p=json.loads(result.get('EDGAR Field Provenance') or '{}')
    for metric in ('Revenue','CapEx'):
        entry=p.get(metric,{})
        if finite(result.get(metric)) is None or finite(entry.get('native_amount')) is None or not entry.get('document_id') or not entry.get('publication_date'):
            raise SourceError('OMRON: incomplete native or USD observation: '+metric)
    if p['CapEx']['document_id']=='S100YG81':
        if p['CapEx']['native_amount']!=53105000000 or p['Revenue']['native_amount']!=767351000000 or abs(result['CapEx Growth']-(53105/48993-1))>1e-10:
            raise SourceError('OMRON: native amounts do not match verified annual statements')
    return '; '.join(f"{m} JPY {p[m]['native_amount']:,.0f}, USD {result[m]:,.0f} [{p[m].get('source')}; {p[m].get('acquisition_method','tagged XBRL')}]" for m in ('Revenue','CapEx'))


def epa(today):
    frame=fetch_epa_permits(today)
    attrs=frame.attrs
    if not attrs.get('complete') or attrs.get('errors'):
        raise SourceError('EPA: incomplete acquisition; '+str(len(frame))+' valid permits; '+'; '.join(attrs.get('errors',[])))
    if not attrs.get('valid_permit_rows'):
        raise SourceError('EPA: no validated source permit records')
    if frame.empty and not attrs.get('verified_empty'):
        raise SourceError('EPA: empty candidate set not verified')
    method='ArcGIS' if 'arcgis.com' in attrs.get('acquisition_url','') else 'weekly bulk CSV'
    details=f"{method}; {attrs['source_records']:,} source records examined; {len(frame):,} NAICS 518210 permits; known control {'present' if attrs.get('control_verified') else 'not in extract'}"
    if frame.empty:details+='; verified zero industry matches (no synthetic observations)'
    return details

def btos():
    from loaders.btos_api import fetch_json,period_catalog,BASE
    p=period_catalog(fetch_json(BASE))
    if not p:raise SourceError('BTOS: empty release catalog')
    return f'{len(p)} survey periods'

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--repairs-only',action='store_true');args=parser.parse_args()
    today=date.today();prior=today-timedelta(days=3);start=datetime.combine(prior,datetime.min.time())+timedelta(hours=1);end=start+timedelta(hours=23)
    def ercot(name):return nonempty(fetch_ercot_report(client(),name,prior,prior),'ERCOT')
    cached=[]
    def client():
        if not cached:cached.append(ErcotClient())
        return cached[0]
    probes=[('FRED',fred),('ALFRED',lambda:nonempty(fetch_initial_vintages('CPIAUCSL',today-timedelta(days=365),today),'ALFRED')),('Pulse',pulse),('SEC user agent',sec),('BTOS',btos),('Alpha Vantage (private probe)',alpha),('EDINET FANUC',lambda:edinet('FANUY')),('EDINET OMRON',lambda:edinet('OMRNY'))]
    for name in ('eia930_region','eia930_fuel','eia930_subregion','eia930_interchange'):probes.append((name,lambda n=name:nonempty(fetch_eia_route(n,start,end),n)))
    for name in ('ercot_load','ercot_day_ahead','ercot_real_time'):probes.append((name,lambda n=name:ercot(n)))
    probes.extend([('USGS daily streamflow',lambda:nonempty(fetch_usgs_cell((-78,38),'00060',today),'USGS')),('USGS groundwater',lambda:nonempty(fetch_usgs_cell((-78,38),'72019',today),'USGS')),('EPA ECHO',lambda:epa(today))])
    if args.repairs_only:probes=[('OMRON complete USD financial observations',lambda:omron_repair(today)),('EPA ECHO permit coverage',lambda:epa(today))]
    passed=0
    with acquisition_scope():
        for name,fn in probes:
            try:
                result=fn();print(f'{name}: PASS — {result}',flush=True);passed+=1
            except Exception as exc:print(f'{name}: FAIL — {safe_error(exc)}',flush=True)
    print(f'Expanded endpoint checks: {passed}/{len(probes)}',flush=True)
    return 0 if passed==len(probes) else 1

if __name__=='__main__':raise SystemExit(main())
