"""EIA Electric Power Monthly generation, using the v2 structured API.

Table 1.1's seven existing series, in whole GWh. The renewable residual
excludes utility-scale solar (SUN), not estimated total solar (TSN): AOR
excludes conventional hydro and distributed solar. Preserve that definition.
"""
from datetime import date
import re

import numpy as np
import pandas as pd
import requests

from loaders.acquisition_scope import acquire
from loaders.provider_credentials import require_provider_key

GENERATION_URL = 'https://api.eia.gov/v2/electricity/electric-power-operational-data/data/'
DIRECT = {'Coal': 'COW', 'Natural gas': 'NG', 'Nuclear': 'NUC',
          'Hydro': 'HYC', 'Solar': 'TSN', 'Other': 'OTH'}
RESIDUAL = 'Wind + other renewables'
CODES = tuple(sorted({*DIRECT.values(), 'AOR', 'SUN'}))
SOURCES = frozenset((*DIRECT, RESIDUAL))
KEYS = ['Period Type', 'Date', 'Source']
VALUE = 'Generation GWh'
ANNUAL_START = 2016  # Original retained Table 1.1 history boundary.


def _periods(start, end, frequency):
    return pd.period_range(start, end, freq='M' if frequency == 'monthly' else 'Y')


def normalize_generation(rows, *, frequency, start, end):
    if frequency not in ('monthly', 'annual'):
        raise ValueError('EIA generation invalid frequency')
    frame = pd.DataFrame(rows)
    required = {'period', 'location', 'sectorid', 'fueltypeid', 'generation', 'generation-units'}
    if frame.empty or not required.issubset(frame):
        raise ValueError('EIA generation schema incomplete')
    if not frame.location.eq('US').all() or not frame.sectorid.astype(str).eq('99').all():
        raise ValueError('EIA generation unexpected geography or sector')
    if not frame.fueltypeid.isin(CODES).all():
        raise ValueError('EIA generation unexpected fuel code')
    period_pattern = r'\d{4}-(?:0[1-9]|1[0-2])' if frequency == 'monthly' else r'\d{4}'
    if not frame.period.map(lambda x: isinstance(x, str) and re.fullmatch(period_pattern, x) is not None).all():
        raise ValueError('EIA generation invalid period')
    if frame.duplicated(['period', 'fueltypeid']).any():
        raise ValueError('EIA generation duplicate fuel observation')
    # Thousand MWh is GWh; no scaling or summing of overlapping fuel codes.
    if not frame['generation-units'].astype(str).str.strip().str.lower().eq('thousand megawatthours').all():
        raise ValueError('EIA generation unexpected units')
    frame['generation'] = pd.to_numeric(frame.generation, errors='coerce')
    if not np.isfinite(frame.generation).all():
        raise ValueError('EIA generation missing or invalid value')
    pivot = frame.pivot(index='period', columns='fueltypeid', values='generation').sort_index()
    if set(pivot.columns) != set(CODES) or pivot.isna().any().any():
        raise ValueError('EIA generation incomplete fuel coverage')
    periods = pd.PeriodIndex(pivot.index, freq='M' if frequency == 'monthly' else 'Y')
    if periods.min() != _periods(start, end, frequency)[0] or periods.max() > _periods(start, end, frequency)[-1]:
        raise ValueError('EIA generation invalid response window')
    if not periods.equals(_periods(periods.min(), periods.max(), frequency)):
        raise ValueError('EIA generation missing periods')
    out = pd.DataFrame({label: pivot[code] for label, code in DIRECT.items()})
    out[RESIDUAL] = pivot.AOR - pivot.SUN
    # Other is net of pumped storage and may legitimately be negative.
    if (out.drop(columns='Other') < 0).any().any():
        raise ValueError('EIA generation invalid negative generation')
    # Match published table precision and preserve the existing numeric contract.
    out = out.round(0)
    out.index = periods.to_timestamp(how='start') if frequency == 'monthly' else periods.to_timestamp(how='end').normalize()
    out.index.name = 'Date'
    result = out.reset_index().melt(id_vars='Date', var_name='Source', value_name=VALUE)
    result['Period Type'] = frequency.title()
    return result[KEYS + [VALUE]].sort_values(KEYS).reset_index(drop=True)


def _fetch_generation(frequency, start, end):
    key = require_provider_key('EIA_API_KEY')
    params = [('api_key', key), ('frequency', frequency), ('start', start), ('end', end),
              ('data[]', 'generation'), ('facets[location][]', 'US'), ('facets[sectorid][]', '99'),
              ('length', 5000)]
    params += [('facets[fueltypeid][]', code) for code in CODES]
    for i, field in enumerate(('period', 'fueltypeid')):
        params += [(f'sort[{i}][column]', field), (f'sort[{i}][direction]', 'asc')]
    rows, total = [], None
    for _ in range(100):
        try:
            response = requests.get(GENERATION_URL, params=[*params, ('offset', len(rows))], timeout=45)
            response.raise_for_status()
            payload = response.json()['response']
            count, batch = int(payload['total']), payload['data']
        except Exception as exc:
            raise RuntimeError(f'EIA generation API request failed ({type(exc).__name__})') from None
        if total is not None and total != count:
            raise ValueError('EIA generation count changed during pagination')
        total = count
        if not isinstance(batch, list) or not batch or len(rows) + len(batch) > total:
            raise ValueError('EIA generation pagination incomplete')
        rows.extend(batch)
        if len(rows) == total:
            return normalize_generation(rows, frequency=frequency, start=start, end=end)
    raise ValueError('EIA generation pagination safety bound exceeded')


