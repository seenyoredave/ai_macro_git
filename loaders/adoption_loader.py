from __future__ import annotations

from io import BytesIO
from pathlib import Path
from datetime import date, timedelta
import re

import numpy as np
import pandas as pd
import requests
import streamlit as st
from openpyxl import load_workbook

from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_bundle

from config.debug_config import debug_print
from loaders.official_series_refresh import refresh_templated_history
from loaders import btos_api
from loaders.acquisition_scope import acquire
from config.deployment import automation_mode
from loaders.adoption_depth_loader import load_adoption_depth, persist_adoption_depth_source, BTOS_REQUEST_HEADERS
from analytics.adoption_depth import build_adoption_depth_snapshot

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NATIONAL_HISTORY_PATH = PROJECT_ROOT / "data" / "adoption_national_history.csv"
SECTOR_SNAPSHOT_PATH = PROJECT_ROOT / "data" / "adoption_sector_snapshot.csv"
CONSUMER_HISTORY_PATH = PROJECT_ROOT / "data" / "adoption_consumer_history.csv"
BTOS_NATIONAL_URL = "https://www.census.gov/hfp/btos/downloads/National.xlsx"
BTOS_SECTOR_URL = "https://www.census.gov/hfp/btos/downloads/Sector.xlsx"
# The Census broadened the question from use in producing goods/services to
# use in any business function. The first comparable release was Dec 4, 2025.
# The retained application series already begins on this date.
COMPARABLE_FROM = pd.Timestamp('2025-12-04')
METRICS = ("Current AI Use", "Expected AI Use")
QUESTION_TEXT_HEADERS = ('question', 'question text', 'question wording', 'question description', 'question label', 'question name')

NAICS_SECTORS = {
    "11": "Agriculture, Forestry, Fishing and Hunting",
    "21": "Mining, Quarrying, and Oil and Gas Extraction",
    "22": "Utilities",
    "23": "Construction",
    "31": "Manufacturing",
    "42": "Wholesale Trade",
    "44": "Retail Trade",
    "48": "Transportation and Warehousing",
    "51": "Information",
    "52": "Finance and Insurance",
    "53": "Real Estate and Rental and Leasing",
    "54": "Professional, Scientific, and Technical Services",
    "55": "Management of Companies and Enterprises",
    "56": "Administrative and Support and Waste Management",
    "61": "Educational Services",
    "62": "Health Care and Social Assistance",
    "71": "Arts, Entertainment, and Recreation",
    "72": "Accommodation and Food Services",
    "81": "Other Services",
    "XX": "Multi-unit Companies",
}


def _key(value):
    return re.sub(r'[^a-z0-9]+', ' ', str(value or '').casefold()).strip()


def _id(value):
    if value is None:
        return ''
    text = str(value).strip()
    return text[:-2] if re.fullmatch(r'\d+\.0', text) else text


def _percent(value, *, number_format='', allow_plain=False):
    if value is None or (isinstance(value, str) and not value.strip()):
        return np.nan
    if isinstance(value, str):
        text = value.strip().replace(',', '')
        if text.endswith('%'):
            value = pd.to_numeric(text[:-1], errors='coerce')
        elif allow_plain:
            value = pd.to_numeric(text, errors='coerce')
        else:
            if re.fullmatch(r'[-+]?\d+(?:\.\d+)?', text):
                raise ValueError('BTOS percentage has no explicit unit')
            return np.nan
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if '%' in number_format:
            value = float(value) * 100
        elif not allow_plain:
            raise ValueError('BTOS numeric percentage has no explicit unit')
    else:
        return np.nan
    if pd.isna(value):
        return np.nan
    if not 0 <= float(value) <= 100:
        raise ValueError(f'BTOS percentage outside bounds: {value}')
    return float(value)


def _cycle_columns(frame: pd.DataFrame) -> list[str]:
    return [str(column) for column in frame.columns if str(column).isdigit() and len(str(column)) == 6]


