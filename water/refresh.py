from __future__ import annotations

from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
import pandas as pd
import requests

from config.deployment import repository_writes_enabled
from helpers.build_water_ledger import build as rebuild_water_ledger
from water.eia_thermoelectric import PARSER_VERSION, active_eia_summary, source_id

ROOT = Path(__file__).resolve().parents[1]
WATER_PAGE_URL = "https://www.eia.gov/electricity/data/water/"
RAW_EIA_DIR = ROOT / "data/water/raw/eia"
DERIVED = ROOT / "data/water/derived"
MANIFEST = ROOT / "data/water/source_manifest.csv"


def _latest_summary_url(html: str) -> tuple[int, str]:
    soup = BeautifulSoup(html, "html.parser")
    candidates = {}
    for anchor in soup.find_all("a", href=True):
        url = urljoin(WATER_PAGE_URL, anchor["href"])
        parts = urlsplit(url)
        match = re.search(r"/Cooling_Boiler_Generator_Data_Summary_(\d{4})\.xlsx$", parts.path, re.I)
        if not match or parts.scheme != "https" or parts.netloc not in {"www.eia.gov", "eia.gov"} or not parts.path.startswith("/electricity/data/water/"):
            continue
        year = int(match.group(1))
        candidates.setdefault(year, set()).add(url)
    if not candidates:
        raise ValueError("EIA water page exposed no official summary workbook link")
    year = max(candidates)
    links = candidates[year]
    if len(links) != 1:
        raise ValueError("EIA exposed conflicting latest annual summary links")
    return year, next(iter(links))


def refresh_water_sources(*, timeout: int = 90) -> dict:
    if not repository_writes_enabled():
        return {"source_mode": "read_only", "error": "Water refresh is available only in developer mode."}
    prior_year = None
    try:
        path = DERIVED / "water_national_summary.json"
        retained = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        prior = active_eia_summary(retained)
        prior_year = int(prior["year"]) if prior else None
        page = requests.get(WATER_PAGE_URL, timeout=30, headers={"User-Agent": "ai-macro-water-refresh/2.0"})
        page.raise_for_status()
        year, workbook_url = _latest_summary_url(page.text)
        if prior_year is not None and year < prior_year:
            raise ValueError("EIA source index is older than the retained annual release")
        if year > date.today().year:
            raise ValueError("EIA source index identifies a future reporting year")
        response = requests.get(workbook_url, timeout=timeout, headers={"User-Agent": "ai-macro-water-refresh/2.0"})
        response.raise_for_status()
        body = response.content
        digest = sha256(body).hexdigest()
        raw_path = RAW_EIA_DIR / f"Cooling_Boiler_Generator_Data_Summary_{year}.xlsx"
        if prior_year == year and "eia_thermoelectric" in retained and raw_path.exists() and sha256(raw_path.read_bytes()).hexdigest() == digest and MANIFEST.exists():
            manifest = pd.read_csv(MANIFEST, dtype=str).fillna("")
            matching = manifest.loc[manifest["source_id"].eq(source_id(year)) & manifest["raw_sha256"].eq(digest) & manifest["parser_version"].eq(PARSER_VERSION) & manifest["ingestion_status"].eq("active")]
            required = ("water_observations.csv.gz", f"eia_{year}_thermoelectric_plant_summary.csv.gz", f"eia_{year}_thermoelectric_group_summary.csv")
            if len(matching) == 1 and all((DERIVED / name).is_file() and (DERIVED / name).stat().st_size for name in required):
                return {"source_mode": "live_refresh", "status": "unchanged", "year": year, "workbook_url": workbook_url, "raw_rows": prior["records"], "observation_rows": retained["observation_rows"], "error": None}
        summary = rebuild_water_ledger(quiet=True, workbook=body, expected_year=year, workbook_url=workbook_url, eia_retrieval_date=date.today().isoformat())
        return {"source_mode": "live_refresh", "status": "updated", "year": year, "workbook_url": workbook_url,
                "raw_rows": summary["eia_thermoelectric"]["records"], "observation_rows": summary["observation_rows"], "error": None}
    except Exception as exc:
        return {"source_mode": "retained_fallback", "year": prior_year, "error": f"{type(exc).__name__}: {exc}"}
