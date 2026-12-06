"""Retained and selectively refreshable U.S. connectivity evidence.

Connectivity is a first-class physical domain.  The public contract combines
submarine systems and landing markets, IXPs and interconnection facilities,
public middle-mile expansion, and campus-proximity screening.  It deliberately
does not infer proprietary fiber routes, contracted capacity, traffic, latency,
or route diversity that the cited sources do not disclose.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
import os
import re

import numpy as np
import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup

from config.debug_config import debug_print
from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_csv, atomic_write_bundle
from loaders.provider_credentials import require_provider_key

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data" / "connectivity"
IXP_PATH = DATA_DIR / "ixp_snapshot.csv"
NATIONAL_PATH = DATA_DIR / "national_summary.csv"
GATEWAY_PATH = DATA_DIR / "gateway_ledger.csv"  # legacy compatibility
CABLE_SYSTEM_PATH = DATA_DIR / "submarine_cable_systems.csv"
LANDING_MARKET_PATH = DATA_DIR / "cable_landing_markets.csv"
INTERCONNECTION_MARKET_PATH = DATA_DIR / "interconnection_market_summary.csv"
FACILITY_PATH = DATA_DIR / "interconnection_facilities.csv"
FACILITY_SUMMARY_PATH = DATA_DIR / "interconnection_facility_summary.csv"
MIDDLE_MILE_AWARDS_PATH = DATA_DIR / "middle_mile_awards.csv"
MIDDLE_MILE_SUMMARY_PATH = DATA_DIR / "middle_mile_summary.csv"
MANIFEST_PATH = DATA_DIR / "source_manifest.csv"

PULSE_API = "https://pulse-api.internetsociety.org"
PULSE_URL = "https://pulse.internetsociety.org/en/ixp-tracker/country/US/"
TELEGEOGRAPHY_URL = "https://www.submarinecablemap.com/country/united-states"
TELEGEOGRAPHY_API = "https://www.submarinecablemap.com/api/v3"
PEERINGDB_FACILITY_URL = "https://www.peeringdb.com/api/fac"
NTIA_MIDDLE_MILE_URL = "https://broadbandusa.ntia.gov/news/latest-news/constructing-digital-landscape-highlights-ntias-middle-mile-program"

CONNECTIVITY_PHASE = "Full public-evidence transport layer"
REQUIRED_NATIONAL_FIELDS = (
    "Active IXPs",
    "Combined Reported Members",
    "Population Centers With IXP",
    "Population Centers Over 300k",
    "Domestic Network Coverage Percent",
    "Locally Cached Top Sites Percent",
    "Active Domestic Networks",
    "Internet Resilience Score",
)

_CITY_STATE = {
    "Phoenix":"AZ","Albuquerque":"NM","Atlanta":"GA","Chicago":"IL","Dallas":"TX","Fremont":"CA","Kansas":"KS",
    "Los Angeles":"CA","Miami":"FL","New York":"NY","Baltimore":"MD","Boston":"MA","Mount Pleasant":"MI","Bend":"OR",
    "NewYork":"NY","Cleveland":"OH","Columbus":"OH","Denver":"CO","Washington DC":"DC","Orlando":"FL",
    "Silicon Valley":"CA","Ashburn":"VA","Honolulu":"HI","Des Moines":"IA","Detroit":"MI","Palo Alto":"CA",
    "San Jose":"CA","Seattle":"WA","Kansas City":"MO","Amarillo":"TX","Houston":"TX","Fargo":"ND","Austin":"TX",
    "St. Louis":"MO","Saint Louis":"MO","Washington":"DC","Grand Rapids":"MI","Salt Lake City":"UT",
    "North Kansas City":"MO","Boise":"ID","Indianapolis":"IN","Oklahoma City":"OK","Las Vegas":"NV",
    "Jacksonville":"FL","Northern Virginia":"VA","El Paso":"TX","McAllen":"TX","Madison":"WI","San Francisco":"CA",
    "Charlotte":"NC","Minneapolis":"MN","Montgomery":"AL","Nashville":"TN","Reston":"VA","Philadelphia":"PA",
    "Northern California":"CA","Norfolk":"VA","Richmond":"VA","Sacramento":"CA","Akron":"OH","Omaha":"NE",
    "Paducah":"KY","Pittsburgh":"PA","Davenport":"IA","San Antonio":"TX","Medford":"OR","Saint George":"UT",
    "Spokane":"WA","Springfield":"MO","Reno":"NV","Tampa":"FL","Milwaukee":"WI","Tucson":"AZ","Charleston":"WV",
    "Eugene":"OR",
}


def _load_csv(path: Path) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except Exception as exc:
        debug_print(f"Connectivity retained load failed {path.name} -> {exc}")
        return pd.DataFrame()


def _finite(value) -> bool:
    numeric = pd.to_numeric(value, errors="coerce")
    return bool(pd.notna(numeric) and np.isfinite(float(numeric)))


def _infer_state(name: str, location: str) -> tuple[str, str]:
    name = str(name or "")
    location = str(location or "")
    if name.startswith("Amateur IX"):
        return "OR", "inferred_from_exchange_identity"
    if (
        name.startswith("Amateur Radio") or "US-West" in name or
        name.startswith("CoreSite - Any2East") or name.startswith("CoreSite - Any2West") or
        name.startswith("Pacific Wave") or name.startswith("Lightboard - American") or
        name.startswith("Lightboard - Vermont") or "West Coast" in location or
        "New York/New Jersey" in location
    ):
        return "MULTI", "multi_state_exchange"
    if name.startswith("Community IX - Northern Virginia") or name.startswith("DE-CIX Richmond") or "NoVA" in name or "Northern Virginia" in location:
        return "VA", "exchange_identity"
    if name.startswith("Northern New England"):
        return "ME", "exchange_identity"
    if name.startswith("Northwest Access"):
        return "OR", "exchange_identity"
    if name.startswith("Ninja-IX Auburn"):
        return "UNKNOWN", "ambiguous_location"
    if "Fremont / Neuheim" in location:
        return "CA", "primary_us_location"
    explicit_names = {"Massachusetts":"MA","Florida":"FL","Ohio":"OH","Indiana":"IN"}
    for token, state in explicit_names.items():
        if token in location:
            return state, "source_location"
    for state in ["AK","AL","AR","AZ","CA","CO","CT","DC","DE","FL","GA","HI","IA","ID","IL","IN","KS","KY","LA","MA","MD","ME","MI","MN","MO","MS","MT","NC","ND","NE","NH","NJ","NM","NV","NY","OH","OK","OR","PA","PR","RI","SC","SD","TN","TX","UT","VA","VT","WA","WI","WV","WY","GU","VI"]:
        if re.search(rf"(?:,|\s){state}(?:$|\s)", location):
            return state, "source_location"
    first = location.replace(" and ", ",").split(",")[0].strip()
    state = _CITY_STATE.get(first, "UNKNOWN")
    return state, "city_crosswalk" if state != "UNKNOWN" else "unresolved"


def _normalize_ixps(frame: pd.DataFrame) -> pd.DataFrame:
    columns = ["IXP Name","Location","State","State Assignment","Physical Locations","Reported Members","Observation Date","Source","Source URL","Evidence Class","Evidence Grade","Boundary"]
    if frame is None or frame.empty:
        return pd.DataFrame(columns=columns)
    output = frame.copy().rename(columns={"Physical locations":"Physical Locations", "Number of members":"Reported Members"})
    for column in columns:
        if column not in output.columns:
            output[column] = np.nan
    output["IXP Name"] = output["IXP Name"].fillna("").astype(str).str.strip()
    output["Location"] = output["Location"].fillna("").astype(str).str.strip()
    output["State"] = output["State"].astype("string")
    output["State Assignment"] = output["State Assignment"].astype("string")
    output["Physical Locations"] = pd.to_numeric(output["Physical Locations"], errors="coerce").fillna(0).astype(int)
    output["Reported Members"] = pd.to_numeric(output["Reported Members"], errors="coerce").fillna(0).astype(int)
    missing_state = output["State"].isna() | output["State"].str.strip().eq("")
    if missing_state.any():
        inferred = output.loc[missing_state].apply(lambda row: _infer_state(row["IXP Name"], row["Location"]), axis=1)
        output.loc[missing_state, "State"] = [item[0] for item in inferred]
        output.loc[missing_state, "State Assignment"] = [item[1] for item in inferred]
    output["Observation Date"] = pd.to_datetime(output["Observation Date"], errors="coerce", format="mixed").dt.date.astype("string")
    output["Source"] = output["Source"].fillna("Internet Society Pulse / PeeringDB")
    output["Source URL"] = output["Source URL"].fillna(PULSE_URL)
    output["Evidence Class"] = output["Evidence Class"].fillna("operator_self_reported_registry")
    output["Evidence Grade"] = output["Evidence Grade"].fillna("B")
    output["Boundary"] = output["Boundary"].fillna("Active IXPs listing at least 3 members; memberships are not unique networks.")
    return output.loc[output["IXP Name"].ne(""), columns].drop_duplicates("IXP Name", keep="last").sort_values(["State","Reported Members","IXP Name"], ascending=[True,False,True], kind="stable").reset_index(drop=True)


def _pulse_data(endpoint: str, token: str, params: dict) -> list[dict]:
    # Only send a token to the official API, never to the public website.
    # Do not include exception text from authenticated requests in diagnostics.
    try:
        response = requests.get(
            PULSE_API + endpoint, params=params, timeout=40, allow_redirects=False,
            headers={"Accept": "application/json", "Authorization": "Bearer " + token,
                     "User-Agent": "ai-macro-connectivity/1.4"},
        )
        if response.status_code != 200:
            raise ValueError(f"Pulse API {endpoint} HTTP {response.status_code}")
        payload = response.json()
    except requests.RequestException as exc:
        raise RuntimeError(f"Pulse API {endpoint}: {type(exc).__name__}") from None
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("Pulse API "):
            raise
        raise ValueError(f"Pulse API {endpoint} returned invalid JSON") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data or any(not isinstance(row, dict) for row in data):
        raise ValueError(f"Pulse API {endpoint} returned no valid records")
    return data


def _pulse_count(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value) or value < 0 or value != int(value):
        raise ValueError(f"Pulse invalid count: {field}")
    return int(value)


def _pulse_percent(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"Pulse invalid fractional rate: {field}")
    # Preserve the precision of the published country page (whole percent).
    return int(np.floor(value * 100 + 0.5))


def _pulse_latest(rows: list[dict], keys) -> dict:
    ordered = sorted(rows, key=keys)
    last = ordered[-1]
    if any(row != last for row in ordered[:-1] if keys(row) == keys(last)):
        raise ValueError("Pulse has conflicting records for its latest period")
    return last


def _pulse_period(row: dict) -> pd.Timestamp:
    value = pd.Timestamp(row["date"])
    if pd.isna(value) or value.day != 1 or value.tzinfo is not None:
        raise ValueError("Pulse country record has an invalid monthly date")
    return value


def _pulse_country_and_exchanges(country_rows: list[dict], info_rows: list[dict], *, retrieved: str) -> tuple[pd.DataFrame, dict]:
    if any(row.get("country_code") != "US" for row in country_rows):
        raise ValueError("Pulse country statistics contain a different jurisdiction")
    country = _pulse_latest(country_rows, _pulse_period)
    period = _pulse_period(country)
    if period > pd.Timestamp(retrieved):
        raise ValueError("Pulse country record is dated in the future")
    headline_count = _pulse_count(country["number_of_ixps"], "number_of_ixps")
    headline_members = _pulse_count(country["asn_members"], "asn_members")
    asns = set()
    ids, names = set(), set()
    records = []
    for row in info_rows:
        if row.get("country_code") != "US" or type(row.get("active")) is not bool:
            raise ValueError("Pulse exchange record has invalid jurisdiction or activity status")
        if not row["active"]:
            continue
        members = row.get("members")
        if not isinstance(members, list):
            raise ValueError("Pulse exchange has no structured member list")
        member_asns = [_pulse_count(member["asn"]["number"], "ASN") for member in members]
        if not all(member_asns) or len(set(member_asns)) != len(member_asns):
            raise ValueError("Pulse exchange member ASNs are invalid or duplicated")
        # Publisher's IXP country population is active exchanges with at least 3 members.
        if len(member_asns) < 3:
            continue
        identifier = _pulse_count(row["isoc_id"], "isoc_id")
        name, city = row.get("name"), row.get("city")
        if not identifier or not isinstance(name, str) or not name.strip() or not isinstance(city, str) or not city.strip():
            raise ValueError("Pulse exchange is missing its identity or location")
        if identifier in ids or name.strip() in names:
            raise ValueError("Pulse exchange ID or display name is duplicated")
        ids.add(identifier); names.add(name.strip()); asns.update(member_asns)
        records.append({"IXP Name": name, "Location": city,
                        "Physical Locations": _pulse_count(row["physical_locations"], "physical_locations"),
                        "Reported Members": len(member_asns), "Observation Date": retrieved,
                        "Source": "Internet Society Pulse / PeeringDB", "Source URL": PULSE_API + "/ixp/info?country=US"})
    if not records or len(records) != headline_count or len(asns) != headline_members:
        raise ValueError("Pulse country totals do not reconcile to exchange identities and distinct member ASNs")
    national = {
        "Observation Date": retrieved, "Source Period": period.strftime("%B %Y"),
        "Active IXPs": headline_count, "Combined Reported Members": headline_members,
        "Active Domestic Networks": _pulse_count(country["number_of_active_asns"], "number_of_active_asns"),
        "Domestic Network Coverage Percent": _pulse_percent(country["domestic_network_coverage"], "domestic_network_coverage"),
        "Source": "Internet Society Pulse / PeeringDB", "Source URL": PULSE_API + "/ixp/country?country=US",
        "Evidence Grade": "B",
        "Boundary": "National members are distinct member ASNs; exchange and market memberships are summed exchange listings. Source Period is the publisher month.",
    }
    for field in ("Active IXPs", "Combined Reported Members", "Active Domestic Networks", "Domestic Network Coverage Percent"):
        national[f"{field} Source Period"] = period.strftime("%B %Y")
    return _normalize_ixps(pd.DataFrame(records)), national


def _pulse_page_fields(html: str) -> dict:
    """Only the three country-page metrics absent from the documented API."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    def number(pattern: str, *, percent: bool = False):
        matches = {float(m.group(1).replace(",", "")) for m in re.finditer(pattern, text, flags=re.I)}
        if len(matches) != 1:
            return np.nan
        value = matches.pop()
        return value if value >= 0 and (not percent or value <= 100) else np.nan
    period = re.search(r"combined total of\s*[\d,]+\s*members\s+as of\s+([A-Za-z]+\s+20\d{2})", text, re.I)
    row = {
        "Source Period": period.group(1) if period else "",
        "Population Centers With IXP": number(r"IXPs are present in\s+([\d,]+)\s+of"),
        "Population Centers Over 300k": number(r"present in\s+[\d,]+\s+of the\s+([\d,]+)\s+population centers"),
        "Locally Cached Top Sites Percent": number(r"([\d.]+)\s*%\s+of the 1000 most-visited websites", percent=True),
    }
    if not (_finite(row["Population Centers With IXP"]) and _finite(row["Population Centers Over 300k"]) and
            row["Population Centers With IXP"] <= row["Population Centers Over 300k"]):
        row["Population Centers With IXP"] = row["Population Centers Over 300k"] = np.nan
    return row


