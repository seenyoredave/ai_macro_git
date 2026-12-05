from __future__ import annotations

from datetime import datetime, time, timedelta
from io import BytesIO
from pathlib import Path
import time as time_module

import numpy as np
import pandas as pd
import requests
import streamlit as st

from archive.archive_reader import load_energy_history
from config.debug_config import debug_print
from config.energy_config import (
    ENERGY_DATA_VERSION,
    ENERGY_POWER_SERIES,
    ENERGY_PUBLIC_SERIES,
    ENERGY_REFRESH_SERIES,
    ENERGY_RETAIL_PRICE_SERIES,
    ENERGY_RETAIL_PRICE_XLSX_URL,
    ENERGY_SERIES,
    ENERGY_WEEKLY_CUTOFF_HOUR,
    ENERGY_WEEKLY_CUTOFF_WEEKDAY,
)
from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_csv
from config.market_clock import EASTERN_TIME, eastern_now, utc_now
from loaders.energy_market_loader import load_energy_market_data
from loaders.eia_api import fetch_retail
from loaders.official_series_refresh import fetch_fred_series_batch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENERGY_SERIES_HISTORY_PATH = PROJECT_ROOT / "data" / "energy_series_history.csv"
POWER_SERIES_HISTORY_PATH = PROJECT_ROOT / "data" / "power_series_history.csv"
GRID_STORAGE_ROOT = PROJECT_ROOT / "data" / "grid_storage"
ENERGY_REQUEST_TIMEOUT = 25

def completed_energy_week(now: datetime | None = None):
    current = eastern_now(now)
    days_since_friday = (current.weekday() - ENERGY_WEEKLY_CUTOFF_WEEKDAY) % 7
    friday_date = current.date() - timedelta(days=days_since_friday)
    friday_cutoff = datetime.combine(
        friday_date,
        time(ENERGY_WEEKLY_CUTOFF_HOUR, 0),
        tzinfo=EASTERN_TIME,
    )
    if current < friday_cutoff:
        friday_date -= timedelta(days=7)
    return friday_date

def energy_cache_token(now: datetime | None = None) -> str:
    return completed_energy_week(now).isoformat()

def energy_load_decision(
    *, force_refresh: bool, has_current_archive: bool, has_any_archive: bool
) -> str:
    if force_refresh:
        return "manual_live"
    if has_current_archive:
        return "archive_current_week"
    if has_any_archive:
        return "automatic_live"
    return "bootstrap_live"

def _empty_history() -> pd.DataFrame:
    return pd.DataFrame(columns=["Date", "Series", "Value"])

def _normalize_long_history(frame: pd.DataFrame | None) -> pd.DataFrame:
    if frame is None or frame.empty:
        return _empty_history()
    required = {"Date", "Series", "Value"}
    if not required.issubset(frame.columns):
        return _empty_history()
    out = frame[["Date", "Series", "Value"]].copy()
    out["Date"] = pd.to_datetime(out["Date"], errors="coerce", format="mixed")
    out["Series"] = out["Series"].astype(str).str.strip()
    out["Value"] = pd.to_numeric(out["Value"], errors="coerce").replace(
        [np.inf, -np.inf], np.nan
    )
    out = out.dropna(subset=["Date", "Value"])
    out = out[out["Series"].isin(ENERGY_SERIES)]
    return (
        out.sort_values(["Series", "Date"], kind="stable")
        .drop_duplicates(["Date", "Series"], keep="last")
        .reset_index(drop=True)
    )

def _load_local_history() -> pd.DataFrame:
    if (
        not ENERGY_SERIES_HISTORY_PATH.exists()
        or ENERGY_SERIES_HISTORY_PATH.stat().st_size == 0
    ):
        return _empty_history()
    try:
        return _normalize_long_history(pd.read_csv(ENERGY_SERIES_HISTORY_PATH))
    except Exception as exc:
        debug_print(f"Energy local history load failed -> {exc}")
        return _empty_history()

def _persist_local_history(frame: pd.DataFrame) -> None:
    if not repository_writes_enabled():
        return
    clean = _normalize_long_history(frame)
    clean = clean[clean["Series"].isin(ENERGY_REFRESH_SERIES)]
    if clean.empty:
        return
    output = clean.copy()
    output["Date"] = output["Date"].dt.date.astype(str)
    atomic_write_csv(output, ENERGY_SERIES_HISTORY_PATH)

