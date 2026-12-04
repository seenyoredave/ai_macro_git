from __future__ import annotations

from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import streamlit as st

from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_bundle, atomic_write_csv
from config.debug_config import debug_print
from loaders.census import clean_header as _clean_header, parse_census_month as _parse_census_month
from analytics.spatial_context import infrastructure_attribution
from loaders.compute_manufacturing_loader import load_compute_manufacturing_data
from loaders.data_center_inventory_loader import load_data_center_inventory
from loaders.gigawatt_acquisition import refresh_gigawatt
from loaders.data_center_registry import (
    build_universal_data_center_registry,
    load_data_center_identity_decisions,
    load_fractracker_data_center_observations,
    load_gigawatt_data_center_observations,
    load_retained_universal_data_center_registry,
    persist_universal_data_center_registry,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONSTRUCTION_HISTORY_PATH = PROJECT_ROOT / "data" / "infrastructure_construction_history.csv"
DATA_CENTER_CONSTRUCTION_HISTORY_PATH = PROJECT_ROOT / "data" / "data_center_construction_history.csv"
DATA_CENTER_LOCATIONS_PATH = PROJECT_ROOT / "data" / "data_center_locations.csv"
INFRASTRUCTURE_SOURCE_MANIFEST_PATH = PROJECT_ROOT / "data" / "infrastructure" / "source_manifest.csv"

CENSUS_PRIVATE_SA_URL = "https://www.census.gov/construction/c30/xlsx/privsatime.xlsx"
CENSUS_PUBLIC_SA_URL = "https://www.census.gov/construction/c30/xlsx/pubsatime.xlsx"
DATA_CENTER_MAP_URL = (
    "https://raw.githubusercontent.com/IMMM-SFA/datacenter-atlas/refs/heads/main/"
    "static/im3_datacenter_centroids.geojson"
)

PRIVATE_SERIES = {
    "Data center": "Data Center Construction",
    "Nonresidential": "Private Nonresidential Construction",
    "Computer/ electronic/ electrical": "Computer, Electronic & Electrical Manufacturing Construction",
    "Manufacturing": "Private Manufacturing Construction",
    "Electric": "Electric Power Construction",
    "Communication": "Communication Construction",
}
PUBLIC_SERIES = {
    "Public Highway and street": "Public Highway and Street Construction",
    "Public Transportation": "Public Transportation Construction",
    "Public Water supply": "Public Water Supply Construction",
    "Public Sewage and waste disposal": "Public Sewage and Waste Disposal Construction",
}


def _parse_construction_workbook(content: bytes, *, sheet: str, series: dict[str, str]) -> pd.DataFrame:
    raw = pd.read_excel(BytesIO(content), sheet_name=sheet, header=3, engine="openpyxl")
    raw.columns = [_clean_header(column) for column in raw.columns]
    required = ["Date", *series]
    missing = [column for column in required if column not in raw.columns]
    if missing:
        raise ValueError(f"Census construction contract changed; missing columns: {missing}")
    output = raw[required].copy().rename(columns=series)
    output["Observation Date"] = output.pop("Date").map(_parse_census_month)
    for column in series.values():
        output[column] = pd.to_numeric(output[column], errors="coerce")
    return output.dropna(subset=["Observation Date"]).sort_values("Observation Date", kind="stable").drop_duplicates("Observation Date", keep="last").reset_index(drop=True)


def parse_private_infrastructure_workbook(content: bytes) -> pd.DataFrame:
    return _parse_construction_workbook(content, sheet="Private SA", series=PRIVATE_SERIES)


def parse_public_infrastructure_workbook(content: bytes) -> pd.DataFrame:
    return _parse_construction_workbook(content, sheet="Public SA", series=PUBLIC_SERIES)


def _normalize_construction_history(frame: pd.DataFrame | None) -> pd.DataFrame:
    expected = ["Observation Date", *PRIVATE_SERIES.values(), *PUBLIC_SERIES.values()]
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame(columns=expected)
    output = frame.copy()
    legacy_column = "Semiconductor Manufacturing Construction"
    current_column = "Computer, Electronic & Electrical Manufacturing Construction"
    if current_column not in output.columns and legacy_column in output.columns:
        output[current_column] = output[legacy_column]
    if "Observation Date" not in output.columns:
        return pd.DataFrame(columns=expected)
    output["Observation Date"] = pd.to_datetime(output["Observation Date"], errors="coerce", format="mixed")
    for column in expected[1:]:
        if column not in output.columns:
            output[column] = np.nan
        output[column] = pd.to_numeric(output[column], errors="coerce")
    output = output[expected].dropna(subset=["Observation Date"]).sort_values("Observation Date", kind="stable").drop_duplicates("Observation Date", keep="last").reset_index(drop=True)
    for column in PUBLIC_SERIES.values():
        first_valid = output.loc[pd.to_numeric(output[column], errors="coerce").gt(0), "Observation Date"]
        if not first_valid.empty:
            output.loc[output["Observation Date"] < first_valid.min(), column] = np.nan
    return output


def _persist_construction_bundle(frame: pd.DataFrame) -> None:
    if not repository_writes_enabled():
        return
    columns = ["Observation Date", "Data Center Construction", "Private Nonresidential Construction"]
    clean = _normalize_construction_history(frame)
    if clean.empty or not set(columns).issubset(clean.columns):
        return
    infrastructure = clean.copy(); infrastructure["Observation Date"] = infrastructure["Observation Date"].dt.date.astype(str)
    macro = clean[columns].dropna(subset=["Observation Date", "Data Center Construction"]).copy(); macro["Observation Date"] = macro["Observation Date"].dt.date.astype(str)
    infrastructure_bytes = infrastructure.to_csv(index=False).encode("utf-8")
    macro_bytes = macro.to_csv(index=False).encode("utf-8")
    payloads = {CONSTRUCTION_HISTORY_PATH: infrastructure_bytes, DATA_CENTER_CONSTRUCTION_HISTORY_PATH: macro_bytes}
    if INFRASTRUCTURE_SOURCE_MANIFEST_PATH.exists():
        manifest = pd.read_csv(INFRASTRUCTURE_SOURCE_MANIFEST_PATH)
        mask = manifest["source_id"].astype(str).eq("census-vip-construction")
        if mask.any():
            for column in ("derived_artifacts", "derived_sha256", "coverage_period", "retrieval_date"):
                if column not in manifest.columns:
                    manifest[column] = ""
            manifest.loc[mask, "derived_artifacts"] = "data/infrastructure_construction_history.csv"
            manifest.loc[mask, "derived_sha256"] = sha256(infrastructure_bytes).hexdigest()
            dates = pd.to_datetime(clean["Observation Date"], errors="coerce").dropna()
            if not dates.empty:
                manifest.loc[mask, "coverage_period"] = f"{dates.min().date().isoformat()} through {dates.max().date().isoformat()}"
            manifest.loc[mask, "retrieval_date"] = date.today().isoformat()
            payloads[INFRASTRUCTURE_SOURCE_MANIFEST_PATH] = manifest.to_csv(index=False).encode("utf-8")
    atomic_write_bundle(payloads, transaction_key=CONSTRUCTION_HISTORY_PATH)


def _load_local_construction_history() -> pd.DataFrame:
    if not CONSTRUCTION_HISTORY_PATH.exists() or not CONSTRUCTION_HISTORY_PATH.stat().st_size:
        return _normalize_construction_history(None)
    try:
        return _normalize_construction_history(pd.read_csv(CONSTRUCTION_HISTORY_PATH))
    except Exception as exc:
        debug_print(f"Infrastructure construction history load failed -> {exc}")
        return _normalize_construction_history(None)


def _series_summary(history: pd.DataFrame, column: str, *, denominator: str | None = None) -> dict:
    if history.empty or column not in history.columns:
        return {"value": np.nan, "date": None, "yoy_growth": np.nan, "share": np.nan, "history": pd.DataFrame(columns=["Date", "Value"])}
    clean = history[["Observation Date", column] + ([denominator] if denominator and denominator in history.columns else [])].copy()
    clean[column] = pd.to_numeric(clean[column], errors="coerce")
    clean = clean.dropna(subset=["Observation Date", column]).sort_values("Observation Date")
    if clean.empty:
        return {"value": np.nan, "date": None, "yoy_growth": np.nan, "share": np.nan, "history": pd.DataFrame(columns=["Date", "Value"])}
    latest = clean.iloc[-1]; latest_date = pd.Timestamp(latest["Observation Date"]); target = latest_date - pd.DateOffset(years=1)
    prior = clean.loc[clean["Observation Date"] <= target]
    yoy = np.nan
    if not prior.empty:
        prior_row = prior.iloc[-1]; prior_value = pd.to_numeric(prior_row[column], errors="coerce"); day_gap = (latest_date - pd.Timestamp(prior_row["Observation Date"])).days
        if pd.notna(prior_value) and prior_value > 0 and 330 <= day_gap <= 400:
            yoy = float(latest[column]) / float(prior_value) - 1.0
    share = np.nan
    if denominator and denominator in clean.columns:
        denominator_value = pd.to_numeric(latest.get(denominator), errors="coerce")
        if pd.notna(denominator_value) and denominator_value > 0:
            share = float(latest[column]) / float(denominator_value)
    return {"value": float(latest[column]), "date": latest_date.date().isoformat(), "yoy_growth": yoy, "share": share, "history": clean[["Observation Date", column]].rename(columns={"Observation Date": "Date", column: "Value"}).reset_index(drop=True)}


def parse_data_center_geojson(payload: dict) -> pd.DataFrame:
    rows = []
    for feature in (payload or {}).get("features", []):
        geometry = (feature or {}).get("geometry") or {}; coordinates = geometry.get("coordinates") or []
        if geometry.get("type") != "Point" or len(coordinates) < 2:
            continue
        properties = (feature or {}).get("properties") or {}
        lon = pd.to_numeric(coordinates[0], errors="coerce"); lat = pd.to_numeric(coordinates[1], errors="coerce")
        if pd.isna(lat) or pd.isna(lon):
            continue
        rows.append({"State": str(properties.get("state_abb") or "").strip(), "County": str(properties.get("county") or "").strip(), "Operator": str(properties.get("operator") or "").strip(), "Facility": str(properties.get("name") or "").strip(), "Square Feet": pd.to_numeric(properties.get("sqft"), errors="coerce"), "Latitude": float(lat), "Longitude": float(lon), "Type": str(properties.get("type") or "point").strip()})
    output = pd.DataFrame(rows)
    if output.empty:
        return pd.DataFrame(columns=["State", "County", "Operator", "Facility", "Square Feet", "Latitude", "Longitude", "Type"])
    return output.drop_duplicates(subset=["Latitude", "Longitude", "Facility"], keep="last").reset_index(drop=True)


def _persist_locations(frame: pd.DataFrame) -> None:
    if repository_writes_enabled() and isinstance(frame, pd.DataFrame) and not frame.empty:
        atomic_write_csv(frame, DATA_CENTER_LOCATIONS_PATH)


def _load_local_locations() -> pd.DataFrame:
    if not DATA_CENTER_LOCATIONS_PATH.exists() or not DATA_CENTER_LOCATIONS_PATH.stat().st_size:
        return parse_data_center_geojson({})
    try:
        frame = pd.read_csv(DATA_CENTER_LOCATIONS_PATH)
    except Exception as exc:
        debug_print(f"Data-center map history load failed -> {exc}")
        return parse_data_center_geojson({})
    required = {"State", "County", "Operator", "Facility", "Latitude", "Longitude"}
    if not required.issubset(frame.columns):
        return parse_data_center_geojson({})
    for column in ["Latitude", "Longitude", "Square Feet"]:
        if column not in frame.columns:
            frame[column] = np.nan
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "Type" not in frame.columns:
        frame["Type"] = "point"
    return frame.dropna(subset=["Latitude", "Longitude"]).reset_index(drop=True)


def _load_live_construction() -> pd.DataFrame:
    private_response = requests.get(CENSUS_PRIVATE_SA_URL, timeout=30); private_response.raise_for_status()
    public_response = requests.get(CENSUS_PUBLIC_SA_URL, timeout=30); public_response.raise_for_status()
    return _normalize_construction_history(parse_private_infrastructure_workbook(private_response.content).merge(parse_public_infrastructure_workbook(public_response.content), on="Observation Date", how="outer"))


def _load_live_locations() -> pd.DataFrame:
    response = requests.get(DATA_CENTER_MAP_URL, timeout=45); response.raise_for_status()
    try:
        payload = response.json()
    except Exception:
        payload = json.loads(response.text)
    return parse_data_center_geojson(payload)


@st.cache_data(ttl=86400)
def load_infrastructure_data(
    refresh_token: int = 0,
    force_construction_refresh: bool = False,
    force_data_center_refresh: bool = False,
    force_compute_refresh: bool = False,
    allow_construction_live: bool = False,
    allow_data_center_live: bool = False,
    allow_compute_live: bool = False,
) -> dict:
    construction_requested = bool(force_construction_refresh); data_center_requested = bool(force_data_center_refresh); compute_requested = bool(force_compute_refresh)
    construction_refresh = bool(construction_requested and allow_construction_live); data_center_refresh = bool(data_center_requested and allow_data_center_live and repository_writes_enabled()); compute_refresh = bool(compute_requested and allow_compute_live)
    refresh_errors: dict[str, str] = {}; refreshed_datasets: list[str] = []

    construction = _load_local_construction_history(); construction_source = "Census Retained History"
    if construction_refresh:
        try:
            refreshed = _load_live_construction()
            if not refreshed.empty:
                construction = refreshed; _persist_construction_bundle(construction); construction_source = "Census Live Refresh"; refreshed_datasets.append("construction")
        except Exception as exc:
            debug_print(f"Infrastructure construction refresh failed -> {exc}"); refresh_errors["construction"] = f"{type(exc).__name__}: {exc}"

    map_source = "Universal Data Center Registry: IM3, FracTracker, Gigawatt Map, and curated primary evidence"
    map_refreshed = False
    fractracker_report = {"source_mode": "retained_registry", "error": ""}
    gigawatt_report = {"source_mode": "retained_registry", "error": ""}

    # The published derived registry is authoritative in retained mode. Raw-source
    # freshness is evaluated only during an explicitly authorized Data Centers
    # refresh; a retained read must never rebuild or repair repository state.
    if data_center_refresh:
        registry_payload = None
    else:
        registry_payload = load_retained_universal_data_center_registry(require_current=False)
        if registry_payload is None:
            raise RuntimeError(
                "Retained Universal Data Center Registry is unavailable or internally invalid; "
                "run an explicit Data Centers refresh instead of repairing it during retained read mode."
            )

    if registry_payload is None:
        locations = _load_local_locations()
        try:
            refreshed_locations = _load_live_locations()
            if not refreshed_locations.empty:
                locations = refreshed_locations
                _persist_locations(locations)
                map_refreshed = True
                refreshed_datasets.append("im3_locations")
        except Exception as exc:
            debug_print(f"Data-center map refresh failed -> {exc}")
            refresh_errors["im3_locations"] = f"{type(exc).__name__}: {exc}"

        fractracker, fractracker_report = load_fractracker_data_center_observations(
            force_refresh=data_center_requested,
            allow_live=allow_data_center_live,
            return_report=True,
        )
        if fractracker_report.get("source_mode") == "live_refresh":
            refreshed_datasets.append("fractracker")
        if fractracker_report.get("error"):
            refresh_errors["fractracker"] = str(fractracker_report["error"])
        gigawatt_report = refresh_gigawatt()
        if gigawatt_report.get("source_mode") == "live_refresh":
            refreshed_datasets.append("gigawatt")
        if gigawatt_report.get("error"):
            refresh_errors["gigawatt"] = str(gigawatt_report["error"])
        gigawatt = load_gigawatt_data_center_observations(verified_only=False)
        registry_payload = build_universal_data_center_registry(
            locations,
            fractracker_observations=fractracker,
            gigawatt_observations=gigawatt,
        )
        persist_universal_data_center_registry(registry_payload)

    campuses = registry_payload["campuses"]
    observations = registry_payload["observations"]
    registry_summary = dict(registry_payload["summary"])
    source_names = observations.get("Source", pd.Series("", index=observations.index)).fillna("").astype(str)
    source_classes = observations.get("Source Class", pd.Series("", index=observations.index)).fillna("").astype(str)
    fractracker_record_count = int(source_names.str.contains("FracTracker", case=False, regex=False).sum())
    gigawatt_mask = source_names.eq("Gigawatt Map retained export")
    retained_gigawatt_count = int(gigawatt_mask.sum())
    gigawatt_verified_count = int((gigawatt_mask & source_classes.eq("Secondary project inventory")).sum())

    compute_manufacturing = load_compute_manufacturing_data(force_refresh=compute_requested, refresh_token=refresh_token if compute_refresh else 0, allow_live=allow_compute_live)
    compute_report = dict(compute_manufacturing.get("load_report", {}) or {})
    if compute_refresh:
        refreshed_datasets.extend(f"compute_{name}" for name in compute_report.get("refreshed_datasets", []))
        for name, message in (compute_report.get("errors", {}) or {}).items():
            refresh_errors[f"compute_{name}"] = str(message)
    data_center_inventory = load_data_center_inventory()
    identity_decisions = load_data_center_identity_decisions()

    series = {
        "Data Center Construction": _series_summary(construction, "Data Center Construction", denominator="Private Nonresidential Construction"),
        "Computer, Electronic & Electrical Manufacturing Construction": _series_summary(construction, "Computer, Electronic & Electrical Manufacturing Construction", denominator="Private Manufacturing Construction"),
        "Electric Power Construction": _series_summary(construction, "Electric Power Construction", denominator="Private Nonresidential Construction"),
        "Communication Construction": _series_summary(construction, "Communication Construction", denominator="Private Nonresidential Construction"),
        "Public Highway and Street Construction": _series_summary(construction, "Public Highway and Street Construction"),
        "Public Transportation Construction": _series_summary(construction, "Public Transportation Construction"),
        "Public Water Supply Construction": _series_summary(construction, "Public Water Supply Construction"),
        "Public Sewage and Waste Disposal Construction": _series_summary(construction, "Public Sewage and Waste Disposal Construction"),
    }
    for payload in series.values():
        payload["source"] = construction_source
    attribution = infrastructure_attribution(construction)
    requested_count = int(construction_refresh) + int(compute_refresh) + (3 if data_center_refresh else 0)
    refresh_source_mode = "retained" if requested_count == 0 else "live_refresh" if len(refreshed_datasets) >= requested_count and not refresh_errors else "partial_refresh" if refreshed_datasets else "retained_fallback"

    return {
        "source_mode": refresh_source_mode,
        "construction_source": construction_source,
        "refresh_report": {
            "source_mode": refresh_source_mode,
            "construction_requested": construction_requested, "construction_authorized": bool(allow_construction_live), "construction_executed": construction_refresh,
            "data_center_requested": data_center_requested, "data_center_authorized": bool(allow_data_center_live), "data_center_executed": data_center_refresh,
            "compute_requested": compute_requested, "compute_authorized": bool(allow_compute_live), "compute_executed": compute_refresh,
            "map_refreshed": map_refreshed, "compute_source_mode": compute_manufacturing.get("source_mode"), "refreshed_datasets": refreshed_datasets,
            "errors": refresh_errors, "fractracker": fractracker_report, "gigawatt": gigawatt_report,
            "registry_retained": bool(registry_payload.get("retained", False)),
            "registry_source_fingerprint": str(registry_payload.get("source_fingerprint") or ""),
        },
        "map_source": map_source,
        "construction_history": construction,
        "data_center_registry": campuses,
        "data_center_entities": registry_payload["entities"],
        "data_center_observations": registry_payload["observations"],
        "data_center_membership": registry_payload["membership"],
        "data_center_unresolved_observations": registry_payload["unresolved_observations"],
        "data_center_registry_summary": registry_summary,
        "data_center_identity_decisions": identity_decisions,
        "compute_manufacturing": compute_manufacturing,
        "data_center_inventory": data_center_inventory,
        "infrastructure_attribution": attribution,
        "infrastructure_source_manifest": compute_manufacturing.get("source_manifest"),
        "infrastructure_field_dictionary": compute_manufacturing.get("field_dictionary"),
        "data_center_campus_count": int(len(campuses)),
        "data_center_observation_count": int(len(registry_payload["observations"])),
        "data_center_facility_count": int(registry_summary.get("facility_entities", 0) or 0),
        "data_center_building_count": int(registry_summary.get("building_entities", 0) or 0),
        "fractracker_record_count": fractracker_record_count,
        "retained_gigawatt_count": retained_gigawatt_count,
        "gigawatt_verified_count": gigawatt_verified_count,
        "state_count": int(campuses["State"].replace("", np.nan).nunique()) if not campuses.empty else 0,
        "series": series,
    }