def _pulse_resilience(rows: list[dict]) -> tuple[int, str]:
    if any(row.get("country") != "US" for row in rows):
        raise ValueError("Pulse resilience statistics contain a different jurisdiction")
    def period(row):
        year, quarter = _pulse_count(row["year"], "year"), _pulse_count(row["quarter"], "quarter")
        if year < 2000 or quarter not in (1, 2, 3, 4):
            raise ValueError("Pulse invalid resilience quarter")
        return year, quarter
    last = _pulse_latest(rows, period)
    year, quarter = period(last)
    return _pulse_percent(last["value"], "resilience"), f"{year} Q{quarter}"


def _parse_pulse_pages() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Structured primary acquisition; one public page for non-API observations."""
    token = os.getenv("PULSE_API_TOKEN", "").strip()
    if not token:
        raise ValueError("PULSE_API_TOKEN is not configured; retained Pulse observations preserved")
    today = pd.Timestamp.utcnow().date().isoformat()
    start = (pd.Timestamp(today) - pd.Timedelta(days=90)).date().isoformat()
    country = _pulse_data("/ixp/country", token, {"country": "US", "start_date": start})
    info = _pulse_data("/ixp/info", token, {"country": "US"})
    ixps, national = _pulse_country_and_exchanges(country, info, retrieved=today)
    issues = []
    try:
        value, period = _pulse_resilience(_pulse_data("/resilience", token, {"country": "US"}))
        national["Internet Resilience Score"] = value
        national["Internet Resilience Score Source Period"] = period
        national["Internet Resilience Score Source URL"] = PULSE_API + "/resilience?country=US"
    except Exception as exc:
        issues.append(f"Resilience: {type(exc).__name__}: {exc}")
    try:
        response = requests.get(PULSE_URL, timeout=30, headers={"User-Agent": "ai-macro-connectivity/1.4"})
        response.raise_for_status()
        page = _pulse_page_fields(response.text)
        if page["Source Period"] != national["Source Period"]:
            raise ValueError("Pulse country page and API report different monthly vintages")
        for field in ("Population Centers With IXP", "Population Centers Over 300k", "Locally Cached Top Sites Percent"):
            if _finite(page[field]):
                national[field] = page[field]
                national[f"{field} Source URL"] = PULSE_URL
                national[f"{field} Source Period"] = page["Source Period"]
            else:
                issues.append(f"Country page missing {field}")
    except Exception as exc:
        issues.append(f"Country page: {type(exc).__name__}: {exc}")
    output = pd.DataFrame([national])
    output.attrs["acquisition_issues"] = issues
    return ixps, output


def _date_text(value):
    parsed = pd.to_datetime(value, errors="coerce")
    return parsed.date().isoformat() if pd.notna(parsed) else None


def _merge_national_refresh(refreshed: pd.DataFrame, retained: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Preserve the date and source of each field, not merely the merged row."""
    refreshed_row = refreshed.iloc[-1].to_dict() if isinstance(refreshed, pd.DataFrame) and not refreshed.empty else {}
    retained_row = retained.iloc[-1].to_dict() if isinstance(retained, pd.DataFrame) and not retained.empty else {}
    merged = dict(retained_row)
    for key in ("Source", "Source URL", "Evidence Grade", "Boundary"):
        if key in refreshed_row:
            merged[key] = refreshed_row[key]
    live_fields, fallback_fields, missing_fields = [], [], []
    field_dates = {}
    for field in REQUIRED_NATIONAL_FIELDS:
        live_value, retained_value = refreshed_row.get(field), retained_row.get(field)
        if _finite(live_value):
            merged[field] = float(pd.to_numeric(live_value, errors="coerce"))
            live_fields.append(field)
            origin = refreshed_row
            mode = "live_refresh"
        elif _finite(retained_value):
            merged[field] = float(pd.to_numeric(retained_value, errors="coerce"))
            fallback_fields.append(field)
            origin = retained_row
            mode = "retained_fallback"
        else:
            merged[field] = np.nan
            missing_fields.append(field)
            origin = {}
            mode = "unavailable"
        date_key = f"{field} Observation Date"
        url_key = f"{field} Source URL"
        # Never upgrade a previously stored per-field unknown date to a row date.
        if mode == "retained_fallback" and date_key not in origin:
            # The legacy row date may already have been advanced by a mixed
            # refresh. Preserve it for audit, not as verified field freshness.
            merged.setdefault("Legacy Retained Row Date", _date_text(origin.get("Observation Date")))
            field_dates[field] = None
        else:
            field_dates[field] = _date_text(origin.get(date_key, origin.get("Observation Date")))
        merged[date_key] = field_dates[field]
        merged[url_key] = origin.get(url_key, origin.get("Source URL"))
        merged[f"{field} Source Mode"] = mode
        period_key = f"{field} Source Period"
        merged[period_key] = origin.get(period_key, origin.get("Source Period")) if mode == "live_refresh" else origin.get(period_key)
    # Publisher month applies to the IXP headline. Do not relabel a mixed row.
    merged["Source Period"] = refreshed_row.get("Source Period") if not fallback_fields and not missing_fields else None
    valid_fields = live_fields + fallback_fields
    known = [field_dates[field] for field in valid_fields if field_dates[field]]
    # A scalar date remains compatible with existing readers and is conservative
    # when the row is mixed. Unknown observation dates remain unknown.
    merged["Observation Date"] = min(known) if known and len(known) == len(valid_fields) else None
    merged["Retrieved"] = _date_text(refreshed_row.get("Observation Date"))
    report = {"required_fields":list(REQUIRED_NATIONAL_FIELDS),"live_fields":live_fields,"retained_fields":fallback_fields,"missing_fields":missing_fields,"complete":not fallback_fields and not missing_fields,"field_observation_dates":field_dates}
    return pd.DataFrame([merged]), report