def _load_power_history() -> pd.DataFrame:
    if not POWER_SERIES_HISTORY_PATH.exists():
        return _empty_history()
    try:
        frame = pd.read_csv(POWER_SERIES_HISTORY_PATH)
    except Exception as exc:
        debug_print(f"Power local history load failed -> {exc}")
        return _empty_history()

    date_column = next(
        (
            column
            for column in ("Observation Date", "Date", "DATE", "date")
            if column in frame.columns
        ),
        None,
    )
    if date_column is None:
        return _empty_history()

    dates = pd.to_datetime(frame[date_column], errors="coerce", format="mixed")
    rows = []
    for name, spec in ENERGY_POWER_SERIES.items():
        column = spec["history_column"]
        if column not in frame.columns:
            continue
        values = pd.to_numeric(frame[column], errors="coerce")
        valid = dates.notna() & values.notna() & np.isfinite(values)
        if valid.any():
            rows.append(
                pd.DataFrame(
                    {
                        "Date": dates.loc[valid],
                        "Series": name,
                        "Value": values.loc[valid].astype(float),
                    }
                )
            )
    return _empty_history() if not rows else _normalize_long_history(pd.concat(rows, ignore_index=True))

def _normalize_fred_csv(frame: pd.DataFrame | None) -> pd.DataFrame:
    if frame is None or frame.empty:
        return _empty_history()
    date_column = next(
        (
            column
            for column in ("observation_date", "DATE", "Date", "date")
            if column in frame.columns
        ),
        None,
    )
    if date_column is None:
        return _empty_history()

    dates = pd.to_datetime(frame[date_column], errors="coerce", format="mixed")
    rows = []
    normalized_columns = {str(column).strip().upper(): column for column in frame.columns}
    for series_name, spec in {**ENERGY_PUBLIC_SERIES, **ENERGY_POWER_SERIES}.items():
        original_column = normalized_columns.get(spec["series_id"].upper())
        if original_column is None:
            continue
        values = pd.to_numeric(frame[original_column], errors="coerce").replace(
            [np.inf, -np.inf], np.nan
        )
        valid = dates.notna() & values.notna()
        if not valid.any():
            continue
        rows.append(
            pd.DataFrame(
                {
                    "Date": dates.loc[valid],
                    "Series": series_name,
                    "Value": values.loc[valid].astype(float),
                }
            )
        )
    if not rows:
        return _empty_history()
    return _normalize_long_history(pd.concat(rows, ignore_index=True))

def _fetch_public_energy_history() -> pd.DataFrame:
    contracts = {**ENERGY_PUBLIC_SERIES, **ENERGY_POWER_SERIES}
    fetched = fetch_fred_series_batch(spec["series_id"] for spec in contracts.values())
    rows = []
    errors = dict(getattr(fetched, "errors", {}))
    for name, spec in contracts.items():
        frame = fetched.get(spec["series_id"])
        if frame is None or frame.empty:
            errors.setdefault(spec["series_id"], "No numeric observations returned")
            continue
        part = frame.copy()
        part["Series"] = name
        rows.append(part[["Date", "Series", "Value"]])
    history = _normalize_long_history(pd.concat(rows, ignore_index=True)) if rows else _empty_history()
    if history.empty:
        raise ValueError("FRED returned no recognized Energy series")
    history.attrs["errors"] = errors
    return history

_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "sept": 9,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

def parse_eia_retail_price_workbook(content: bytes) -> pd.DataFrame:
    raw = pd.read_excel(BytesIO(content), sheet_name=0, header=None, engine="openpyxl")
    if raw.empty or raw.shape[1] < 4:
        return _empty_history()

    header_row = None
    for index, value in raw.iloc[:, 0].items():
        if str(value).strip().lower() == "period":
            header_row = int(index)
            break
    if header_row is None:
        raise ValueError("EIA retail-price workbook missing Period header")

    headers = {str(raw.iloc[header_row, column]).strip(): column for column in range(raw.shape[1])}
    if not {"Commercial", "Industrial"}.issubset(headers):
        raise ValueError("EIA retail-price workbook missing commercial or industrial columns")

    rows = []
    current_year = None
    for index in range(header_row + 1, len(raw)):
        label = str(raw.iloc[index, 0]).strip()
        lowered = label.lower()
        if lowered.startswith("year "):
            year = pd.to_numeric(label.split()[-1], errors="coerce")
            current_year = int(year) if pd.notna(year) else None
            continue
        month = _MONTHS.get(lowered)
        if current_year is None or month is None:
            continue
        date = pd.Timestamp(year=current_year, month=month, day=1)
        for series_name, spec in ENERGY_RETAIL_PRICE_SERIES.items():
            value = pd.to_numeric(raw.iloc[index, headers[spec["table_column"]]], errors="coerce")
            if pd.notna(value) and np.isfinite(value):
                rows.append({"Date": date, "Series": series_name, "Value": float(value)})

    history = _normalize_long_history(pd.DataFrame(rows))
    if history.empty:
        raise ValueError("EIA retail-price workbook produced no monthly observations")
    return history

