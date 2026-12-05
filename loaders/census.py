from __future__ import annotations

from datetime import date, datetime
from io import BytesIO
import re

import numpy as np
import pandas as pd


def clean_header(value) -> str:
    text = str(value).replace("\n_x000D_", " ").replace("\n", " ")
    return " ".join(text.split()).strip()


def parse_census_month(value):
    if value is None or pd.isna(value):
        return pd.NaT
    if isinstance(value, (date, datetime, pd.Timestamp, np.datetime64)):
        return pd.Timestamp(value).to_period("M").to_timestamp()
    text = re.sub(r"[pr]$", "", str(value).strip(), flags=re.IGNORECASE).strip()
    return pd.to_datetime(text, format="%b-%y", errors="coerce")


def parse_construction_workbook(content: bytes, *, sheet: str, series: dict[str, str]) -> pd.DataFrame:
    """Read the published SAAR table, using the existing Census workbook layout.

    Early historical cells can be unavailable. A populated observation cannot
    be replaced by a missing value and the latest row must cover every series.
    """
    raw = pd.read_excel(BytesIO(content), sheet_name=sheet, header=3, engine="openpyxl")
    raw.columns = [clean_header(column) for column in raw.columns]
    required = ["Date", *series]
    for column in required:
        if list(raw.columns).count(column) != 1 or any(re.fullmatch(re.escape(column) + r"\.\d+", other) for other in raw.columns):
            raise ValueError(f"Census {sheet}: missing or ambiguous column {column}")
    output = raw[required].copy().rename(columns=series)
    output["Observation Date"] = output.pop("Date").map(parse_census_month)
    output = output.dropna(subset=["Observation Date"]).sort_values("Observation Date", kind="stable")
    if output.empty or output["Observation Date"].duplicated().any():
        raise ValueError(f"Census {sheet}: empty or duplicate monthly observations")
    for column in series.values():
        values = pd.to_numeric(output[column], errors="coerce")
        if (values.dropna() < 0).any() or not np.isfinite(values.dropna()).all():
            raise ValueError(f"Census {sheet}: invalid spending in {column}")
        output[column] = values
    if output.iloc[-1][list(series.values())].isna().any():
        raise ValueError(f"Census {sheet}: incomplete latest monthly observation")
    return output.reset_index(drop=True)


def merge_construction_history(retained: pd.DataFrame, candidate: pd.DataFrame, *, columns: list[str]) -> pd.DataFrame:
    """Merge an authoritative release without erasing earlier observations.

    Accept publisher revisions to overlapping numeric observations. Reject a
    stale, internally incomplete, or gapped release rather than silently mixing
    old and new values in its reported range. Preserve pre-window history.
    """
    def indexed(frame):
        if frame.empty:
            return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([], name="Observation Date"), dtype=float)
        if not {"Observation Date", *columns}.issubset(frame.columns):
            raise ValueError("Census construction history missing required columns")
        out = frame[["Observation Date", *columns]].copy()
        out["Observation Date"] = pd.to_datetime(out["Observation Date"], errors="raise")
        if out["Observation Date"].isna().any() or out["Observation Date"].duplicated().any() or not out["Observation Date"].dt.is_month_start.all():
            raise ValueError("Census construction history has invalid or duplicate months")
        return out.set_index("Observation Date").sort_index().apply(pd.to_numeric, errors="raise")

    old, new = indexed(retained), indexed(candidate)
    if new.empty:
        raise ValueError("Census construction release is empty")
    latest = new.index.max()
    if new.loc[latest].isna().any():
        raise ValueError("Census construction release has incomplete latest month")
    for denominator in ("Private Nonresidential Construction", "Private Manufacturing Construction"):
        if denominator in columns and new.at[latest, denominator] <= 0:
            raise ValueError(f"Census construction release has invalid latest {denominator}")
    if latest > pd.Timestamp(date.today()).to_period("M").to_timestamp():
        raise ValueError("Census construction release has a future observation")
    for column in columns:
        fresh = new[column].dropna()
        previous = old[column].dropna()
        if fresh.empty or not np.isfinite(fresh).all() or (fresh < 0).any():
            raise ValueError(f"Census construction release has invalid {column}")
        start, end = fresh.index.min(), fresh.index.max()
        if end != latest:
            raise ValueError(f"Census construction release has stale {column}")
        # A complete release contains each month after the first published
        # observation in a series. No numeric historical value may disappear.
        required = pd.date_range(start, end, freq="MS")
        if not required.isin(fresh.index).all():
            raise ValueError(f"Census construction release has missing months in {column}")
        if not previous.empty:
            prior_end = previous.index.max()
            if end < prior_end:
                raise ValueError(f"Census construction release is older than retained {column}")
            if start > prior_end + pd.offsets.MonthBegin(1):
                raise ValueError(f"Census construction release has a gap after retained {column}")
            # A blank cell before the first numeric observation is normal for
            # a series introduced later; losing already published coverage is not.
            overlap = previous.index.intersection(new.index)
            if new.loc[overlap, column].isna().any():
                raise ValueError(f"Census construction release removed observations in {column}")
    # New numeric observations supersede retained ones. Earlier months outside
    # the current workbook remain exactly as published in prior vintages.
    merged = new.combine_first(old).sort_index().reset_index()
    return merged[["Observation Date", *columns]]


