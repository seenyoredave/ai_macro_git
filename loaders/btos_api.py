"""Census BTOS core API. Publication dates come from the official calendar sheet.

The JSON endpoint supplies collection dates, not workbook release dates or
workbook question IDs. Do not infer either from API identifiers.
"""
from datetime import date, datetime, timedelta
import numpy as np
import pandas as pd
import requests
from loaders.acquisition_scope import acquire

BASE = 'https://www.census.gov/hfp/btos/api/periods'
HEADERS = {'Accept':'application/json', 'User-Agent':'AI Macro research client'}
STRATA = ('STATE', 'NAICS2', 'MSA', 'NAICS3', 'EMPSIZE')
FIELDS = ('PERIOD_ID','DATE_RANGE', *STRATA, 'ESTIMATE_PERCENTAGE','STANDARD_ERROR','QUESTION','ANSWER','OPTION_TEXT')


def fetch_json(url):
    def retrieve():
        try:
            response = requests.get(url, headers=HEADERS, timeout=90)
            response.raise_for_status()
            result = response.json()
        except Exception as exc:
            raise RuntimeError(f'BTOS API request failed ({type(exc).__name__})') from None
        if not isinstance(result, (list,dict)) or not result:
            raise ValueError('BTOS API empty or invalid response')
        return result
    return acquire(('Census','BTOS',url),retrieve)[0]


def period_catalog(payload):
    if not isinstance(payload,list) or not payload:
        raise ValueError('BTOS period catalog schema invalid')
    rows = []
    for row in payload:
        try:
            period = int(row['PERIOD_ID'])
            start = datetime.strptime(row['COLLECTION_START'].split()[0],'%d-%b-%y').date()
            end = datetime.strptime(row['COLLECTION_END'].split()[0],'%d-%b-%y').date()
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            raise ValueError('BTOS period catalog schema invalid') from None
        if period <= 0 or start > end or not 1 <= (end-start).days <= 35:
            raise ValueError('BTOS invalid collection interval')
        rows.append((period,start,end))
    if len({x[0] for x in rows}) != len(rows) or len({x[2] for x in rows}) != len(rows):
        raise ValueError('BTOS duplicate period metadata')
    return sorted(rows,key=lambda x:x[2])


def map_releases(catalog, release_dates, *, retained_date, today):
    """Associate official cycle/date with the unique immediately preceding period.

    Require a one-to-one match. A delayed or unusual release that cannot be
    mapped unambiguously must stay retained rather than inventing a date.
    """
    mapped = []
    latest = pd.Timestamp(retained_date).date()
    available = [(str(cycle),pd.Timestamp(day).date()) for cycle,day in release_dates.items()
                 if latest < pd.Timestamp(day).date() <= today]
    if len({day for _,day in available}) != len(available):
        raise ValueError('BTOS duplicate official publication date')
    for cycle,day in sorted(available,key=lambda x:x[1]):
        matches = [(pid,start,end) for pid,start,end in catalog if 1 <= (day-end).days <= 13]
        if len(matches) != 1:
            raise ValueError('BTOS publication-to-collection mapping ambiguous')
        pid,start,end = matches[0]
        mapped.append((cycle,pd.Timestamp(day),pid,start,end))
    if len({r[2] for r in mapped}) != len(mapped):
        raise ValueError('BTOS duplicate mapped period')
    # A scheduled future release must never be fetched. Detect missing cycles
    # relative to the retained boundary instead of skipping a release silently.
    if mapped:
        anchor = [(pid,start,end) for pid,start,end in catalog if 1 <= (latest-end).days <= 13]
        if len(anchor) != 1 or [r[2] for r in mapped] != list(range(anchor[0][0]+1, mapped[-1][2]+1)):
            raise ValueError('BTOS release sequence gap after retained history')
    return mapped


def _value(value):
    if value is None:
        return np.nan
    try:
        v = float(value)
    except (TypeError,ValueError):
        raise ValueError('BTOS invalid percentage') from None
    if not np.isfinite(v) or not 0 <= v <= 100:
        raise ValueError('BTOS invalid percentage')
    return v


def normalize_period(payload, *, period, start, end, cycle, publication_date, sector_names, question_metric):
    """Select only national and NAICS2 Yes observations for comparable questions."""
    if not isinstance(payload,list) or not payload or any(not isinstance(r,dict) or not set(FIELDS).issubset(r) for r in payload):
        raise ValueError('BTOS period data schema incomplete')
    output = {}
    labels = {'AI current':'Current AI Use','AI future':'Expected AI Use'}
    for row in payload:
        if str(row['PERIOD_ID']) != str(period):
            raise ValueError('BTOS period data ID mismatch')
        try:
            interval = tuple(datetime.strptime(x.strip(),'%m/%d/%Y').date() for x in row['DATE_RANGE'].split(' - '))
        except (ValueError,AttributeError):
            raise ValueError('BTOS period data collection interval invalid') from None
        if interval != (start,end):
            raise ValueError('BTOS period data collection interval mismatch')
        if row['ANSWER'] != 'Yes' or any(row[k] is not None for k in ('STATE','MSA','NAICS3','EMPSIZE')):
            continue
        metric = question_metric(row['QUESTION'])
        if metric is None:
            if row['OPTION_TEXT'] in labels:
                raise ValueError('BTOS core question wording changed')
            continue
        if labels.get(row['OPTION_TEXT']) != metric:
            raise ValueError('BTOS core question label mismatch')
        code = row['NAICS2'] or ''
        if code not in ('', *sector_names):
            raise ValueError('BTOS unexpected core sector')
        key = (code,metric)
        if key in output:
            raise ValueError('BTOS duplicate core observation')
        value,se = _value(row['ESTIMATE_PERCENTAGE']),_value(row['STANDARD_ERROR'])
        if pd.isna(value) != pd.isna(se):
            raise ValueError('BTOS incomplete estimate / standard-error pair')
        # Workbook and API question IDs differ. The actual response does not
        # contain either ID; retain the full wording, not a fabricated ID.
        output[key] = (value,se,row['QUESTION'])
    if set(output) != {(code,metric) for code in ('', *sector_names) for metric in labels.values()}:
        raise ValueError('BTOS core national or sector coverage incomplete')
    def fields(code):
        row = {}
        for metric in labels.values():
            value,se,question = output[code,metric]
            row.update({metric:value,f'{metric} SE':se,f'{metric} Question ID':'',f'{metric} Question':question if pd.notna(value) else ''})
        row['Expected Adoption Gap'] = row['Expected AI Use']-row['Current AI Use']
        return row
    national = pd.DataFrame([{'Cycle':str(cycle),'Date':pd.Timestamp(publication_date),**fields('')}])
    sector = pd.DataFrame([{'Sector Code':code,'Sector':name,**fields(code),'Observation Date':pd.Timestamp(publication_date)} for code,name in sector_names.items()])
    for metric in labels.values():
        if national[metric].isna().any() or sector[metric].notna().sum() < len(sector_names)*.8:
            raise ValueError('BTOS core inadequate comparable observations')
    return national,sector