def _cycle_dates(content: bytes) -> dict[str, pd.Timestamp]:
    dates = pd.read_excel(BytesIO(content), sheet_name="Collection and Reference Dates", engine="openpyxl")
    dates["Smpdt"] = pd.to_numeric(dates.get("Smpdt"), errors="coerce")
    dates["Publication Date"] = pd.to_datetime(dates.get("Publication Date"), errors="coerce")
    output = {}
    for _, row in dates.dropna(subset=["Smpdt", "Publication Date"]).iterrows():
        cycle, day = str(int(row['Smpdt'])), pd.Timestamp(row['Publication Date']).normalize()
        if cycle in output and output[cycle] != day:
            raise ValueError(f'Conflicting BTOS publication dates for {cycle}')
        output[cycle] = day
    return output


def _question_metric(value):
    """Recognize only the two comparable broad-use core questions.

    The Census changed its terminology to SI in October 2026. The underlying
    current/expected broad business-use contract remains the same. Do not
    confuse instrument question numbers with the workbook's stable IDs.
    """
    # Discard explanatory examples following the actual question.
    text = _key(str(value or '').split('?')[0])
    if not re.search(r'\b(?:ai|si|artificial intelligence|super intelligence)\b', text):
        return None
    if re.search(r'\b(?:employees|generative|specific|following|tasks|headcount|hired|producing goods|production of goods)\b', text):
        return None
    # Compact labels are accepted only in the post-break release interval.
    if re.fullmatch(r'(?:current (?:business )?(?:ai|si|artificial intelligence|super intelligence) use|(?:ai|si) use current)', text):
        return METRICS[0]
    if re.fullmatch(r'(?:expected (?:business )?(?:ai|si|artificial intelligence|super intelligence) use|(?:ai|si) use expected)', text):
        return METRICS[1]
    if not re.search(r'\b(?:business functions?|business function use)\b', text):
        return None
    if re.search(r'\b(?:next|following) (?:six|6) months\b', text) and re.search(r'\b(?:use|using)\b', text):
        return METRICS[1]
    if re.search(r'\b(?:did this business use|does this business use|current use|currently use|used in the last two weeks)\b', text):
        return METRICS[0]
    return None


def _header(sheet, required):
    for idx, row in enumerate(sheet.iter_rows(min_row=1, max_row=16, values_only=True), 1):
        keys = {_key(value): i for i, value in enumerate(row) if value is not None}
        if all(name in keys for name in required):
            return idx, row, keys
    return None


def _question_metadata(workbook):
    by_id = {}
    for sheet in workbook.worksheets:
        header = _header(sheet, ('question id',))
        if not header:
            continue
        idx, _, keys = header
        labels = [keys[k] for k in QUESTION_TEXT_HEADERS if k in keys]
        if not labels:
            continue
        for row in sheet.iter_rows(min_row=idx+1, values_only=True):
            qid = _id(row[keys['question id']])
            if not qid:
                continue
            for col in labels:
                if col < len(row) and row[col] is not None:
                    by_id.setdefault(qid, set()).add(str(row[col]).strip())
    return by_id


def _sector(value):
    code = _id(value).upper()
    return {'31-33':'31', '44-45':'44', '48-49':'48'}.get(code, code)


def _response_rows(sheet, metadata, *, sectors, estimates):
    required = ('question id', 'answer', 'sector') if sectors else ('question id', 'answer')
    header = _header(sheet, required)
    if not header:
        raise ValueError(f'BTOS {sheet.title}: missing response headers')
    start, raw_headers, keys = header
    cycles = {_id(v): i for i, v in enumerate(raw_headers) if re.fullmatch(r'\d{6}', _id(v))}
    if not cycles:
        raise ValueError(f'BTOS {sheet.title}: no collection cycles')
    labels = [keys[k] for k in QUESTION_TEXT_HEADERS if k in keys]
    output = []
    for row in sheet.iter_rows(min_row=start+1):
        qid = _id(row[keys['question id']].value)
        if not qid or _key(row[keys['answer']].value) != 'yes':
            continue
        sector = _sector(row[keys['sector']].value) if sectors else ''
        if sectors and sector not in NAICS_SECTORS:
            continue
        direct = {str(row[i].value).strip() for i in labels if row[i].value is not None}
        wording = direct or metadata.get(qid, set())
        matches = [(metric, label) for label in sorted(wording) if (metric := _question_metric(label))]
        if estimates and not matches:
            continue
        if len({m for m, _ in matches}) > 1:
            raise ValueError(f'BTOS question {qid} has ambiguous current/expected wording')
        metric = matches[0][0] if matches else None
        label = matches[0][1] if matches else ''
        # A string percent or an XLSX percentage-formatted cell provides units.
        # Permit plain numeric values only when an explicit unit column says %.
        unit_cols = [keys[k] for k in ('unit', 'units', 'measure unit') if k in keys]
        allow_plain = any(_key(row[i].value) in {'percent','percentage','percentage points'} or str(row[i].value).strip() == '%' for i in unit_cols)
        values = {}
        for cycle, i in cycles.items():
            cell = row[i]
            values[cycle] = (cell.value, getattr(cell, 'number_format', ''), allow_plain)
        output.append((sector, qid, metric, label, values))
    return cycles, output