def _json_get(url):
    response = requests.get(url, timeout=35, headers={"User-Agent":"ai-macro-connectivity/1.3", "Accept":"application/json"})
    response.raise_for_status()
    return response.json()


def _country_cables(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("cables"), list):
        raise ValueError("TeleGeography country document missing cables array")
    if str(payload.get("id", "united-states")).casefold() != "united-states":
        raise ValueError("TeleGeography country identity mismatch")
    if payload.get("name") and str(payload["name"]).casefold() != "united states":
        raise ValueError("TeleGeography country name mismatch")
    cables = {}
    for entry in payload["cables"]:
        if not isinstance(entry, dict):
            raise ValueError("TeleGeography invalid cable record")
        sid = str(entry.get("id") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", sid) or not name:
            raise ValueError("TeleGeography missing cable identity")
        if sid in cables:
            raise ValueError(f"TeleGeography duplicate cable ID {sid}")
        cables[sid] = entry
    if len(cables) < 80:
        raise ValueError(f"TeleGeography catalog refresh returned only {len(cables)} candidate systems")
    return cables


def _rfs_year(value):
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        matches = re.findall(r"\b(?:19|20)\d{2}\b", str(value))
        if len(set(matches)) == 1:
            return int(matches[0])
    return None


def _parse_telegeography_catalog() -> pd.DataFrame:
    # Country-level map metadata only. No raw geometry or paid capacity data.
    # The public map's JSON routes are not a documented stable API contract.
    # TELEGEOGRAPHY_MAP_API_BASE may point to an authorized licensed endpoint
    # with the same schema if required by the publisher's terms.
    base = os.getenv("TELEGEOGRAPHY_MAP_API_BASE", TELEGEOGRAPHY_API).rstrip("/")
    if not base.startswith("https://"):
        raise ValueError("TeleGeography API base must use HTTPS")
    country_url = f"{base}/country/united-states.json"
    cables = _country_cables(_json_get(country_url))
    today = pd.Timestamp.utcnow().date().isoformat()
    year = pd.Timestamp.utcnow().year

    def detail(item):
        sid, entry = item
        url = f"{base}/cable/{sid}.json"
        data = _json_get(url)
        if not isinstance(data, dict) or data.get("id") != sid or not str(data.get("name") or "").strip():
            raise ValueError(f"TeleGeography detail identity mismatch for {sid}")
        if str(data["name"]).strip() != str(entry["name"]).strip():
            raise ValueError(f"TeleGeography cable name mismatch for {sid}")
        landing = data.get("landing_points")
        if not isinstance(landing, list) or not landing:
            raise ValueError(f"TeleGeography missing landing points for {sid}")
        # Country list establishes membership; the detail must independently
        # show a U.S. landing (including U.S. territories in publisher labels).
        us_names = {"united states", "united states of america", "us", "usa", "puerto rico", "guam", "american samoa", "u.s. virgin islands", "us virgin islands", "united states virgin islands", "northern mariana islands", "virgin islands (u.s.)", "virgin islands, u.s.", "u.s. minor outlying islands"}
        def us_landing(point):
            if not isinstance(point, dict):
                return False
            country = str(point.get("country") or point.get("country_name") or "").strip().casefold()
            name = str(point.get("name") or "").strip().casefold()
            return country in us_names or any(name.endswith(", " + value) for value in us_names)
        if not any(us_landing(point) for point in landing):
            raise ValueError(f"TeleGeography country membership could not be corroborated for {sid}")
        detail_rfs = _rfs_year(data.get("rfs_year")) or _rfs_year(data.get("rfs"))
        country_rfs = _rfs_year(entry.get("rfs_year")) or _rfs_year(entry.get("rfs"))
        if detail_rfs is not None and country_rfs is not None and detail_rfs != country_rfs:
            raise ValueError(f"TeleGeography conflicting RFS years for {sid}")
        rfs = detail_rfs if detail_rfs is not None else country_rfs
        raw_rfs = data.get("rfs")
        if rfs is None and raw_rfs and str(raw_rfs).strip().casefold() not in {"tbd", "unknown", "n/a", "not available", "to be determined"}:
            raise ValueError(f"TeleGeography unrecognized RFS date for {sid}: {raw_rfs!r}")
        planned = data.get("is_planned") if isinstance(data.get("is_planned"), bool) else entry.get("is_planned")
        status = ("Planned" if planned is True or (rfs is not None and rfs > year)
                  else "Current-year / planned or entering service" if rfs == year
                  else "Listed with historical RFS year" if rfs is not None
                  else "Listed without retained RFS year")
        return {"Cable System":str(data["name"]).strip(),"Retained RFS Year":rfs,"Temporal Status":status,
                "Catalog Scope":"U.S.-connected catalog entry; may be international, territorial, domestic, or regional",
                "Observation Date":today,"Source":"TeleGeography Submarine Cable Map","Source URL":url,
                "Evidence Grade":"B","Boundary":"Catalog presence is not FCC license status, activated capacity, traffic, or route ownership.",
                "Cable ID":sid,"Country Catalog URL":country_url,"Retrieved":today}

    # Reject an incomplete candidate instead of publishing a truncated catalog.
    # Keep request concurrency bounded; any transport/schema failure retains the
    # entire previous catalog through the loader's existing failure path.
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(detail, cables.items()))
    output = pd.DataFrame(rows)
    if output["Cable ID"].duplicated().any() or output["Cable System"].duplicated().any():
        raise ValueError("TeleGeography ambiguous duplicate system identity")
    return output.sort_values(["Temporal Status","Retained RFS Year","Cable System"], na_position="last", kind="stable").reset_index(drop=True)