def fetch_census_dataset(url, *, timeout=30):
    import requests
    from loaders.acquisition_scope import acquire
    def retrieve():
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        return response.content
    return acquire(("Census", "dataset", url), retrieve)[0]


VIP_URL = 'https://api.census.gov/data/timeseries/eits/vip'
# Verified against the publisher's 2026 VIP response and the retained
# seasonally adjusted annual-rate public construction series (millions USD).
VIP_PUBLIC_SERIES = {
    'A12XX': 'Public Highway and Street Construction',
    'A09XX': 'Public Transportation Construction',
    'A14XX': 'Public Water Supply Construction',
    'A13XX': 'Public Sewage and Waste Disposal Construction',
}


def public_vip_start_year(retained, *, today=None):
    today = today or date.today()
    if retained.empty or not set(VIP_PUBLIC_SERIES.values()).issubset(retained):
        return 2002  # Existing public-construction series coverage boundary.
    complete = retained[list(VIP_PUBLIC_SERIES.values())].notna().all(axis=1)
    if not complete.any():
        return 2002
    latest = pd.to_datetime(retained.loc[complete, 'Observation Date'], errors='raise').max()
    return min(today.year - 2, latest.year - 1)


def public_vip_params(start_year):
    # The EITS API supports `time=from YYYY`. One bounded revision-window
    # request supplies all four public series; no parallel public workbook.
    return {'get': 'data_type_code,time_slot_id,seasonally_adj,category_code,cell_value,error_data',
            'time': f'from {int(start_year)}'}


def normalize_public_vip(payload, *, start_year=None):
    required = {'data_type_code','seasonally_adj','category_code','cell_value','error_data','time'}
    if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[0], list) or not required.issubset(payload[0]) or len(payload[0]) != len(set(payload[0])):
        raise ValueError('Census VIP public response schema incomplete')
    if any(not isinstance(row, list) or len(row) != len(payload[0]) for row in payload[1:]):
        raise ValueError('Census VIP public response row schema invalid')
    frame = pd.DataFrame(payload[1:], columns=payload[0])
    frame = frame.loc[frame.data_type_code.eq('P') & frame.seasonally_adj.eq('yes') & frame.error_data.eq('no') & frame.category_code.isin(VIP_PUBLIC_SERIES)].copy()
    if frame.empty or set(frame.category_code) != set(VIP_PUBLIC_SERIES):
        raise ValueError('Census VIP public series coverage incomplete')
    if not frame.time.astype(str).str.fullmatch(r'\d{4}-\d{2}').all():
        raise ValueError('Census VIP public invalid monthly periods')
    frame['Observation Date'] = pd.to_datetime(frame.time, format='%Y-%m', errors='raise')
    frame['value'] = pd.to_numeric(frame.cell_value, errors='coerce')
    if frame.value.isna().any() or not np.isfinite(frame.value).all() or (frame.value < 0).any():
        raise ValueError('Census VIP public invalid numeric observations')
    if frame.duplicated(['Observation Date','category_code']).any():
        raise ValueError('Census VIP public duplicate observations')
    result = frame.pivot(index='Observation Date', columns='category_code', values='value').rename(columns=VIP_PUBLIC_SERIES).reset_index()
    result.columns.name = None
    if result[list(VIP_PUBLIC_SERIES.values())].isna().any().any():
        raise ValueError('Census VIP public missing series observations')
    result = result[['Observation Date', *VIP_PUBLIC_SERIES.values()]].sort_values('Observation Date').reset_index(drop=True)
    if start_year is not None and result['Observation Date'].min() != pd.Timestamp(int(start_year), 1, 1):
        raise ValueError('Census VIP public revision window incomplete')
    return result


def fetch_public_vip(start_year):
    import requests
    from loaders.acquisition_scope import acquire
    from loaders.provider_credentials import require_provider_key
    def retrieve():
        key = require_provider_key('CENSUS_API_KEY')
        try:
            response = requests.get(VIP_URL, params={**public_vip_params(start_year), 'key':key}, timeout=(10, 45))
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            detail = f'; HTTP {status}' if isinstance(status, int) else ''
            raise RuntimeError(f'Census VIP request failed ({type(exc).__name__}{detail})') from None
        except ValueError:
            raise RuntimeError('Census VIP returned invalid JSON') from None
        return normalize_public_vip(payload, start_year=start_year)
    return acquire(('Census','VIP-public',int(start_year)), retrieve)[0]