def _observations(content, *, sectors):
    cycle_dates = _cycle_dates(content)
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        metadata = _question_metadata(workbook)
        cycles, estimates = _response_rows(workbook['Response Estimates'], metadata, sectors=sectors, estimates=True)
        _, errors = _response_rows(workbook['Response Standard Errors'], metadata, sectors=sectors, estimates=False)
    finally:
        workbook.close()
    today = pd.Timestamp.now(tz='UTC').tz_localize(None).normalize()
    available = {cycle: date for cycle, date in cycle_dates.items() if cycle in cycles and COMPARABLE_FROM <= date <= today}
    if not available:
        raise ValueError('BTOS workbook has no dated, comparable broad-use cycles')
    if not estimates:
        preview = [(qid, sorted(labels)[:1]) for qid, labels in metadata.items() if any(re.search(r'\b(?:AI|SI|intelligence)\b', label, re.I) for label in labels)]
        raise ValueError(f'BTOS workbook has no recognized comparable AI/SI question metadata; candidate labels: {preview[:8]}')
    if len(set(available.values())) != len(available):
        raise ValueError('BTOS cycles have duplicate publication dates')
    latest = max(available, key=lambda c: available[c])
    error_index = {}
    for sector, qid, _, _, vals in errors:
        error_index.setdefault((sector,qid), []).append(vals)
    output = {}
    present = set()
    for sector, qid, metric, label, values in estimates:
        if metric is None:
            continue
        present.add((sector,metric))
        candidates = error_index.get((sector,qid), [])
        for cycle, day in available.items():
            if sectors and cycle != latest:
                continue
            raw, fmt, allow = values[cycle]
            value = _percent(raw, number_format=fmt, allow_plain=allow)
            if pd.isna(value):
                continue
            # Some releases retain separate rows under an ID with nonoverlapping
            # cycles. Select the populated standard-error row for this cycle.
            matching = [row for row in candidates if row.get(cycle, (None,'',False))[0] is not None]
            if not matching and len(candidates) == 1:
                matching = candidates
            if len(matching) != 1:
                raise ValueError(f'BTOS missing or ambiguous standard-error row for {sector} question {qid} cycle {cycle}')
            eraw, efmt, eallow = matching[0].get(cycle, (None,'',False))
            se = _percent(eraw, number_format=efmt, allow_plain=eallow)
            key = (sector,cycle,metric)
            if key in output:
                raise ValueError(f'BTOS duplicate comparable observation: {key}')
            output[key] = (value,se,qid,label)
    return available, latest, output, present


def _payload(output, sector, cycle):
    payload = {}
    for metric in METRICS:
        value,se,qid,label = output.get((sector,cycle,metric), (np.nan,np.nan,'',''))
        payload[metric] = value
        payload[f'{metric} SE'] = se
        payload[f'{metric} Question ID'] = qid
        payload[f'{metric} Question'] = label
    payload['Expected Adoption Gap'] = payload[METRICS[1]] - payload[METRICS[0]]
    return payload