def _fetch_peeringdb_facilities() -> pd.DataFrame:
    key = require_provider_key("PEERINGDB_API_KEY")
    records: list[dict] = []
    seen = set()
    skip, limit = 0, 250
    reported_total = None
    # Stop only at an explicit terminal page. A safety bound is an error,
    # never evidence of a complete registry.
    for _ in range(400):
        try:
            response = requests.get(PEERINGDB_FACILITY_URL,
                params={"country":"US", "limit":limit, "skip":skip, "depth":0},
                timeout=35, headers={"User-Agent":"ai-macro-connectivity/1.3",
                                    "Authorization":f"Api-Key {key}"})
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(f"PeeringDB acquisition failed ({type(exc).__name__})") from None
        batch = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(batch, list) or payload.get("error"):
            raise ValueError("PeeringDB invalid page")
        meta = payload.get("meta") or {}
        pagination = meta.get("pagination") or {}
        total = pagination.get("count", pagination.get("total"))
        if total is not None:
            total = int(total)
            if reported_total is not None and total != reported_total:
                raise ValueError("PeeringDB registry changed during pagination")
            reported_total = total
        for row in batch:
            identity = row.get("id")
            if identity is None or identity in seen or row.get("country") != "US" or not row.get("name"):
                raise ValueError("PeeringDB invalid or duplicate US facility identity")
            seen.add(identity)
        records.extend(batch)
        skip += len(batch)
        if reported_total is not None:
            if skip > reported_total:
                raise ValueError("PeeringDB count mismatch")
            if skip == reported_total:
                break
            if not batch:
                raise ValueError("PeeringDB ended before reported count")
        elif len(batch) < limit:
            if pagination.get("next"):
                if not batch:
                    raise ValueError("PeeringDB empty nonterminal page")
            else:
                break
    else:
        raise ValueError("PeeringDB pagination safety bound exceeded")
    if len(records) < 250:
        raise ValueError(f"PeeringDB facility refresh returned only {len(records)} U.S. rows")
    frame = pd.DataFrame(records)
    out = pd.DataFrame({
        "Facility ID": frame.get("id"),
        "Facility": frame.get("name"),
        "Organization": frame.get("org_name"),
        "City": frame.get("city"),
        "State": frame.get("state"),
        "Postal Code": frame.get("zipcode"),
        "Latitude": pd.to_numeric(frame.get("latitude"), errors="coerce"),
        "Longitude": pd.to_numeric(frame.get("longitude"), errors="coerce"),
        "Networks Present": pd.to_numeric(frame.get("net_count"), errors="coerce"),
        "Updated": frame.get("updated"),
    })
    out["Observation Date"] = pd.Timestamp.utcnow().date().isoformat()
    out["Source"] = "PeeringDB API"
    out["Source URL"] = "https://www.peeringdb.com/apidocs/"
    out["Evidence Grade"] = "B"
    out["Boundary"] = "Operator-maintained facility registry; presence and network counts are self-reported and not a regulatory census."
    return out.dropna(subset=["Facility"]).drop_duplicates("Facility ID", keep="last").reset_index(drop=True)


