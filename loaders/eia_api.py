"""EIA retail-sales API adapter; one revision window shared by Power consumers."""
from datetime import date
import numpy as np
import pandas as pd
import requests
from loaders.acquisition_scope import acquire
from loaders.provider_credentials import require_provider_key

RETAIL_URL = 'https://api.eia.gov/v2/electricity/retail-sales/data/'
STATES = tuple('AK AL AR AZ CA CO CT DC DE FL GA HI IA ID IL IN KS KY LA MA MD ME MI MN MO MS MT NC ND NE NH NJ NM NV NY OH OK OR PA RI SC SD TN TX UT VA VT WA WI WV WY'.split())
SECTORS = {'RES':'Residential','COM':'Commercial','IND':'Industrial','TRA':'Transportation','ALL':'Total'}
KEYS = ['Date','Geography','Sector']
FIELDS = {'sales': 'Sales MWh', 'revenue':'Revenue Thousand Dollars', 'customers':'Customers', 'price':'Price Cents per kWh'}


def _unit(value):
    return ''.join(str(value).lower().split()).replace('-','')


def normalize_retail(rows, *, start):
    frame = pd.DataFrame(rows)
    required = {'period','stateid','sectorid', *FIELDS, *(f'{k}-units' for k in FIELDS)}
    if frame.empty or not required.issubset(frame):
        raise ValueError('EIA retail schema incomplete')
    if not frame.stateid.isin((*STATES, 'US')).all() or not frame.sectorid.isin(SECTORS).all():
        raise ValueError('EIA retail returned unexpected geography or sector')
    out = pd.DataFrame({'Date':pd.to_datetime(frame.period, format='%Y-%m', errors='raise'),
                        'Geography':frame.stateid.replace({'US':'United States'}), 'Sector':frame.sectorid.map(SECTORS)})
    units = {'sales':{'millionkilowatthours':1000.,'megawatthours':1.},
             'revenue':{'milliondollars':1000.,'thousanddollars':1.},
             'customers':{'numberofcustomers':1.,'customers':1.,'count':1.,'number':1.},
             'price':{'centsperkilowatthour':1.,'cents/kwh':1.,'centsperkilowatthours':1.,'dollarsperkilowatthour':100.}}
    for source, target in FIELDS.items():
        factors = frame[f'{source}-units'].map(_unit).map(units[source])
        if factors.isna().any():
            raise ValueError(f'EIA retail unexpected {source} units')
        out[target] = pd.to_numeric(frame[source], errors='coerce') * factors
        if (frame[source].notna() & out[target].isna()).any():
            raise ValueError(f'EIA retail invalid {source}')
        if (out[target].dropna() < 0).any() or not np.isfinite(out[target].dropna()).all():
            raise ValueError(f'EIA retail invalid {source}')
    if out.duplicated(KEYS).any() or (out.Date < pd.Timestamp(start)).any() or out.Date.max() > pd.Timestamp(date.today()).to_period('M').to_timestamp():
        raise ValueError('EIA retail duplicate or invalid period')
    # Require every geography/sector combination for every returned month.
    expected = {(s,c) for s in (*STATES,'United States') for c in SECTORS.values()}
    for day, block in out.groupby('Date'):
        if set(zip(block.Geography,block.Sector)) != expected:
            raise ValueError(f'EIA retail incomplete geographic coverage for {day.date()}')
        national = block[block.Geography.eq('United States')]
        if national[national.Sector.ne('Transportation')][list(FIELDS.values())].isna().any().any():
            raise ValueError('EIA retail incomplete national observations')
    if not pd.date_range(pd.Timestamp(start), out.Date.max(), freq='MS').isin(out.Date).all():
        raise ValueError('EIA retail missing months')
    # The API does not expose the workbook's preliminary/final field.
    out['Data Status'] = 'EIA API release'
    return out.sort_values(KEYS).reset_index(drop=True)


def _fetch_retail(start):
    key = require_provider_key('EIA_API_KEY')
    params = [('api_key',key),('frequency','monthly'),('start',start),('length',5000)]
    params += [('data[]',x) for x in FIELDS]
    params += [('facets[stateid][]',x) for x in (*STATES,'US')]
    params += [('facets[sectorid][]',x) for x in SECTORS]
    for i, field in enumerate(('period','stateid','sectorid')):
        params += [(f'sort[{i}][column]',field),(f'sort[{i}][direction]','asc')]
    rows=[]; total=None
    for _ in range(100):
        try:
            response = requests.get(RETAIL_URL, params=[*params,('offset',len(rows))], timeout=45)
            response.raise_for_status()
            payload=response.json()['response']; count=int(payload['total']); batch=payload['data']
        except Exception as exc:
            raise RuntimeError(f'EIA retail API request failed ({type(exc).__name__})') from None
        if total is not None and total != count:
            raise ValueError('EIA retail count changed during pagination')
        total=count
        if not isinstance(batch,list) or len(rows)+len(batch)>total or not batch:
            raise ValueError('EIA retail pagination incomplete')
        rows.extend(batch)
        if len(rows)==total:
            return normalize_retail(rows,start=start)
    raise ValueError('EIA retail pagination safety bound exceeded')