def _fetch_retail_price_history() -> pd.DataFrame:
    retail = fetch_retail()
    national = retail.loc[retail.Geography.eq("United States") & retail.Sector.isin(["Commercial", "Industrial"])].copy()
    national["Series"] = national["Sector"] + " Electricity Price"
    return _normalize_long_history(national.rename(columns={"Price Cents per kWh":"Value"})[["Date","Series","Value"]])

def _merge_histories(*frames: pd.DataFrame) -> pd.DataFrame:
    usable = [frame for frame in frames if frame is not None and not frame.empty]
    if not usable:
        return _empty_history()
    return _normalize_long_history(pd.concat(usable, ignore_index=True))

def _series_history(history: pd.DataFrame, name: str) -> pd.DataFrame:
    if history is None or history.empty:
        return pd.DataFrame(columns=["Date", "Value"])
    subset = history.loc[history["Series"].eq(name), ["Date", "Value"]].copy()
    return subset.sort_values("Date", kind="stable").reset_index(drop=True)

def _prior_value(history: pd.DataFrame, latest_date: pd.Timestamp, spec: dict):
    if history.empty:
        return np.nan
    if spec.get("change_days"):
        target = latest_date - pd.Timedelta(days=int(spec["change_days"]))
    else:
        target = latest_date - pd.DateOffset(months=int(spec.get("change_months") or 0))
    prior = history.loc[history["Date"] <= target]
    return np.nan if prior.empty else float(prior.iloc[-1]["Value"])

def _series_payload(history: pd.DataFrame, name: str, *, source: str | None = None) -> dict:
    spec = ENERGY_SERIES[name]
    series_history = _series_history(history, name)
    if series_history.empty:
        return {
            "value": np.nan,
            "date": None,
            "change_pct": np.nan,
            "frequency": spec["frequency"],
            "unit": spec["unit"],
            "source": source or "Unavailable",
            "history": series_history,
        }

    latest = series_history.iloc[-1]
    latest_value = float(latest["Value"])
    latest_date = pd.Timestamp(latest["Date"])
    prior_value = _prior_value(series_history, latest_date, spec)
    change_pct = (
        ((latest_value / prior_value) - 1.0) * 100.0
        if np.isfinite(prior_value) and prior_value != 0
        else np.nan
    )
    return {
        "value": latest_value,
        "date": latest_date.date().isoformat(),
        "change_pct": float(change_pct) if np.isfinite(change_pct) else np.nan,
        "frequency": spec["frequency"],
        "unit": spec["unit"],
        "source": source or spec.get("source", "Current"),
        "history": series_history,
    }

def _snapshot_from_history(
    history: pd.DataFrame,
    *,
    source_mode: str,
    snapshot_date,
    decision: str,
    elapsed: float,
    error: str | None = None,
) -> dict:
    series = {
        name: _series_payload(
            history,
            name,
            source=(
                ENERGY_SERIES[name].get("source", "Current")
                if source_mode.startswith("live")
                else "Energy archive"
            ),
        )
        for name in ENERGY_REFRESH_SERIES
    }
    return {
        "version": ENERGY_DATA_VERSION,
        "source_mode": source_mode,
        "snapshot_date": snapshot_date.isoformat()
        if hasattr(snapshot_date, "isoformat")
        else str(snapshot_date),
        "series": series,
        "history": history,
        "load_report": {
            "source_mode": source_mode,
            "decision": decision,
            "elapsed_sec": float(elapsed),
            "returned_series": int(
                sum(
                    np.isfinite(pd.to_numeric(payload.get("value"), errors="coerce"))
                    for payload in series.values()
                )
            ),
            "latest_complete_date": _latest_observation_date(series),
            "requested_at_utc": utc_now().isoformat(),
            "error": error,
        },
    }