def _published_development_by_state(campuses: pd.DataFrame) -> pd.DataFrame:
    if campuses is None or not isinstance(campuses, pd.DataFrame) or campuses.empty:
        return pd.DataFrame(columns=["State","Published Development MW","Published Campuses"])
    frame = campuses.copy()
    status = frame.get("Status", pd.Series("", index=frame.index)).fillna("").astype(str).str.casefold()
    allowed = {"proposed","planned","announced","approved / permitted / under construction","approved","permitted","under construction","expanding"}
    capacity_column = next((column for column in ["Published Capacity Estimate MW","Published Capacity MW","Capacity MW"] if column in frame.columns), None)
    if capacity_column is None or "State" not in frame.columns:
        return pd.DataFrame(columns=["State","Published Development MW","Published Campuses"])
    frame["Published Development MW"] = pd.to_numeric(frame[capacity_column], errors="coerce")
    frame = frame.loc[status.isin(allowed) & frame["Published Development MW"].gt(0)].copy()
    frame["State"] = frame["State"].fillna("").astype(str).str.strip().str.upper()
    return frame.groupby("State", as_index=False).agg(**{"Published Development MW":("Published Development MW","sum"),"Published Campuses":("Campus ID","nunique")})


def _state_summary(ixps: pd.DataFrame, landing_markets: pd.DataFrame, middle_mile_awards: pd.DataFrame, campuses: pd.DataFrame, facilities: pd.DataFrame | None = None) -> pd.DataFrame:
    valid = ixps.loc[~ixps["State"].isin(["","MULTI","UNKNOWN"])].copy() if not ixps.empty else ixps
    if valid.empty:
        state = pd.DataFrame(columns=["State","IXPs","Reported Memberships","Physical Locations"])
    else:
        state = valid.groupby("State", as_index=False).agg(IXPs=("IXP Name","nunique"), **{"Reported Memberships":("Reported Members","sum"),"Physical Locations":("Physical Locations","sum")})
    if isinstance(landing_markets, pd.DataFrame) and not landing_markets.empty:
        landing = landing_markets.rename(columns={"State / Territory":"State"}).groupby("State", as_index=False).agg(**{"Landing Markets":("Landing Market","nunique")})
        state = state.merge(landing, on="State", how="outer")
    if isinstance(middle_mile_awards, pd.DataFrame) and not middle_mile_awards.empty:
        awards = middle_mile_awards.rename(columns={"State / Territory":"State"}).copy()
        awards["Federal Award"] = pd.to_numeric(awards.get("Federal Award"), errors="coerce")
        awards["Disclosed Route Miles"] = pd.to_numeric(awards.get("Disclosed Route Miles"), errors="coerce")
        award_state = awards.groupby("State", as_index=False).agg(**{"Middle-Mile Awards":("Award Recipient","size"),"Federal Middle-Mile Award USD":("Federal Award","sum"),"Disclosed Award Miles":("Disclosed Route Miles",lambda values: values.sum(min_count=1))})
        state = state.merge(award_state, on="State", how="outer")
    if isinstance(facilities, pd.DataFrame) and not facilities.empty and "State" in facilities.columns:
        fac = facilities.groupby("State", as_index=False).agg(**{"PeeringDB Facilities":("Facility ID","nunique"),"Facility Networks Present":("Networks Present",lambda values: pd.to_numeric(values, errors="coerce").sum(min_count=1))})
        state = state.merge(fac, on="State", how="outer")
    state = state.merge(_published_development_by_state(campuses), on="State", how="outer")
    integer_columns = ["IXPs","Reported Memberships","Physical Locations","Landing Markets","Middle-Mile Awards","Published Campuses","PeeringDB Facilities"]
    for column in integer_columns:
        if column not in state.columns:
            state[column] = 0
        state[column] = pd.to_numeric(state[column], errors="coerce").fillna(0).astype(int)
    for column in ["Federal Middle-Mile Award USD","Disclosed Award Miles","Facility Networks Present","Published Development MW"]:
        if column not in state.columns:
            state[column] = np.nan
        state[column] = pd.to_numeric(state[column], errors="coerce")
    state["MW per reported membership"] = state["Published Development MW"] / state["Reported Memberships"].replace(0, np.nan)
    state["Connectivity Presence"] = np.select([state["Reported Memberships"].ge(250),state["Reported Memberships"].ge(75),state["Reported Memberships"].gt(0)],["Deep","Established","Present"],default="Limited public evidence")
    capacity = state["Published Development MW"].fillna(0)
    memberships = state["Reported Memberships"].fillna(0)
    state["Capacity-Connectivity Flag"] = np.select([capacity.ge(5000) & memberships.lt(75),capacity.ge(1000) & memberships.lt(75),capacity.gt(0) & memberships.eq(0)],["High-capacity mismatch","Review mismatch","No reported IXP memberships"],default="No mismatch flag")
    state["Mismatch Priority"] = np.log1p(capacity.clip(lower=0)) / np.log1p(memberships.clip(lower=0) + 2)
    return state.sort_values(["Reported Memberships","IXPs"], ascending=False, kind="stable").reset_index(drop=True)