def parse_btos_national_workbook(content: bytes) -> pd.DataFrame:
    dates, latest, output, present = _observations(content, sectors=False)
    if any(('',latest,metric) not in output for metric in METRICS):
        raise ValueError(f'BTOS national workbook lacks both comparable core responses for latest cycle {latest}')
    rows = []
    for cycle, day in sorted(dates.items(), key=lambda pair: pair[1]):
        if not all(('',cycle,metric) in output for metric in METRICS):
            continue
        rows.append({'Cycle':cycle, 'Date':day, **_payload(output,'',cycle)})
    return pd.DataFrame(rows)


def parse_btos_sector_workbook(content: bytes) -> pd.DataFrame:
    dates, latest, output, present = _observations(content, sectors=True)
    missing = [(code, metric) for code in NAICS_SECTORS for metric in METRICS if (code,metric) not in present]
    if missing:
        raise ValueError(f'BTOS sector workbook missing comparable question rows: {missing[:6]}')
    rows = []
    for sector_code, sector_name in NAICS_SECTORS.items():
        rows.append({'Sector Code':sector_code, 'Sector':sector_name, **_payload(output,sector_code,latest),
                     'Observation Date':dates[latest]})
    frame = pd.DataFrame(rows)
    if any(frame[metric].notna().sum() < len(NAICS_SECTORS)*.8 for metric in METRICS):
        raise ValueError(f'BTOS latest sector cycle {latest} lacks adequate comparable observations')
    return frame


