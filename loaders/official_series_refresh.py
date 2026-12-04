from __future__ import annotations

from datetime import date
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
from pathlib import Path
import re
import threading
import time
from typing import Iterable

import pandas as pd
import requests

from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_csv

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
BLS_API_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
DEFAULT_TIMEOUT = 30
AUTOMATION_TIMEOUT = 12
_API_LOCK = threading.Lock()
_API_NEXT_REQUEST = 0.0
# Native BLS identifiers, not FRED aliases (notably LES...Q / LEU...Q).
_BLS_NATIVE = re.compile(r"(?:CES\d{10}|JTS\d{15}[A-Z]{3}|PRS\d{8})\Z")
# This exact BLS series is independently published by FRED with the same
# quarterly year-over-year units. Native BLS returned no usable observations.
_FRED_VERIFIED_EXCEPTIONS = frozenset({"PRS30006041"})


class FredSeriesBatch(dict):
    """Successful series plus individual failures; failed series are never erased."""

    def __init__(self, *args, errors=None, network_requests=0, providers=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.errors = dict(errors or {})
        self.network_requests = int(network_requests)
        self.providers = dict(providers or {})


def _fred_api_key() -> str:
    key = str(os.getenv("FRED_API_KEY", "") or "").strip()
    if key:
        return key
    try:
        import streamlit as st
        return str(st.secrets.get("FRED_API_KEY", "") or "").strip()
    except Exception:
        return ""


def _wait_for_fred_slot() -> None:
    # Share the rate budget across domain loaders within this process.
    global _API_NEXT_REQUEST
    with _API_LOCK:
        now = time.monotonic()
        if _API_NEXT_REQUEST > now:
            time.sleep(_API_NEXT_REQUEST - now)
        _API_NEXT_REQUEST = time.monotonic() + 0.6


def _fetch_api_series(series_id: str, key: str, start_date: str | None, timeout: int) -> pd.DataFrame:
    params = {"api_key": key, "file_type": "json", "series_id": series_id,
              "sort_order": "asc", "limit": 100000}
    if start_date:
        params["observation_start"] = str(start_date)
    _wait_for_fred_slot()
    try:
        response = requests.get(FRED_API_URL, params=params, timeout=timeout)
        # Do not put the authenticated request URL or untrusted text into logs.
        if response.status_code != 200:
            try:
                detail = str(response.json().get("error_message", ""))
                detail = re.sub(r"(?i)api_key\s*[=:]\s*[^\s&]+", "api_key=[redacted]", detail)
                detail = detail.replace(key, "[redacted]") if key else detail
                detail = re.sub(r"https?://\S+", "[url redacted]", detail)[:300]
            except Exception:
                detail = ""
            raise ValueError(f"FRED API HTTP {response.status_code} for {series_id}" + (f": {detail}" if detail else ""))
        payload = response.json()
        rows = payload.get("observations", [])
        if int(payload.get("count", len(rows))) > len(rows):
            raise ValueError(f"FRED API history was truncated for {series_id}")
        raw = pd.DataFrame(rows)
        if not {"date", "value"}.issubset(raw.columns):
            raise ValueError(f"FRED API returned no recognized observations for {series_id}")
        frame = pd.DataFrame({"Date": pd.to_datetime(raw["date"], errors="coerce"),
                              "Value": pd.to_numeric(raw["value"], errors="coerce")})
        frame = frame.replace([float("inf"), float("-inf")], float("nan"))
        frame = frame.dropna().sort_values("Date").drop_duplicates("Date", keep="last")
        if frame.empty:
            raise ValueError(f"FRED API returned no numeric observations for {series_id}")
        return frame.reset_index(drop=True)
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("FRED API"):
            raise
        raise RuntimeError(f"FRED API {type(exc).__name__} for {series_id}") from None


def _request_timeout(timeout: int | None = None) -> int:
    if timeout is not None:
        return max(1, int(timeout))
    if str(os.getenv("AI_MACRO_MODE", "") or "").strip().lower() == "automation":
        return AUTOMATION_TIMEOUT
    return DEFAULT_TIMEOUT


def _parse_fred_response(content: bytes, series_ids: list[str]) -> dict[str, pd.DataFrame]:
    raw = pd.read_csv(BytesIO(content))
    date_column = next(
        (column for column in ("DATE", "observation_date", "Date") if column in raw.columns),
        None,
    )
    if date_column is None:
        raise ValueError("FRED contract changed; observation date column not found")

    dates = pd.to_datetime(raw[date_column], errors="coerce", format="mixed")
    output: dict[str, pd.DataFrame] = {}
    for series_id in series_ids:
        if series_id not in raw.columns:
            continue
        frame = pd.DataFrame(
            {
                "Date": dates,
                "Value": pd.to_numeric(raw[series_id], errors="coerce"),
            }
        )
        output[series_id] = (
            frame.dropna(subset=["Date", "Value"])
            .sort_values("Date", kind="stable")
            .drop_duplicates("Date", keep="last")
            .reset_index(drop=True)
        )
    return output


def fetch_fred_series_batch(
    series_ids: Iterable[str],
    *,
    start_date: str | None = None,
    timeout: int | None = None,
) -> dict[str, pd.DataFrame]:
    """Use the authenticated FRED API when configured, otherwise public CSV."""
    ids = list(dict.fromkeys(str(series_id).strip() for series_id in series_ids if str(series_id).strip()))
    if not ids:
        return FredSeriesBatch()
    key = _fred_api_key()
    if key:
        def fetch(series_id):
            try:
                return series_id, _fetch_api_series(series_id, key, start_date, _request_timeout(timeout)), None
            except Exception as exc:
                return series_id, None, str(exc)
        with ThreadPoolExecutor(max_workers=min(3, len(ids))) as pool:
            results = list(pool.map(fetch, ids))
        output = FredSeriesBatch(network_requests=len(ids), providers={sid: "FRED" for sid in ids})
        for series_id, frame, error in results:
            if error:
                output.errors[series_id] = error
            else:
                output[series_id] = frame
        if not output:
            raise RuntimeError("; ".join(output.errors.values()))
        return output
    params = {"id": ",".join(ids)}
    if start_date:
        params["cosd"] = str(start_date)
    response = requests.get(
        FRED_CSV_URL,
        params=params,
        timeout=_request_timeout(timeout),
        headers={"User-Agent": "ai-macro-domain-refresh/1.1"},
    )
    response.raise_for_status()
    output = FredSeriesBatch(_parse_fred_response(response.content, ids), network_requests=1,
                             providers={sid: "FRED" for sid in ids})
    output.errors = {sid: "FRED CSV returned no numeric observations" for sid in ids
                     if sid not in output or output[sid].empty}
    return output


def _parse_bls_series(series_id: str, rows: list[dict]) -> pd.DataFrame:
    """Convert BLS native monthly/quarterly periods to the retained date convention.

    M13 and Q05 are annual averages, not monthly/quarterly observations.
    Values are already expressed in the requested series' published units.
    """
    records = []
    quarterly = series_id.startswith("PRS")
    for row in rows:
        period = str(row.get("period", ""))
        year = str(row.get("year", ""))
        if not re.fullmatch(r"\d{4}", year):
            raise ValueError(f"BLS invalid year for {series_id}")
        if period in {"M13", "Q05", "A01"}:
            continue
        if quarterly and re.fullmatch(r"Q0[1-4]", period):
            month = 1 + (int(period[1:]) - 1) * 3
        elif not quarterly and re.fullmatch(r"M(?:0[1-9]|1[0-2])", period):
            month = int(period[1:])
        else:
            raise ValueError(f"BLS unexpected period {period!r} for {series_id}")
        value = pd.to_numeric(row.get("value"), errors="coerce")
        if pd.isna(value) or not float("-inf") < float(value) < float("inf"):
            continue
        observed = pd.Timestamp(year=int(year), month=month, day=1)
        if observed > pd.Timestamp(date.today()):
            raise ValueError(f"BLS future observation for {series_id}: {observed.date()}")
        records.append((observed, float(value)))
    frame = pd.DataFrame(records, columns=["Date", "Value"])
    if frame.empty or frame["Date"].duplicated().any():
        raise ValueError(f"BLS empty or duplicate observations for {series_id}")
    return frame.sort_values("Date").reset_index(drop=True)


def fetch_bls_series_batch(series_ids: Iterable[str], *, start_date: str | None = None,
                           timeout: int | None = None) -> FredSeriesBatch:
    """BLS v1 POST: at most 25 series and 10 calendar years per request."""
    ids = list(dict.fromkeys(str(s).strip() for s in series_ids if str(s).strip()))
    output = FredSeriesBatch(providers={sid: "BLS" for sid in ids})
    if not ids:
        return output
    start = pd.Timestamp(start_date or f"{date.today().year - 9}-01-01")
    end_year = date.today().year
    pieces = {sid: [] for sid in ids}
    for year in range(start.year, end_year + 1, 10):
        for offset in range(0, len(ids), 25):
            batch = ids[offset:offset + 25]
            output.network_requests += 1
            try:
                response = requests.post(BLS_API_URL, json={"seriesid": batch,
                    "startyear": str(year), "endyear": str(min(year + 9, end_year))},
                    timeout=max(30, _request_timeout(timeout)),
                    headers={"User-Agent": "ai-macro-domain-refresh/1.2", "Accept": "application/json"})
                response.raise_for_status()
                payload = response.json()
                if payload.get("status") != "REQUEST_SUCCEEDED":
                    raise ValueError(f"BLS {payload.get('status', 'unknown')}: {payload.get('message', [])}")
                results = payload.get("Results", {}).get("series", [])
                if not isinstance(results, list):
                    raise ValueError("BLS response lacks series list")
                returned = {}
                for entry in results:
                    sid = entry.get("seriesID")
                    if sid in returned:
                        raise ValueError(f"BLS duplicate series {sid}")
                    returned[sid] = entry.get("data", [])
                for sid in batch:
                    try:
                        parsed = _parse_bls_series(sid, returned.get(sid, []))
                        if not parsed["Date"].dt.year.between(year, min(year + 9, end_year)).all():
                            raise ValueError(f"BLS observations outside requested years for {sid}")
                        pieces[sid].append(parsed)
                    except Exception as exc:
                        output.errors[sid] = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                for sid in batch:
                    output.errors[sid] = f"BLS {type(exc).__name__}: {exc}"
    for sid in ids:
        if sid in output.errors or not pieces[sid]:
            output.errors.setdefault(sid, "BLS returned no usable observations")
            continue
        frame = pd.concat(pieces[sid], ignore_index=True).sort_values("Date")
        frame = frame.loc[frame["Date"].ge(start)].reset_index(drop=True)
        if frame.empty or frame["Date"].duplicated().any():
            output.errors[sid] = "BLS returned empty or overlapping periods"
            continue
        output[sid] = frame
    return output


def _fetch_official_series_batch(series_ids: list[str], *, start_date: str | None) -> FredSeriesBatch:
    """Separate native BLS contracts from genuine FRED IDs; isolate failures."""
    bls = [sid for sid in series_ids if _BLS_NATIVE.fullmatch(sid)
           and sid not in _FRED_VERIFIED_EXCEPTIONS]
    fred = [sid for sid in series_ids if sid not in bls]
    result = FredSeriesBatch()
    for ids, fetch, provider in ((bls, fetch_bls_series_batch, "BLS"),
                                 (fred, fetch_fred_series_batch, "FRED")):
        if not ids:
            continue
        result.providers.update({sid: provider for sid in ids})
        try:
            data = fetch(ids, start_date=start_date)
            result.update(data)
            result.errors.update(getattr(data, "errors", {}))
            result.network_requests += getattr(data, "network_requests", 1)
        except Exception as exc:
            result.errors.update({sid: f"{type(exc).__name__}: {exc}" for sid in ids})
            result.network_requests += len(ids) if provider == "FRED" and _fred_api_key() else 1
    return result


def fetch_fred_series(
    series_id: str,
    *,
    start_date: str | None = None,
    timeout: int | None = None,
) -> pd.DataFrame:
    """Return one official FRED series as Date/Value after contract validation."""
    clean_id = str(series_id).strip()
    batch = fetch_fred_series_batch(
        [clean_id],
        start_date=start_date,
        timeout=timeout,
    )
    result = batch.get(clean_id)
    if result is None or result.empty:
        raise ValueError(getattr(batch, "errors", {}).get(clean_id, f"FRED returned no observations for {clean_id}"))
    return result


def _history_gaps(previous: pd.Series, fetched: pd.Series, start_date: str | None) -> int:
    previous = pd.to_datetime(previous, errors="coerce", format="mixed").dropna()
    if start_date:
        previous = previous.loc[previous.ge(pd.Timestamp(start_date))]
    return len(set(previous) - set(pd.to_datetime(fetched)))


def refresh_templated_history(
    path: str | Path,
    *,
    series_id_column: str = "Series ID",
    date_column: str = "Date",
    value_column: str = "Value",
    start_date: str | None = None,
    required_columns: Iterable[str] = (),
) -> tuple[pd.DataFrame, dict]:
    """Refresh native BLS and FRED series; merge current-vintage revisions by date.

    Retained rows absent from the live response are preserved, with the original
    metadata. Coverage gaps within the requested period are reported explicitly.
    """
    target = Path(path)
    retained = pd.read_csv(target) if target.exists() and target.stat().st_size else pd.DataFrame()
    required = {series_id_column, date_column, value_column, *required_columns}
    if retained.empty or not required.issubset(retained.columns):
        missing = sorted(required - set(retained.columns))
        raise ValueError(f"Refresh template is unavailable for {target.name}; missing {missing}")

    templates = (
        retained.loc[retained[series_id_column].fillna("").astype(str).str.strip().ne("")]
        .sort_values([series_id_column, date_column], kind="stable")
        .drop_duplicates(series_id_column, keep="last")
    )
    series_ids = [str(value).strip() for value in templates[series_id_column].tolist()]
    refreshed_frames: list[pd.DataFrame] = []
    successful: list[str] = []
    errors: dict[str, str] = {}

    try:
        fetched_by_series = _fetch_official_series_batch(series_ids, start_date=start_date)
        errors.update(getattr(fetched_by_series, "errors", {}))
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        fetched_by_series = {}
        errors.update({series_id: message for series_id in series_ids})

    template_rows = {
        str(row[series_id_column]).strip(): row
        for _, row in templates.iterrows()
    }
    for series_id in series_ids:
        fetched = fetched_by_series.get(series_id)
        if fetched is None or fetched.empty:
            errors.setdefault(series_id, "ValueError: source returned no numeric observations")
            continue
        template = template_rows[series_id]
        previous = pd.to_datetime(retained.loc[retained[series_id_column].astype(str).str.strip().eq(series_id), date_column], errors="coerce", format="mixed")
        if not previous.dropna().empty and fetched["Date"].max() < previous.max():
            errors[series_id] = "Source history is older than retained observations; retained series preserved"
            continue
        metadata = {
            column: template[column]
            for column in retained.columns
            if column not in {date_column, value_column}
        }
        output = fetched.rename(columns={"Date": date_column, "Value": value_column})
        if "Retrieved" in metadata:
            metadata["Retrieved"] = date.today().isoformat()
        for column, value in metadata.items():
            output[column] = value
        refreshed_frames.append(output[retained.columns])
        successful.append(series_id)
        missing_dates = _history_gaps(previous, fetched["Date"], start_date)
        if missing_dates:
            errors[series_id] = f"Live source omitted {missing_dates} retained dates within requested history; those observations preserved"
        else:
            errors.pop(series_id, None)

    # All unmatched retained dates survive, including dates before start_date.
    concat_parts = [frame for frame in [retained, *refreshed_frames] if frame is not None and not frame.empty]
    combined = pd.concat(concat_parts, ignore_index=True, sort=False) if concat_parts else retained.iloc[0:0].copy()
    combined[series_id_column] = combined[series_id_column].astype("string").str.strip()
    combined[date_column] = pd.to_datetime(combined[date_column], errors="coerce", format="mixed")
    combined[value_column] = pd.to_numeric(combined[value_column], errors="coerce")
    combined = (
        combined.dropna(subset=[date_column, value_column])
        .sort_values([series_id_column, date_column], kind="stable")
        .drop_duplicates([series_id_column, date_column], keep="last")
        .reset_index(drop=True)
    )
    if repository_writes_enabled() and successful:
        persisted = combined.copy()
        persisted[date_column] = persisted[date_column].dt.date.astype(str)
        atomic_write_csv(persisted, target)

    report = {
        "source_mode": (
            "live_refresh" if successful and not errors
            else "partial_refresh" if successful
            else "retained_fallback"
        ),
        "requested_series": int(len(templates)),
        "refreshed_series": successful,
        "errors": errors,
        "returned_rows": int(len(combined)),
        "network_requests": getattr(fetched_by_series, "network_requests", len(series_ids) if _fred_api_key() else int(bool(series_ids))),
        "series_providers": getattr(fetched_by_series, "providers", {}),
    }
    return combined, report


def refresh_single_series(
    path: str | Path,
    *,
    series_id: str,
    output_date_column: str,
    output_value_column: str,
    start_date: str | None = None,
) -> tuple[pd.DataFrame, dict]:
    target = Path(path)
    try:
        fetched = fetch_fred_series(series_id, start_date=start_date)
        if fetched.empty:
            raise ValueError("source returned no numeric observations")
        output = fetched.rename(columns={"Date": output_date_column, "Value": output_value_column})
        missing_dates = 0
        if target.exists() and target.stat().st_size:
            retained = pd.read_csv(target)
            previous = pd.to_datetime(retained[output_date_column], errors="coerce", format="mixed")
            if not previous.dropna().empty and fetched["Date"].max() < previous.max():
                raise ValueError("Source history is older than retained observations; retained series preserved")
            missing_dates = _history_gaps(previous, fetched["Date"], start_date)
            retained[output_date_column] = previous
            retained[output_value_column] = pd.to_numeric(retained[output_value_column], errors="coerce")
            output = pd.concat([retained, output], ignore_index=True, sort=False).dropna(
                subset=[output_date_column, output_value_column]).sort_values(output_date_column, kind="stable").drop_duplicates(output_date_column, keep="last").reset_index(drop=True)
        if repository_writes_enabled():
            persisted = output.copy()
            persisted[output_date_column] = persisted[output_date_column].dt.date.astype(str)
            atomic_write_csv(persisted, target)
        return output, {
            "source_mode": "partial_refresh" if missing_dates else "live_refresh",
            "requested_series": 1,
            "refreshed_series": [series_id],
            "errors": {series_id: f"Live source omitted {missing_dates} retained dates; preserved"} if missing_dates else {},
            "returned_rows": int(len(output)),
            "network_requests": 1,
        }
    except Exception as exc:
        if target.exists() and target.stat().st_size:
            output = pd.read_csv(target)
            output[output_date_column] = pd.to_datetime(
                output[output_date_column], errors="coerce", format="mixed"
            )
            output[output_value_column] = pd.to_numeric(
                output[output_value_column], errors="coerce"
            )
        else:
            output = pd.DataFrame(columns=[output_date_column, output_value_column])
        return output, {
            "source_mode": "retained_fallback",
            "requested_series": 1,
            "refreshed_series": [],
            "errors": {series_id: f"{type(exc).__name__}: {exc}"},
            "returned_rows": int(len(output)),
            "network_requests": 1,
        }