def _haversine_miles(lat1, lon1, lat2, lon2) -> float:
    values = [pd.to_numeric(value, errors="coerce") for value in [lat1, lon1, lat2, lon2]]
    if any(pd.isna(value) for value in values):
        return np.nan
    lat1, lon1, lat2, lon2 = map(radians, map(float, values))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 3958.8 * 2 * asin(sqrt(a))


def _coordinate_array(frame: pd.DataFrame, column: str) -> np.ndarray:
    if column not in frame:
        return np.full(len(frame), np.nan)
    return pd.to_numeric(frame[column], errors="coerce").to_numpy(dtype=float, na_value=np.nan)


def _nearest_markets(origins: pd.DataFrame, frame: pd.DataFrame, name_column: str):
    """Nearest public facilities in bounded vectorized batches, in input order."""
    names = [""] * len(origins)
    miles = np.full(len(origins), np.nan)
    if not isinstance(frame, pd.DataFrame) or frame.empty or not {"Latitude", "Longitude", name_column}.issubset(frame.columns):
        return names, miles
    lat, lon = (_coordinate_array(origins, c) for c in ("Latitude", "Longitude"))
    target_lat, target_lon = (_coordinate_array(frame, c) for c in ("Latitude", "Longitude"))
    valid = np.isfinite(target_lat) & np.isfinite(target_lon)
    if not valid.any():
        return names, miles
    target_names = frame[name_column].to_numpy()[valid]
    target_lat, target_lon = target_lat[valid], target_lon[valid]
    tlat, tlon = np.radians(target_lat), np.radians(target_lon)
    tcos = np.cos(tlat)
    positions = np.flatnonzero(np.isfinite(lat) & np.isfinite(lon))
    # Bound pairwise temporary arrays even if the provider inventory expands.
    batch_size = max(1, min(128, 262144 // len(tlat)))
    for start in range(0, len(positions), batch_size):
        pos = positions[start:start + batch_size]
        olat, olon = np.radians(lat[pos])[:, None], np.radians(lon[pos])[:, None]
        a = np.sin((tlat - olat) / 2) ** 2 + np.cos(olat) * tcos * np.sin((tlon - olon) / 2) ** 2
        a = np.clip(a, 0.0, 1.0)
        best = np.argmin(a, axis=1)
        for i, origin in enumerate(pos):
            # Re-evaluate near ties using the original scalar formula and
            # input order, so rounding cannot change a facility identity.
            candidates = np.flatnonzero(np.isclose(a[i], a[i, best[i]], rtol=1e-12, atol=1e-15))
            if len(candidates) > 1:
                distances = [_haversine_miles(lat[origin], lon[origin], target_lat[j], target_lon[j]) for j in candidates]
                selected = int(np.argmin(distances))
                index = candidates[selected]
                distance = distances[selected]
            else:
                index = best[i]
                distance = _haversine_miles(lat[origin], lon[origin], target_lat[index], target_lon[index])
            names[origin] = str(target_names[index])
            miles[origin] = distance
    return names, miles


def _nearest_market(lat, lon, frame: pd.DataFrame, name_column: str) -> tuple[str, float]:
    names, miles = _nearest_markets(pd.DataFrame({"Latitude": [lat], "Longitude": [lon]}), frame, name_column)
    return names[0], float(miles[0])


def _campus_connectivity_snapshot(campuses: pd.DataFrame, state_summary: pd.DataFrame, landing_markets: pd.DataFrame, facilities: pd.DataFrame | None = None) -> pd.DataFrame:
    if isinstance(campuses, pd.DataFrame) and not campuses.empty:
        if "Campus ID" not in campuses.columns or campuses["Campus ID"].astype(str).duplicated().any():
            raise ValueError("Connectivity requires one row per Universal Data Center Registry Campus ID")
    columns = ["Campus ID","Campus Name","Operator","City","State","Status","Published Capacity Estimate MW","Reported State IXP Memberships","State IXPs","Landing Markets","Middle-Mile Awards","Nearest Selected Landing Market","Miles to Selected Landing Market","Nearest PeeringDB Facility","Miles to PeeringDB Facility","Connectivity Presence","Capacity-Connectivity Flag","Screening Boundary"]
    if not isinstance(campuses, pd.DataFrame) or campuses.empty or not isinstance(state_summary, pd.DataFrame):
        return pd.DataFrame(columns=columns)
    frame = campuses.copy()
    capacity_column = next((column for column in ["Published Capacity Estimate MW","Published Capacity MW","Capacity MW"] if column in frame.columns), None)
    if capacity_column is None or "State" not in frame.columns:
        return pd.DataFrame(columns=columns)
    status = frame.get("Status", pd.Series("", index=frame.index)).fillna("").astype(str).str.casefold()
    allowed = {"proposed","planned","announced","approved / permitted / under construction","approved","permitted","under construction","expanding"}
    frame = frame.loc[status.isin(allowed)].copy()
    frame["Published Capacity Estimate MW"] = pd.to_numeric(frame[capacity_column], errors="coerce")
    frame = frame.loc[frame["Published Capacity Estimate MW"].gt(0)].copy()
    frame["State"] = frame["State"].fillna("").astype(str).str.strip().str.upper()
    join_columns = ["State","Reported Memberships","IXPs","Landing Markets","Middle-Mile Awards","Connectivity Presence","Capacity-Connectivity Flag"]
    join = state_summary[[column for column in join_columns if column in state_summary.columns]].copy()
    frame = frame.merge(join, on="State", how="left")
    frame = frame.rename(columns={"Reported Memberships":"Reported State IXP Memberships","IXPs":"State IXPs"})
    nearest_landing, nearest_landing_miles = _nearest_markets(frame, landing_markets, "Landing Market")
    nearest_facility, nearest_facility_miles = _nearest_markets(frame, facilities, "Facility")
    frame["Nearest Selected Landing Market"] = nearest_landing
    frame["Miles to Selected Landing Market"] = nearest_landing_miles
    frame["Nearest PeeringDB Facility"] = nearest_facility
    frame["Miles to PeeringDB Facility"] = nearest_facility_miles
    for column in ["Campus Name","Operator","City","Status"]:
        if column not in frame.columns:
            frame[column] = ""
    frame["Screening Boundary"] = "Proximity and state-level public evidence only; no direct campus route, latency, capacity, or path-diversity claim."
    for column in columns:
        if column not in frame.columns:
            frame[column] = np.nan
    return frame[columns].sort_values(["Capacity-Connectivity Flag","Published Capacity Estimate MW"], ascending=[True,False], kind="stable").reset_index(drop=True)


def _augment_national(national: pd.DataFrame, cables: pd.DataFrame, landing_markets: pd.DataFrame, ixp_markets: pd.DataFrame, facilities: pd.DataFrame, facility_summary: pd.DataFrame, middle_summary: pd.DataFrame) -> dict:
    row = national.iloc[-1].to_dict() if isinstance(national, pd.DataFrame) and not national.empty else {}
    row["U.S.-Connected Cable Catalog Entries"] = int(len(cables))
    if isinstance(cables, pd.DataFrame) and not cables.empty:
        row["Future / Current-Year Cable Entries"] = int(cables.get("Temporal Status", pd.Series(dtype=str)).astype(str).isin(["Planned","Current-year / planned or entering service"]).sum())
    row["Selected Landing Markets"] = int(len(landing_markets))
    row["Interconnection Markets"] = int(len(ixp_markets))
    if isinstance(facilities, pd.DataFrame) and not facilities.empty:
        row["PeeringDB Facilities"] = int(facilities.get("Facility ID", pd.Series(dtype=str)).nunique())
    elif isinstance(facility_summary, pd.DataFrame) and not facility_summary.empty:
        row["PeeringDB Facility Coverage Floor"] = _finite(facility_summary.iloc[-1].get("Public Search Result Floor")) and int(float(facility_summary.iloc[-1].get("Public Search Result Floor"))) or 0
    if isinstance(middle_summary, pd.DataFrame) and not middle_summary.empty:
        mm = middle_summary.iloc[-1]
        award_records = pd.to_numeric(mm.get("Award Records"), errors="coerce")
        reached = pd.to_numeric(mm.get("States and Territories Reached"), errors="coerce")
        row["Middle-Mile Award Records"] = int(award_records) if pd.notna(award_records) else 0
        row["Middle-Mile States and Territories"] = int(reached) if pd.notna(reached) else 0
        row["Middle-Mile Federal Awards USD"] = _finite(mm.get("Federal Awards USD")) and float(mm.get("Federal Awards USD")) or np.nan
        row["Middle-Mile New Fiber Miles"] = _finite(mm.get("New Fiber Miles")) and float(mm.get("New Fiber Miles")) or np.nan
    return row


def _build_ixp_markets(ixps: pd.DataFrame) -> pd.DataFrame:
    markets = ixps.groupby(["Location","State"], as_index=False).agg(IXPs=("IXP Name","nunique"), **{"Reported Memberships":("Reported Members","sum"),"IXP Physical Location References":("Physical Locations","sum"),"Observation Date":("Observation Date","min")}).rename(columns={"Location":"Interconnection Market"})
    markets["Source"] = "Internet Society Pulse / PeeringDB"
    markets["Source URL"] = PULSE_URL
    markets["Evidence Grade"] = "B"
    markets["Boundary"] = "Memberships are not unique networks. Physical-location references are summed IXP listings and may repeat the same facility across exchanges."
    return markets.sort_values(["Reported Memberships","Interconnection Market"], ascending=[False,True], kind="stable").reset_index(drop=True)


@st.cache_data(ttl=86400)
def load_connectivity_data(campuses: pd.DataFrame | None = None, *, force_refresh: bool = False, refresh_token: int = 0, allow_live: bool = False) -> dict:
    del refresh_token
    live_refresh = bool(force_refresh and allow_live and repository_writes_enabled())
    ixps = _normalize_ixps(_load_csv(IXP_PATH))
    retained_national = _load_csv(NATIONAL_PATH)
    national = retained_national.copy()
    cable_systems = _load_csv(CABLE_SYSTEM_PATH)
    landing_markets = _load_csv(LANDING_MARKET_PATH)
    ixp_markets = _load_csv(INTERCONNECTION_MARKET_PATH)
    facility_summary = _load_csv(FACILITY_SUMMARY_PATH)
    facilities = _load_csv(FACILITY_PATH)
    middle_awards = _load_csv(MIDDLE_MILE_AWARDS_PATH)
    retained_middle_summary = _load_csv(MIDDLE_MILE_SUMMARY_PATH)
    middle_summary = retained_middle_summary.copy()

    layer_reports = {
        "ixp": {"source_mode":"retained","error":""},
        "cable_catalog": {"source_mode":"retained","error":""},
        "interconnection_facilities": {"source_mode":"retained" if not facilities.empty else "retained_summary","error":""},
        "middle_mile": {"source_mode":"retained","error":""},
    }
    # Report the actual retained coverage until a live candidate is accepted.
    _, national_validation = _merge_national_refresh(pd.DataFrame(), retained_national)

    if live_refresh:
        try:
            refreshed_ixps, refreshed_national = _parse_pulse_pages()
            candidate_national, national_validation = _merge_national_refresh(refreshed_national, retained_national)
            if national_validation["missing_fields"]:
                raise ValueError("Missing required national fields: " + ", ".join(national_validation["missing_fields"]))
            candidate_markets = _build_ixp_markets(refreshed_ixps)
            if repository_writes_enabled():
                manifest = _load_csv(MANIFEST_PATH)
                payloads = {IXP_PATH: refreshed_ixps.to_csv(index=False).encode("utf-8"),
                                     NATIONAL_PATH: candidate_national.to_csv(index=False).encode("utf-8"),
                                     INTERCONNECTION_MARKET_PATH: candidate_markets.to_csv(index=False).encode("utf-8")}
                if not manifest.empty and {"Dataset", "Refresh Method", "Source URL", "Retrieved"}.issubset(manifest.columns):
                    for dataset, method, url in (
                        ("IXP snapshot", "Pulse JSON API", PULSE_API + "/ixp/info?country=US"),
                        ("National connectivity summary", "Pulse JSON API + country-page-only fields", PULSE_API + "/ixp/country?country=US"),
                        ("Interconnection market summary", "Derived from Pulse API exchange records", PULSE_API + "/ixp/info?country=US"),
                    ):
                        mask = manifest["Dataset"].eq(dataset)
                        manifest.loc[mask, ["Refresh Method", "Source URL", "Retrieved"]] = [method, url, pd.Timestamp.utcnow().date().isoformat()]
                    payloads[MANIFEST_PATH] = manifest.to_csv(index=False).encode("utf-8")
                atomic_write_bundle(payloads, transaction_key=NATIONAL_PATH)
            ixps, national, ixp_markets = refreshed_ixps, candidate_national, candidate_markets
            layer_reports["ixp"]["source_mode"] = "live_refresh" if national_validation["complete"] else "partial_refresh"
            if not national_validation["complete"]:
                layer_reports["ixp"]["error"] = "; ".join(["Retained national fields: " + ", ".join(national_validation["retained_fields"]), *refreshed_national.attrs.get("acquisition_issues", [])])
        except Exception as exc:
            layer_reports["ixp"] = {"source_mode":"retained_fallback","error":f"{type(exc).__name__}: {exc}"}
            national = retained_national.copy()
            # A rejected candidate (including a failed persistence step) must
            # not leave its live-field validation attached to retained data.
            _, national_validation = _merge_national_refresh(pd.DataFrame(), retained_national)
            debug_print(f"Connectivity IXP refresh failed -> {exc}")

        try:
            refreshed_cables = _parse_telegeography_catalog()
            if not cable_systems.empty and len(refreshed_cables) < len(cable_systems) * 0.8:
                raise ValueError(f"TeleGeography candidate has {len(refreshed_cables)} rows versus {len(cable_systems)} retained; coverage drop held for review")
            if repository_writes_enabled():
                atomic_write_csv(refreshed_cables, CABLE_SYSTEM_PATH)
            cable_systems = refreshed_cables
            layer_reports["cable_catalog"]["source_mode"] = "live_refresh"
        except Exception as exc:
            layer_reports["cable_catalog"] = {"source_mode":"retained_fallback","error":f"{type(exc).__name__}: {exc}"}
            debug_print(f"Connectivity cable refresh failed -> {exc}")

        try:
            candidate = _fetch_peeringdb_facilities()
            if not facilities.empty and len(candidate) < len(facilities) * .8:
                raise ValueError("PeeringDB facility coverage dropped by more than 20%")
            if repository_writes_enabled():
                manifest = _load_csv(MANIFEST_PATH)
                payloads = {FACILITY_PATH: candidate.to_csv(index=False).encode("utf-8")}
                if not manifest.empty and {"Dataset", "File", "Source", "Source URL", "Refresh Method", "Coverage", "Boundary", "Retrieved"}.issubset(manifest):
                    mask = manifest["Dataset"].eq("Interconnection facility coverage")
                    if mask.any():
                        manifest.loc[mask, ["File", "Source URL", "Refresh Method", "Coverage", "Boundary", "Retrieved"]] = [FACILITY_PATH.name, PEERINGDB_FACILITY_URL, "Authenticated JSON API pagination", "Unique US facility IDs", "Operator-maintained registry; facility and network counts are self-reported.", str(candidate["Observation Date"].iloc[0])]
                        payloads[MANIFEST_PATH] = manifest.to_csv(index=False).encode("utf-8")
                atomic_write_bundle(payloads, transaction_key=FACILITY_PATH)
            facilities = candidate
            layer_reports["interconnection_facilities"]["source_mode"] = "live_refresh"
        except Exception as exc:
            layer_reports["interconnection_facilities"] = {"source_mode":"retained_fallback" if not facilities.empty else "retained_summary","error":f"{type(exc).__name__}: {exc}"}
            debug_print(f"Connectivity facility refresh failed -> {exc}")

        # The 2023 award announcement is a historical program observation,
        # not a live deployment feed. Preserve its original retained date.
        if middle_summary.empty or not all(_finite(middle_summary.iloc[-1].get(field)) for field in ("Federal Awards USD", "New Fiber Miles")):
            layer_reports["middle_mile"] = {"source_mode": "unavailable", "error": "Retained NTIA 2023 award summary unavailable"}
        else:
            layer_reports["middle_mile"] = {"source_mode": "retained_fixed_source", "error": ""}

    live_layers = sum(report.get("source_mode") == "live_refresh" for report in layer_reports.values())
    retained_fixed_layers = sum(report.get("source_mode") == "retained_fixed_source" for report in layer_reports.values())
    fallback_layers = sum(report.get("source_mode") in {"retained_fallback", "retained_summary", "unavailable"} for report in layer_reports.values())
    partial_layers = sum(report.get("source_mode") == "partial_refresh" for report in layer_reports.values())
    source_mode = "retained" if not live_refresh else "live_refresh" if live_layers + retained_fixed_layers == len(layer_reports) and live_layers else "partial_refresh" if live_layers or partial_layers else "retained_fallback"

    campus_frame = campuses if isinstance(campuses, pd.DataFrame) else pd.DataFrame()
    state = _state_summary(ixps, landing_markets, middle_awards, campus_frame, facilities)
    campus_snapshot = _campus_connectivity_snapshot(campus_frame, state, landing_markets, facilities)
    national_row = _augment_national(national, cable_systems, landing_markets, ixp_markets, facilities, facility_summary, middle_summary)
    mismatch_states = int(state["Capacity-Connectivity Flag"].isin(["High-capacity mismatch","Review mismatch","No reported IXP memberships"]).sum()) if not state.empty else 0
    planned_cables = int(cable_systems.get("Temporal Status", pd.Series(dtype=str)).astype(str).eq("Planned").sum()) if not cable_systems.empty else 0
    award_miles = pd.to_numeric(middle_awards.get("Disclosed Route Miles"), errors="coerce") if not middle_awards.empty else pd.Series(dtype=float)
    return {
        "source_mode": source_mode,
        "phase": CONNECTIVITY_PHASE,
        "load_report": {
            "source_mode":source_mode,
            "requested":bool(force_refresh),
            "authorized":bool(allow_live),
            "executed":live_refresh,
            "error":"; ".join(report.get("error", "") for report in layer_reports.values() if report.get("error")),
            "errors":{name:report.get("error") for name,report in layer_reports.items() if report.get("error")},
            "layers":layer_reports,
            "ixp_rows":int(len(ixps)),
            "national_validation":national_validation,
            "live_layers":live_layers,
            "verified_fixed_layers":0,
            "retained_fixed_layers":retained_fixed_layers,
            "fallback_layers":fallback_layers,
        },
        "ixp_snapshot": ixps,
        "national_summary": national_row,
        "gateway_ledger": _load_csv(GATEWAY_PATH),
        "submarine_cable_systems": cable_systems,
        "cable_landing_markets": landing_markets,
        "interconnection_market_summary": ixp_markets,
        "interconnection_facilities": facilities,
        "interconnection_facility_summary": facility_summary,
        "middle_mile_awards": middle_awards,
        "middle_mile_summary": middle_summary.iloc[-1].to_dict() if isinstance(middle_summary, pd.DataFrame) and not middle_summary.empty else {},
        "state_summary": state,
        "campus_connectivity_snapshot": campus_snapshot,
        "source_manifest": _load_csv(MANIFEST_PATH),
        "coverage": {
            "cable_catalog_entries": int(len(cable_systems)),
            "planned_cable_entries": planned_cables,
            "selected_landing_markets": int(len(landing_markets)),
            "ixp_rows": int(len(ixps)),
            "interconnection_markets": int(len(ixp_markets)),
            "facility_rows_live": int(len(facilities)) if layer_reports["interconnection_facilities"]["source_mode"] == "live_refresh" else 0,
            "facility_rows_available": int(len(facilities)),
            "facility_search_floor": (lambda value: int(value) if pd.notna(value) else 0)(pd.to_numeric(facility_summary.iloc[-1].get("Public Search Result Floor"), errors="coerce")) if not facility_summary.empty else 0,
            "middle_mile_awards": int(len(middle_awards)),
            "middle_mile_award_miles_disclosed": float(award_miles.sum(min_count=1)) if not award_miles.empty and pd.notna(award_miles.sum(min_count=1)) else np.nan,
            "states_with_ixp_evidence": int(state["Reported Memberships"].gt(0).sum()) if not state.empty else 0,
            "mismatch_states": mismatch_states,
            "campuses_screened": int(len(campus_snapshot)),
            "campuses_with_landing_proximity": int(pd.to_numeric(campus_snapshot.get("Miles to Selected Landing Market"), errors="coerce").notna().sum()) if not campus_snapshot.empty else 0,
            "campuses_with_live_facility_proximity": int(pd.to_numeric(campus_snapshot.get("Miles to PeeringDB Facility"), errors="coerce").notna().sum()) if not campus_snapshot.empty else 0,
        },
    }