def _history_from_archive(archive: pd.DataFrame | None) -> pd.DataFrame:
    if archive is None or archive.empty:
        return _empty_history()
    rows = []
    for name in ENERGY_REFRESH_SERIES:
        if name not in archive.columns:
            continue
        values = pd.to_numeric(archive[name], errors="coerce")
        date_column = f"{name} Date"
        dates = pd.to_datetime(
            archive[date_column] if date_column in archive.columns else archive.get("Date"),
            errors="coerce",
            format="mixed",
        )
        valid = dates.notna() & values.notna() & np.isfinite(values)
        if valid.any():
            rows.append(
                pd.DataFrame(
                    {
                        "Date": dates.loc[valid],
                        "Series": name,
                        "Value": values.loc[valid].astype(float),
                    }
                )
            )
    return _empty_history() if not rows else _normalize_long_history(pd.concat(rows, ignore_index=True))

def _archive_row_is_complete(row: pd.Series | None) -> bool:
    if row is None:
        return False
    for name in ENERGY_PUBLIC_SERIES:
        value = pd.to_numeric(row.get(name, np.nan), errors="coerce")
        if pd.isna(value) or not np.isfinite(value):
            return False
    return True

def _archive_row_for_week(archive: pd.DataFrame, week_date) -> pd.Series | None:
    if archive is None or archive.empty or "Date" not in archive.columns:
        return None
    target = week_date.isoformat() if hasattr(week_date, "isoformat") else str(week_date)
    rows = archive.loc[archive["Date"].astype(str).eq(target)]
    if rows.empty:
        return None
    row = rows.iloc[-1]
    return row if _archive_row_is_complete(row) else None

def _latest_archive_row(archive: pd.DataFrame) -> pd.Series | None:
    if archive is None or archive.empty or "Date" not in archive.columns:
        return None
    working = archive.copy()
    working["_date"] = pd.to_datetime(working["Date"], errors="coerce", format="mixed")
    working = working.loc[working["_date"].notna()].sort_values("_date", kind="stable")
    if working.empty:
        return None
    complete = working.apply(_archive_row_is_complete, axis=1)
    working = working.loc[complete]
    return None if working.empty else working.iloc[-1]

def _snapshot_from_archive_row(
    row: pd.Series,
    history: pd.DataFrame,
    *,
    mode: str,
    decision: str,
    elapsed: float,
    error: str | None = None,
) -> dict:
    series = {}
    for name, spec in ENERGY_REFRESH_SERIES.items():
        value = pd.to_numeric(row.get(name, np.nan), errors="coerce")
        change = pd.to_numeric(row.get(f"{name} Change", np.nan), errors="coerce")
        observation_date = row.get(f"{name} Date", None)
        if pd.notna(value) and np.isfinite(value):
            series[name] = {
                "value": float(value),
                "date": None if pd.isna(observation_date) else str(observation_date),
                "change_pct": float(change)
                if pd.notna(change) and np.isfinite(change)
                else np.nan,
                "frequency": spec["frequency"],
                "unit": spec["unit"],
                "source": "Energy archive",
                "history": _series_history(history, name),
            }
        else:

            series[name] = _series_payload(
                history,
                name,
                source=spec.get("source", "Local retained history"),
            )
    return {
        "version": str(row.get("Version", ENERGY_DATA_VERSION)),
        "source_mode": mode,
        "snapshot_date": str(row.get("Date", "")),
        "series": series,
        "history": history,
        "load_report": {
            "source_mode": mode,
            "decision": decision,
            "elapsed_sec": float(elapsed),
            "returned_series": int(
                sum(
                    np.isfinite(pd.to_numeric(payload.get("value"), errors="coerce"))
                    for payload in series.values()
                )
            ),
            "latest_complete_date": _latest_observation_date(series),
            "requested_at_utc": utc_now().isoformat(),
            "error": error,
        },
    }

def _fred_item(fred_data: dict | None, name: str) -> dict:
    payload = (fred_data or {}).get(name, {})
    return payload if isinstance(payload, dict) else {"value": payload}

def _append_observation(history: pd.DataFrame, name: str, value, date) -> pd.DataFrame:
    numeric = pd.to_numeric(value, errors="coerce")
    parsed_date = pd.to_datetime(date, errors="coerce", format="mixed")
    if pd.isna(numeric) or not np.isfinite(numeric) or pd.isna(parsed_date):
        return history
    row = pd.DataFrame([{"Date": parsed_date, "Series": name, "Value": float(numeric)}])
    return _merge_histories(history, row)