def _validate_frame(frame):
    if frame.empty:
        return pd.DataFrame({'Period Type': pd.Series(dtype='object'), 'Date': pd.Series(dtype='datetime64[ns]'),
                             'Source': pd.Series(dtype='object'), VALUE: pd.Series(dtype='float64')})
    if not set(KEYS + [VALUE]).issubset(frame):
        raise ValueError('EIA generation retained schema incomplete')
    result = frame[KEYS + [VALUE]].copy()
    result.Date = pd.to_datetime(result.Date, errors='raise')
    result[VALUE] = pd.to_numeric(result[VALUE], errors='raise')
    if (result.Date.isna().any() or not np.isfinite(result[VALUE]).all()
            or result.duplicated(KEYS).any() or not result['Period Type'].isin(['Annual', 'Monthly']).all()
            or not result.Source.isin(SOURCES).all()):
        raise ValueError('EIA generation invalid retained or candidate observation')
    monthly = result['Period Type'].eq('Monthly')
    if not result.loc[monthly, 'Date'].dt.is_month_start.all() or not result.loc[~monthly, 'Date'].dt.is_year_end.all():
        raise ValueError('EIA generation invalid date label')
    if not result.groupby(['Period Type', 'Date']).Source.nunique().eq(len(SOURCES)).all():
        raise ValueError('EIA generation incomplete retained or candidate period')
    return result


def revision_windows(retained, *, today):
    """Refresh the current and preceding two calendar years; recover older gaps."""
    old = _validate_frame(retained)
    monthly = old.loc[old['Period Type'].eq('Monthly'), 'Date']
    annual = old.loc[old['Period Type'].eq('Annual'), 'Date']
    month_start = pd.Period(f'{today.year - 2}-01', freq='M')
    if not monthly.empty:
        periods = pd.PeriodIndex(monthly, freq='M').unique()
        missing = _periods(periods.min(), pd.Period(today, freq='M'), 'monthly').difference(periods)
        if len(missing):
            month_start = min(month_start, missing.min())
    annual_start = min(ANNUAL_START, int(annual.dt.year.min())) if not annual.empty else ANNUAL_START
    missing_years = set(range(annual_start, today.year)) - set(annual.dt.year)
    year_start = min({today.year - 2, *missing_years})
    return {'monthly': (str(month_start), today.strftime('%Y-%m')),
            'annual': (str(year_start), str(today.year - 1))}


def merge_generation(retained, monthly, annual, *, today):
    old = _validate_frame(retained)
    if monthly.empty or annual.empty or not monthly['Period Type'].eq('Monthly').all() or not annual['Period Type'].eq('Annual').all():
        raise ValueError('EIA generation invalid candidate frequency')
    candidate = _validate_frame(pd.concat([monthly, annual], ignore_index=True))
    for frequency in ('Monthly', 'Annual'):
        prior = old.loc[old['Period Type'].eq(frequency), 'Date']
        incoming = candidate.loc[candidate['Period Type'].eq(frequency), 'Date']
        if incoming.empty or (not prior.empty and incoming.max() < prior.max()):
            raise ValueError('EIA generation API release older than retained')
    merged = _validate_frame(pd.concat([old, candidate], ignore_index=True).drop_duplicates(KEYS, keep='last'))
    monthly = merged.loc[merged['Period Type'].eq('Monthly')].copy()
    annual = merged.loc[merged['Period Type'].eq('Annual')].copy()
    if annual.Date.dt.year.ge(today.year).any() or monthly.Date.max() > pd.Timestamp(today).to_period('M').start_time:
        raise ValueError('EIA generation future observation')
    months = pd.PeriodIndex(monthly.Date, freq='M').unique().sort_values()
    if not months.equals(_periods(months.min(), months.max(), 'monthly')):
        raise ValueError('EIA generation gap in merged monthly history')
    years = set(annual.Date.dt.year)
    # Annual totals for the last monthly year may lag publication until January.
    # All earlier calendar years must be present, including the legacy repair.
    expected = set(range(min(ANNUAL_START, min(years)), monthly.Date.max().year))
    if not expected.issubset(years) or years != set(range(min(years), max(years) + 1)):
        raise ValueError('EIA generation gap in merged annual history')
    sums = monthly.assign(Year=monthly.Date.dt.year).groupby(['Year', 'Source']).agg(
        total=(VALUE, 'sum'), months=('Date', 'nunique'))
    published = annual.assign(Year=annual.Date.dt.year).set_index(['Year', 'Source'])[VALUE]
    check = sums.loc[sums.months.eq(12), 'total'].to_frame().join(published.rename('annual'), how='inner')
    # Twelve rounded monthly cells plus one rounded annual cell: <=6.5 GWh.
    if (check.total.sub(check.annual).abs() > 7).any():
        raise ValueError('EIA generation annual and monthly observations inconsistent')
    return merged.sort_values(KEYS).reset_index(drop=True)


def fetch_generation(retained, *, today: date):
    windows = revision_windows(retained, today=today)
    frames, failures = {}, []
    for frequency, (start, end) in windows.items():
        try:
            frames[frequency] = acquire(('EIA', 'generation', frequency, start, end),
                                        lambda: _fetch_generation(frequency, start, end))[0]
        except Exception as exc:
            message = str(exc)
            # Only adapter-owned static diagnostics, never arbitrary provider text.
            if not re.fullmatch(r'EIA generation [A-Za-z ]+|EIA generation API request failed \([A-Za-z][A-Za-z0-9_]*\)|EIA_API_KEY is not configured', message):
                message = type(exc).__name__
            failures.append(f'{frequency}: {message}')
    if failures:
        raise RuntimeError('; '.join(failures))
    return merge_generation(retained, frames['monthly'], frames['annual'], today=today)
