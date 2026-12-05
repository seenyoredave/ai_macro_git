"""Read-only, credential-safe probes for the additional free endpoints."""
from datetime import date,timedelta,datetime
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from loaders.free_api_transport import credential,request_json,finite,SourceError,safe_error
from loaders.grid_operations_api import ErcotClient,fetch_ercot_report,fetch_eia_route
from loaders.edinet_api import fetch_annual_filing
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
    return ', '.join(m+' ['+observations[m].get('source','EDINET')+']' for m in sorted(observations))+' annual native facts; '+filing['periodEnd']

def epa(today):
    control=verify_epa_permit(today)
    if control.empty or 'ME0100064' not in set(control.permit_id):raise SourceError('EPA ECHO: known permit control failed')
    frame=fetch_epa_permits(today)
    if frame.empty and frame.attrs.get('verified_empty') is True and frame.attrs.get('query_rows')==0:
        return 'known permit verified; industry query explicitly returned zero matches'
    if frame.attrs.get('errors'):
        raise SourceError('EPA ECHO: partial industry coverage; '+str(len(frame))+' valid permit observations; '+ '; '.join(frame.attrs['errors']))
    return nonempty(frame,'EPA')+'; known permit verified'

def btos():
    from loaders.btos_api import fetch_json,period_catalog,BASE
    p=period_catalog(fetch_json(BASE))
    if not p:raise SourceError('BTOS: empty release catalog')
    return f'{len(p)} survey periods'

def main():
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
    passed=0
    with acquisition_scope():
        for name,fn in probes:
            try:
                result=fn();print(f'{name}: PASS — {result}',flush=True);passed+=1
            except Exception as exc:print(f'{name}: FAIL — {safe_error(exc)}',flush=True)
    print(f'Expanded endpoint checks: {passed}/{len(probes)}',flush=True)
    return 0 if passed==len(probes) else 1

if __name__=='__main__':raise SystemExit(main())