def attach_power_series(snapshot: dict, fred_data: dict | None) -> dict:
    """Attach the current retained/FRED power observations to an energy snapshot.

    Automation refreshes domain-owned providers before shared market sources.
    Keeping this deterministic join public lets the worker refresh the FRED
    inputs later and then assemble one internally consistent final snapshot
    without contacting a domain provider twice.
    """
    power_history = _load_power_history()
    for name, spec in ENERGY_POWER_SERIES.items():
        fred_item = _fred_item(fred_data, spec["fred_name"])
        power_history = _append_observation(
            power_history,
            name,
            fred_item.get("value"),
            fred_item.get("date"),
        )
        item = _series_payload(
            power_history,
            name,
            source=str(fred_item.get("source") or "FRED archive"),
        )

        snapshot.setdefault("series", {})[name] = item

    combined_history = _merge_histories(snapshot.get("history"), power_history)
    snapshot["history"] = combined_history
    report = snapshot.setdefault("load_report", {})
    report["returned_series"] = int(
        sum(
            np.isfinite(pd.to_numeric(item.get("value"), errors="coerce"))
            for item in snapshot.get("series", {}).values()
        )
    )
    report["latest_complete_date"] = _latest_observation_date(snapshot.get("series", {}))
    return snapshot

def _read_grid_storage_table(name: str) -> pd.DataFrame:
    path = GRID_STORAGE_ROOT / name
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except Exception as exc:
        debug_print(f"Grid & Storage retained table load failed ({name}) -> {exc}")
        return pd.DataFrame()


def _attach_grid_storage_evidence(snapshot: dict) -> dict:
    snapshot["queue_outcomes_summary"] = _read_grid_storage_table("queue_outcomes_summary.csv")
    snapshot["reliability_reserve_margins"] = _read_grid_storage_table("nerc_2026_summer_reserve_margins.csv")
    snapshot["grid_storage_source_manifest"] = _read_grid_storage_table("source_manifest.csv")
    return snapshot


def _latest_observation_date(series: dict) -> str | None:
    dates = []
    for payload in (series or {}).values():
        parsed = pd.to_datetime((payload or {}).get("date"), errors="coerce", format="mixed")
        if pd.notna(parsed):
            dates.append(parsed)
    return None if not dates else max(dates).date().isoformat()

def load_energy_data(
    *,
    fred_data: dict | None = None,
    force_refresh: bool = False,
    refresh_token: int = 0,
    force_fred_refresh: bool = False,
    fred_refresh_token: int = 0,
    force_market_refresh: bool = False,
    market_refresh_token: int = 0,
    market_refresh_scope: str = "all",
    clock_token: str | None = None,
    allow_supply_live: bool = False,
    allow_fred_live: bool = False,
    allow_market_live: bool = False,
) -> dict:
    supply_refresh = bool(force_refresh and allow_supply_live)
    fred_refresh = bool(force_fred_refresh and allow_fred_live)
    market_refresh = bool(force_market_refresh and allow_market_live)
    supply_live_enabled = bool(supply_refresh or fred_refresh)
    supply_snapshot = _load_energy_data_cached(
        force_refresh=supply_refresh,
        refresh_token=int(refresh_token),
        force_fred_refresh=fred_refresh,
        fred_refresh_token=int(fred_refresh_token),
        clock_token=(clock_token or energy_cache_token()) if supply_live_enabled else "retained-snapshot",
        allow_live=supply_live_enabled,
    )
    snapshot = attach_power_series(dict(supply_snapshot), fred_data)
    market = load_energy_market_data(
        force_refresh=market_refresh,
        refresh_token=int(market_refresh_token),
        refresh_scope=str(market_refresh_scope),
        allow_live=market_refresh,
    )
    market_report = market.pop("market_load_report", {})
    snapshot.update(market)
    snapshot = _attach_grid_storage_evidence(snapshot)
    from loaders.grid_operations_api import load_grid_operations
    snapshot["grid_operations"] = load_grid_operations(live=market_refresh or supply_refresh)
    report = snapshot.setdefault("load_report", {})
    report["grid_operations"] = snapshot["grid_operations"]["reports"]
    report["market_source_mode"] = market_report.get("source_mode")
    report["market_returned_rows"] = market_report.get("returned_rows", {})
    report["market_error"] = market_report.get("error")
    report["market_refresh_scope"] = market_report.get("refresh_scope")
    report["market_refreshed_datasets"] = market_report.get("refreshed_datasets", [])
    report["market_errors"] = market_report.get("errors", {})
    report["elapsed_sec"] = float(report.get("elapsed_sec", 0.0) or 0.0) + float(market_report.get("elapsed_sec", 0.0) or 0.0)
    return snapshot