def _ensure_expected_adoption_gap(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return frame.copy() if isinstance(frame, pd.DataFrame) else pd.DataFrame()
    output = frame.copy()
    current = pd.to_numeric(output.get("Current AI Use"), errors="coerce")
    expected = pd.to_numeric(output.get("Expected AI Use"), errors="coerce")
    if isinstance(current, pd.Series) and isinstance(expected, pd.Series):
        output["Current AI Use"] = current
        output["Expected AI Use"] = expected
        output["Expected Adoption Gap"] = expected - current
    return output


def _merge_national_history(retained, candidate):
    if candidate.empty:
        raise ValueError('BTOS national candidate is empty')
    if retained.empty:
        return candidate, []
    retained, candidate = retained.copy(), candidate.copy()
    for frame in (retained,candidate):
        frame['Date'] = pd.to_datetime(frame['Date'], errors='raise').dt.normalize()
        frame['Cycle'] = frame['Cycle'].map(_id)
        if frame['Date'].duplicated().any() or frame['Cycle'].duplicated().any():
            raise ValueError('BTOS national history contains duplicate dates or cycles')
    if candidate['Date'].max() < retained['Date'].max():
        raise ValueError('BTOS national candidate is older than retained history')
    old = retained.set_index('Date')
    new = candidate.set_index('Date')
    revisions = []
    for day in old.index.intersection(new.index):
        if old.at[day,'Cycle'] != new.at[day,'Cycle']:
            raise ValueError(f'BTOS conflicting cycle for {day.date()}')
        for metric in (*METRICS, *(f'{m} SE' for m in METRICS)):
            a,b = old.at[day,metric],new.at[day,metric]
            if pd.notna(a) and pd.notna(b) and abs(float(a)-float(b)) > 1e-8:
                revisions.append(f'{day.date()} {metric}')
    # Existing observations remain immutable pending explicit revision review.
    # Append genuine new release dates and do not shorten the prior series.
    merged = pd.concat([retained,candidate[~candidate['Date'].isin(retained['Date'])]],ignore_index=True)
    if merged['Cycle'].duplicated().any():
        raise ValueError('BTOS cycle maps to conflicting release dates')
    return merged.sort_values('Date',kind='stable').reset_index(drop=True), revisions


def _sector_diagnostics(sector):
    return {
        'sector_rows':len(sector),
        'suppressed_current_sectors':sector.loc[sector['Current AI Use'].isna(),'Sector Code'].astype(str).tolist(),
        'suppressed_expected_sectors':sector.loc[sector['Expected AI Use'].isna(),'Sector Code'].astype(str).tolist(),
    }


def _refresh_core_btos_with_workbook_fallback(local_national,local_sector,*,today=None):
    """Keep the structured path first, then the official bulk releases."""
    from datetime import date as _date
    from loaders.acquisition_scope import acquire
    try:
        return _refresh_core_btos(local_national,local_sector,today=today)
    except Exception as api_error:
        def workbook(url):
            def fetch():
                response=requests.get(url,timeout=60,headers=BTOS_REQUEST_HEADERS)
                response.raise_for_status()
                return response.content
            return acquire(('Census','BTOS-bulk-fallback',url),fetch)[0]
        national=parse_btos_national_workbook(workbook(BTOS_NATIONAL_URL))
        sector=parse_btos_sector_workbook(workbook(BTOS_SECTOR_URL))
        cutoff=pd.Timestamp(today or _date.today())
        national=national.loc[pd.to_datetime(national['Date']).le(cutoff)].copy()
        sector=sector.loc[pd.to_datetime(sector['Observation Date']).le(cutoff)].copy()
        if national.empty or sector.empty or national['Date'].max()!=sector['Observation Date'].max():
            raise ValueError('BTOS official bulk fallback release mismatch') from None
        return national,sector,{'acquisition':'official_bulk_fallback','api_error':type(api_error).__name__}


def _refresh_core_btos(local_national, local_sector, *, today=None):
    """Return validated core release candidates. Off-cycle calls are unnecessary.

    The direct National workbook is used only for its official publication-date
    table (including holiday exceptions). No national estimates or Sector
    workbook are parsed on the normal incremental path.
    """
    today = today or date.today()
    if local_national.empty or local_sector.empty:
        # Full historical bootstrap remains the direct published bulk download;
        # the API would require one data request per historical period.
        def workbook(url):
            response = requests.get(url, timeout=60, headers=BTOS_REQUEST_HEADERS)
            response.raise_for_status()
            return response.content
        national = parse_btos_national_workbook(workbook(BTOS_NATIONAL_URL))
        sector = parse_btos_sector_workbook(workbook(BTOS_SECTOR_URL))
        return national, sector, {'acquisition':'official_bulk_history'}
    latest = pd.Timestamp(local_national['Date'].max()).normalize()
    if pd.Timestamp(local_sector['Observation Date'].max()).normalize() != latest:
        raise ValueError('BTOS retained national and sector dates disagree')
    # Force refresh schedules the node, not a historical reconstruction.
    # 2025-12-31 was one day early. Allow a two-day holiday margin while
    # suppressing repeated probes of an already published biweekly release.
    if automation_mode() and today < latest.date() + timedelta(days=12):
        return None, None, {'source_mode':'retained_current','latest_publication_date':str(latest.date()),'acquisition':'no_release_due'}
    catalog = btos_api.period_catalog(btos_api.fetch_json(btos_api.BASE))
    anchor = [row for row in catalog if 1 <= (latest.date()-row[2]).days <= 13]
    if len(anchor) != 1:
        raise ValueError('BTOS retained publication-to-collection mapping ambiguous')
    next_period = next((row for row in catalog if row[0] == anchor[0][0]+1),None)
    if next_period is None:
        raise ValueError('BTOS period catalog lacks the next collection')
    if today <= next_period[2]:
        return None,None,{'source_mode':'retained_current','latest_publication_date':str(latest.date()),'acquisition':'collection_in_progress'}
    def calendar():
        response = requests.get(BTOS_NATIONAL_URL, timeout=60, headers=BTOS_REQUEST_HEADERS)
        response.raise_for_status()
        return _cycle_dates(response.content)
    dates = acquire(('Census','BTOS-publication-calendar'),calendar)[0]
    if not dates or latest not in dates.values():
        raise ValueError('BTOS official publication calendar lost retained boundary')
    if not any(latest < day <= pd.Timestamp(today) for day in dates.values()):
        if today >= next_period[2] + timedelta(days=4):
            raise ValueError('BTOS expected release not yet available in calendar')
        return None, None, {'source_mode':'retained_current','latest_publication_date':str(latest.date()),'acquisition':'calendar_no_new_release'}
    releases = btos_api.map_releases(catalog,dates,retained_date=latest,today=today)
    if not releases:
        raise ValueError('BTOS no mapped new release')
    frames=[]
    for cycle,day,period,start,end in releases:
        payload = btos_api.fetch_json(f'{btos_api.BASE}/{period}/data')
        national,sector = btos_api.normalize_period(payload,period=period,start=start,end=end,cycle=cycle,
            publication_date=day,sector_names=NAICS_SECTORS,question_metric=_question_metric)
        frames.append(national)
    return pd.concat(frames,ignore_index=True),sector,{'acquisition':'BTOS_API','period_ids':[r[2] for r in releases]}


def _persist(national: pd.DataFrame, sector: pd.DataFrame) -> None:
    if not repository_writes_enabled():
        return
    national_out = _ensure_expected_adoption_gap(national)
    national_out["Date"] = pd.to_datetime(national_out["Date"], errors="coerce").dt.date.astype(str)
    sector_out = _ensure_expected_adoption_gap(sector)
    sector_out["Observation Date"] = pd.to_datetime(sector_out["Observation Date"], errors="coerce").dt.date.astype(str)
    atomic_write_bundle({NATIONAL_HISTORY_PATH:national_out.to_csv(index=False).encode('utf-8'),
                         SECTOR_SNAPSHOT_PATH:sector_out.to_csv(index=False).encode('utf-8')},
                        transaction_key=NATIONAL_HISTORY_PATH)


def _load_local() -> tuple[pd.DataFrame, pd.DataFrame]:
    national = pd.read_csv(NATIONAL_HISTORY_PATH) if NATIONAL_HISTORY_PATH.exists() else pd.DataFrame()
    sector = pd.read_csv(SECTOR_SNAPSHOT_PATH) if SECTOR_SNAPSHOT_PATH.exists() else pd.DataFrame()
    legacy_gap_column = "Adoption" + " Pipeline"
    if legacy_gap_column in national.columns and "Expected Adoption Gap" not in national.columns:
        national = national.rename(columns={legacy_gap_column: "Expected Adoption Gap"})
    if legacy_gap_column in sector.columns and "Expected Adoption Gap" not in sector.columns:
        sector = sector.rename(columns={legacy_gap_column: "Expected Adoption Gap"})
    if not national.empty:
        national["Date"] = pd.to_datetime(national["Date"], errors="coerce", format="mixed")
        for column in ["Current AI Use", "Expected AI Use", "Expected Adoption Gap", "Current AI Use SE", "Expected AI Use SE"]:
            if column in national.columns:
                national[column] = pd.to_numeric(national[column], errors="coerce")
        national = national.dropna(subset=["Date"]).sort_values("Date", kind="stable")
    if not sector.empty:
        sector["Observation Date"] = pd.to_datetime(sector["Observation Date"], errors="coerce", format="mixed")
        for column in ["Current AI Use", "Expected AI Use", "Expected Adoption Gap", "Current AI Use SE", "Expected AI Use SE"]:
            if column in sector.columns:
                sector[column] = pd.to_numeric(sector[column], errors="coerce")
    national = _ensure_expected_adoption_gap(national)
    sector = _ensure_expected_adoption_gap(sector)
    return national, sector


def _load_consumer_history() -> pd.DataFrame:
    if not CONSUMER_HISTORY_PATH.exists() or CONSUMER_HISTORY_PATH.stat().st_size == 0:
        return pd.DataFrame(columns=["Date", "Series", "Value", "Series ID", "Unit", "Frequency", "Population", "Source", "Retrieved"])
    try:
        frame = pd.read_csv(CONSUMER_HISTORY_PATH)
    except Exception as exc:
        debug_print(f"Consumer adoption history load failed -> {exc}")
        return pd.DataFrame(columns=["Date", "Series", "Value", "Series ID", "Unit", "Frequency", "Population", "Source", "Retrieved"])
    frame["Date"] = pd.to_datetime(frame.get("Date"), errors="coerce", format="mixed")
    frame["Value"] = pd.to_numeric(frame.get("Value"), errors="coerce")
    return frame.dropna(subset=["Date", "Series", "Value"]).sort_values(["Series", "Date"], kind="stable").reset_index(drop=True)


def _consumer_latest(history: pd.DataFrame, series: str) -> dict:
    if history is None or history.empty:
        return {"value": np.nan, "date": None, "series_id": ""}
    rows = history.loc[history.get("Series", pd.Series("", index=history.index)).astype(str).eq(series)]
    if rows.empty:
        return {"value": np.nan, "date": None, "series_id": ""}
    latest = rows.sort_values("Date", kind="stable").iloc[-1]
    return {
        "value": float(latest["Value"]),
        "date": pd.Timestamp(latest["Date"]),
        "series_id": str(latest.get("Series ID", "")),
    }


def _summarize(national: pd.DataFrame, sector: pd.DataFrame, *, source: str, consumer: pd.DataFrame | None = None) -> dict:
    national = _ensure_expected_adoption_gap(national)
    sector = _ensure_expected_adoption_gap(sector)
    consumer = consumer.copy() if isinstance(consumer, pd.DataFrame) else pd.DataFrame()
    consumer_overall = _consumer_latest(consumer, "Overall use")
    consumer_personal = _consumer_latest(consumer, "Personal / outside work")
    consumer_work = _consumer_latest(consumer, "Work use")
    consumer_active = _consumer_latest(consumer, "Used last week")
    consumer_daily = _consumer_latest(consumer, "Daily use")
    if national.empty:
        return {
            "source_mode": "unavailable",
            "source": source,
            "snapshot_date": None,
            "national_history": national,
            "sector_snapshot": sector,
            "current_use": np.nan,
            "expected_use": np.nan,
            "expected_adoption_gap": np.nan,
            "annual_change": np.nan,
            "consumer_history": consumer,
            "consumer_overall": consumer_overall,
            "consumer_personal": consumer_personal,
            "consumer_work": consumer_work,
            "consumer_active": consumer_active,
            "consumer_daily": consumer_daily,
        }
    latest = national.iloc[-1]
    latest_date = pd.Timestamp(latest["Date"])
    prior = national.loc[(national["Date"] <= latest_date - pd.DateOffset(years=1)) & (national['Date'] >= COMPARABLE_FROM)]
    annual_change = np.nan
    if not prior.empty and latest_date >= COMPARABLE_FROM:
        annual_change = float(latest["Current AI Use"]) - float(prior.iloc[-1]["Current AI Use"])
    return {
        "source_mode": "live" if source.endswith("Live") else "local_history",
        "source": source,
        "snapshot_date": latest_date.date().isoformat(),
        "national_history": national,
        "sector_snapshot": sector,
        "current_use": float(latest["Current AI Use"]),
        "expected_use": float(latest["Expected AI Use"]),
        "expected_adoption_gap": float(latest["Expected AI Use"] - latest["Current AI Use"]),
        "current_use_se": pd.to_numeric(latest.get("Current AI Use SE"), errors="coerce"),
        "expected_use_se": pd.to_numeric(latest.get("Expected AI Use SE"), errors="coerce"),
        "annual_change": annual_change,
        "consumer_history": consumer,
        "consumer_overall": consumer_overall,
        "consumer_personal": consumer_personal,
        "consumer_work": consumer_work,
        "consumer_active": consumer_active,
        "consumer_daily": consumer_daily,
    }


@st.cache_data(ttl=43200)
def load_adoption_data(
    force_refresh: bool = False,
    refresh_token: int = 0,
    allow_live: bool = False,
) -> dict:
    del refresh_token
    live_refresh = bool(force_refresh and allow_live)
    local_national, local_sector = _load_local()
    consumer_history = _load_consumer_history()
    depth = load_adoption_depth(force_refresh=live_refresh, allow_live=allow_live)
    depth_report = dict(depth.get("load_report") or {})
    try:
        depth["snapshot"] = build_adoption_depth_snapshot(depth.get("table"))
        if live_refresh and depth_report.get("source_mode") == "live_candidate":
            persist_adoption_depth_source(depth.get("table"))
            depth_report["source_mode"] = "live_refresh"
    except Exception as exc:
        if not live_refresh or depth_report.get("source_mode") != "live_candidate":
            raise
        retained_depth = depth.get("retained_table")
        if isinstance(retained_depth, pd.DataFrame) and not retained_depth.empty:
            depth["table"] = retained_depth
            depth["snapshot"] = build_adoption_depth_snapshot(retained_depth)
            depth_report = {
                **depth_report,
                "source_mode": "retained_fallback",
                "error": f"{type(exc).__name__}: {exc}",
            }
        else:
            depth["table"] = pd.DataFrame()
            depth["snapshot"] = build_adoption_depth_snapshot(None)
            depth_report = {
                **depth_report,
                "source_mode": "unavailable",
                "error": f"{type(exc).__name__}: {exc}",
            }
    depth.pop("retained_table", None)
    depth["load_report"] = depth_report
    reports = {"depth": depth_report}
    if not live_refresh:
        payload = _summarize(
            local_national,
            local_sector,
            source="Census BTOS Local History",
            consumer=consumer_history,
        )
        payload["depth"] = depth
        payload["source_mode"] = "retained_official" if not local_national.empty else "unavailable"
        payload["load_report"] = {
            "source_mode": payload["source_mode"],
            "datasets": reports,
        }
        return payload

    try:
        consumer_history, reports["consumer"] = refresh_templated_history(
            CONSUMER_HISTORY_PATH,
            start_date="2025-01-01",
            required_columns=("Series", "Unit", "Frequency", "Population", "Source"),
        )
    except Exception as exc:
        reports["consumer"] = {
            "source_mode": "retained_fallback",
            "errors": {"consumer": f"{type(exc).__name__}: {exc}"},
        }

    source = "Census BTOS Local History"
    national, sector = local_national, local_sector
    try:
        candidate_national, candidate_sector, acquisition = _refresh_core_btos_with_workbook_fallback(local_national,local_sector)
        if candidate_national is None:
            reports['business'] = {**acquisition,
                **_sector_diagnostics(local_sector),
            }
        else:
            latest_national = candidate_national['Date'].max()
            sector_dates = pd.to_datetime(candidate_sector['Observation Date'], errors='raise').unique()
            if len(sector_dates) != 1 or pd.Timestamp(sector_dates[0]) != latest_national:
                raise ValueError('BTOS national and sector release dates do not match')
            if not local_sector.empty and latest_national < pd.to_datetime(local_sector['Observation Date']).max():
                raise ValueError('BTOS sector candidate is older than retained snapshot')
            merged, revisions = _merge_national_history(local_national,candidate_national)
            if any(issue.startswith(str(latest_national.date())) for issue in revisions):
                raise ValueError(f'BTOS latest national observation has a pending revision: {revisions[:4]}')
            _persist(merged, candidate_sector)
            national, sector = merged, candidate_sector
            source = "Census BTOS Live"
            reports['business'] = {
                **acquisition,
                'source_mode':'partial_refresh' if revisions else 'live_refresh',
                'errors':{'historical_revisions':f'{len(revisions)} historical revisions held; {revisions[:5]}'} if revisions else {},
                'latest_publication_date':str(latest_national.date()),
                'comparable_from':str(COMPARABLE_FROM.date()),
                'national_rows':len(national), **_sector_diagnostics(sector),
            }
    except Exception as exc:
        debug_print(f"BTOS adoption refresh failed -> {exc}")
        reports["business"] = {
            "source_mode": "retained_fallback",
            "errors": {"btos": f"{type(exc).__name__}: {exc}"},
        }

    payload = _summarize(national, sector, source=source, consumer=consumer_history)
    payload["depth"] = depth
    modes = [str(report.get("source_mode", "")) for report in reports.values()]
    payload["source_mode"] = (
        "live_refresh" if modes and "live_refresh" in modes and all(mode in {"live_refresh", "retained_current", "retained_official"} for mode in modes)
        else "retained_current" if modes and all(mode in {"retained_current", "retained_official"} for mode in modes)
        else "partial_refresh" if any(mode in {"live_refresh", "partial_refresh"} for mode in modes)
        else "retained_fallback"
    )
    payload["load_report"] = {"source_mode": payload["source_mode"], "datasets": reports}
    return payload