def fetch_retail():
    # Two calendar years of revisions, not a full historical redownload.
    start=f'{date.today().year-1}-01'
    return acquire(('EIA','retail-sales',start),lambda:_fetch_retail(start))[0]


RETAINED_STATUS = "Retained prior EIA observation"
MIXED_STATUS = "EIA API release with retained state observations"


def merge_retail(retained, candidate):
    """Preserve complete state-row vintages and the existing state-sum methodology.

    A null in a revision must not erase an earlier published value, or combine
    old sales with new revenue and price in the same state observation.
    """
    old = retained.copy()
    if not old.empty:
        old['Date'] = pd.to_datetime(old.Date)
        if old.duplicated(KEYS).any():
            raise ValueError('EIA retail duplicate retained observation')
        if candidate.Date.max() < old.Date.max():
            raise ValueError('EIA retail API release older than retained')
        if candidate.Date.min() > old.Date.max() + pd.offsets.MonthBegin(1):
            raise ValueError('EIA retail API gap after retained history')
    states = candidate.loc[candidate.Geography.ne('United States')].copy().set_index(KEYS)
    if not old.empty:
        prior = old.loc[old.Geography.ne('United States')].set_index(KEYS)
        overlap = prior.index.intersection(states.index)
        # Retain the whole observation, not individual numeric cells.
        lost = (prior.loc[overlap, list(FIELDS.values())].notna() &
                states.loc[overlap, list(FIELDS.values())].isna()).any(axis=1)
        keep = overlap[lost.to_numpy()]
        if len(keep):
            states.loc[keep, list(FIELDS.values())] = prior.loc[keep, list(FIELDS.values())]
            states.loc[keep, 'Data Status'] = RETAINED_STATUS
    states = states.reset_index()
    # Do not silently undercount a new non-transportation observation.
    if states.loc[states.Sector.ne('Transportation'), list(FIELDS.values())].isna().any().any():
        raise ValueError('EIA retail incomplete state observations without retained values')
    national = states.groupby(['Date', 'Sector'], as_index=False)[['Sales MWh', 'Revenue Thousand Dollars', 'Customers']].sum(min_count=1)
    national['Price Cents per kWh'] = national['Revenue Thousand Dollars'] * 100. / national['Sales MWh'].replace(0, np.nan)
    national['Geography'] = 'United States'
    mixed = states.assign(_retained=states['Data Status'].eq(RETAINED_STATUS)).groupby(['Date', 'Sector'])['_retained'].any()
    national['Data Status'] = np.where(mixed.reindex(pd.MultiIndex.from_frame(national[['Date','Sector']])).to_numpy(), MIXED_STATUS, 'EIA API release')
    candidate = pd.concat([states, national], ignore_index=True)[states.columns]
    if old.empty:
        return candidate.sort_values(KEYS).reset_index(drop=True)
    stable = old.loc[old.Geography.eq('United States') & old.Sector.eq('Total') & old.Date.le(old.Date.max()-pd.DateOffset(months=6))].merge(
        candidate.loc[candidate.Geography.eq('United States') & candidate.Sector.eq('Total')], on=KEYS, suffixes=('_old','_new'))
    if len(stable) >= 3:
        for col in ('Sales MWh','Revenue Thousand Dollars','Customers'):
            a = pd.to_numeric(stable[col+'_old'],errors='coerce'); b = pd.to_numeric(stable[col+'_new'],errors='coerce')
            relative = (a-b).abs()/a.abs().replace(0,np.nan)
            if relative.dropna().median() > .02:
                raise ValueError(f'EIA retail API overlap inconsistent for {col}')
    oldidx=old.set_index(KEYS);newidx=candidate.set_index(KEYS)
    overlap=oldidx.index.intersection(newidx.index)
    for col in FIELDS.values():
        if (oldidx.loc[overlap,col].notna() & newidx.loc[overlap,col].isna()).any():
            raise ValueError(f'EIA retail API removed retained {col} observations')
    return pd.concat([old,candidate],ignore_index=True).drop_duplicates(KEYS,keep='last').sort_values(KEYS).reset_index(drop=True)