@st.cache_data(ttl=3600)
def _load_energy_data_cached(
    *,
    force_refresh: bool,
    refresh_token: int,
    force_fred_refresh: bool,
    fred_refresh_token: int,
    clock_token: str,
    allow_live: bool,
) -> dict:
    del refresh_token, fred_refresh_token, clock_token
    started = time_module.perf_counter()
    week_date = completed_energy_week()
    archive = load_energy_history()
    current_row = _archive_row_for_week(archive, week_date)
    latest_row = _latest_archive_row(archive)
    decision = (
        "manual_fred"
        if force_fred_refresh and not force_refresh
        else energy_load_decision(
            force_refresh=force_refresh,
            has_current_archive=current_row is not None,
            has_any_archive=latest_row is not None,
        )
    )
    local_history = _merge_histories(_load_local_history(), _history_from_archive(archive))

    if not force_refresh and not force_fred_refresh and not allow_live:
        if current_row is not None:
            return _snapshot_from_archive_row(
                current_row,
                local_history,
                mode="archive_read_mode",
                decision="retained_snapshot",
                elapsed=time_module.perf_counter() - started,
            )
        if latest_row is not None:
            return _snapshot_from_archive_row(
                latest_row,
                local_history,
                mode="archive_read_mode",
                decision="retained_snapshot",
                elapsed=time_module.perf_counter() - started,
            )
        return _snapshot_from_history(
            local_history,
            source_mode="retained_local" if not local_history.empty else "unavailable",
            snapshot_date=week_date,
            decision="retained_snapshot",
            elapsed=time_module.perf_counter() - started,
            error=None if not local_history.empty else "No retained Energy data is available",
        )

    if decision == "archive_current_week":
        return _snapshot_from_archive_row(
            current_row,
            local_history,
            mode="archive_current_week",
            decision=decision,
            elapsed=time_module.perf_counter() - started,
        )

    try:
        fresh_frames = []
        refresh_errors = []
        fetchers = [("FRED", _fetch_public_energy_history)]
        if not force_fred_refresh or force_refresh:
            fetchers.append(("EIA retail prices", _fetch_retail_price_history))
        for label, fetcher in fetchers:
            try:
                fresh = fetcher()
                fresh_frames.append(fresh)
                refresh_errors.extend(f"{label} {sid}: {message}" for sid, message in fresh.attrs.get("errors", {}).items())
            except Exception as source_exc:
                refresh_errors.append(f"{label}: {type(source_exc).__name__}: {source_exc}")
        if not fresh_frames:
            raise RuntimeError("; ".join(refresh_errors) or "No Energy source returned data")
        merged = _merge_histories(local_history, *fresh_frames)
        _persist_local_history(merged)
        if refresh_errors:
            mode = "live_with_local_fallback"
            error = "; ".join(refresh_errors)
        else:
            if decision == "manual_fred":
                mode = "fred_manual"
            else:
                mode = "live_manual" if decision == "manual_live" else "live_weekly"
            error = None
        return _snapshot_from_history(
            merged,
            source_mode=mode,
            snapshot_date=week_date,
            decision=decision,
            elapsed=time_module.perf_counter() - started,
            error=error,
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        debug_print(f"Energy live load failed -> {error}")
        if latest_row is not None:
            return _snapshot_from_archive_row(
                latest_row,
                local_history,
                mode="archive_fallback",
                decision=decision,
                elapsed=time_module.perf_counter() - started,
                error=error,
            )
        if not local_history.empty:
            return _snapshot_from_history(
                local_history,
                source_mode="local_history_fallback",
                snapshot_date=week_date,
                decision=decision,
                elapsed=time_module.perf_counter() - started,
                error=error,
            )
        return _snapshot_from_history(
            _empty_history(),
            source_mode="unavailable",
            snapshot_date=week_date,
            decision=decision,
            elapsed=time_module.perf_counter() - started,
            error=error,
        )
