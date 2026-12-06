from __future__ import annotations

from datetime import date
from io import BytesIO
from math import isfinite
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pandas as pd

from config.deployment import PROJECT_ROOT, repository_writes_enabled
from config.market_clock import market_date
from helpers.atomic_io import atomic_write_csv, synchronized_path
from loaders.free_api_transport import SourceError, request_bytes, safe_error

VALUATION_CONTEXT_PATH = PROJECT_ROOT / "data" / "market_valuation_context.csv"
SHILLER_PAGE = "https://shillerdata.com/"
SHILLER_SOURCE = "Robert Shiller · monthly CAPE"
SHILLER_DOWNLOAD_HOSTS = {"shillerdata.com", "www.shillerdata.com", "img1.wsimg.com"}


def load_market_valuation_context(path: str | Path | None = None) -> dict:
    target = Path(path) if path else VALUATION_CONTEXT_PATH
    if not target.exists() or target.stat().st_size == 0:
        return {}
    frame = pd.read_csv(target)
    if frame.empty:
        return {}
    row = frame.iloc[-1]
    observed = pd.to_datetime(row.get("As Of Date"), errors="coerce")
    return {
        "cape": pd.to_numeric(row.get("Value"), errors="coerce"),
        "as_of_date": observed.date().isoformat() if pd.notna(observed) else None,
        "historical_peak": pd.to_numeric(row.get("Historical Peak"), errors="coerce"),
        "historical_peak_date": row.get("Historical Peak Date"),
        "historical_mean": pd.to_numeric(row.get("Historical Mean"), errors="coerce"),
        "historical_median": pd.to_numeric(row.get("Historical Median"), errors="coerce"),
        "source": row.get("Source"),
        "source_url": row.get("Source URL"),
        "notes": row.get("Notes"),
    }


def _shiller_workbook_url(page: bytes) -> str:
    from lxml import html

    for href in html.fromstring(page).xpath("//a/@href"):
        url = urljoin(SHILLER_PAGE, href)
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.hostname in SHILLER_DOWNLOAD_HOSTS
                and parsed.path.rsplit("/", 1)[-1].lower() in {"ie_data.xls", "ie_data.xlsx"}):
            return url
    raise SourceError("Shiller CAPE: workbook link missing from publisher page")


def _published_cape(workbook: bytes, as_of: date) -> dict:
    engine = "openpyxl" if workbook.startswith(b"PK") else "xlrd"
    raw = pd.read_excel(BytesIO(workbook), sheet_name="Data", header=None, engine=engine)
    for index, row in raw.head(25).iterrows():
        columns = {str(value).strip().casefold(): column for column, value in row.items()}
        # The line above the table can say "Date" in the fractional-date column.
        if str(row.iloc[0]).strip().casefold() == "date" and "cape" in columns:
            break
    else:
        raise SourceError("Shiller CAPE: workbook is missing the Date or CAPE column")

    dates = pd.to_numeric(raw.loc[index + 1:, 0], errors="coerce")
    values = pd.to_numeric(raw.loc[index + 1:, columns["cape"]], errors="coerce")
    readings = {}
    for encoded, value in zip(dates, values):
        if not isfinite(encoded) or not isfinite(value) or not 0 < value < 100:
            continue
        year = int(encoded)
        month = round((encoded - year) * 100)
        if not 1881 <= year <= as_of.year or not 1 <= month <= 12:
            continue
        period = date(year, month, 1)
        if period > as_of:
            continue
        if period in readings:
            raise SourceError("Shiller CAPE: duplicate months in workbook")
        readings[period] = value
    if len(readings) < 1200:
        raise SourceError("Shiller CAPE: workbook has fewer than 100 years of published readings")

    series = pd.Series(readings).sort_index()
    return {
        "Metric": "Shiller CAPE",
        "Value": float(series.iloc[-1]),
        "As Of Date": series.index[-1].isoformat(),
        "Historical Peak": float(series.max()),
        "Historical Peak Date": series.idxmax().isoformat(),
        "Historical Mean": round(float(series.mean()), 2),
        "Historical Median": round(float(series.median()), 2),
        "Source": SHILLER_SOURCE,
        "Source URL": SHILLER_PAGE,
        "Notes": "Standard CAPE as published in Robert Shiller's monthly workbook.",
    }


def refresh_market_valuation_context(*, path: str | Path | None = None, as_of: date | None = None) -> dict:
    """Update the retained tile on an authorized market refresh."""
    if not repository_writes_enabled():
        return {"source_mode": "retained"}
    target = Path(path) if path else VALUATION_CONTEXT_PATH
    today = as_of or market_date()
    retained_date = ""
    try:
        retained = load_market_valuation_context(target)
        retained_date = str(retained.get("as_of_date") or "")
        if retained.get("source") == SHILLER_SOURCE and retained_date == today.replace(day=1).isoformat():
            return {"source_mode": "retained_current", "as_of_date": retained_date}

        page = request_bytes("Shiller CAPE", SHILLER_PAGE, timeout=10, attempts=1, limit=1_000_000)
        url = _shiller_workbook_url(page)
        workbook = request_bytes("Shiller CAPE", url, timeout=10, attempts=1, limit=8_000_000)
        row = _published_cape(workbook, today)
        with synchronized_path(target):
            retained = load_market_valuation_context(target)
            retained_date = str(retained.get("as_of_date") or "")
            if retained_date > row["As Of Date"]:
                raise SourceError("Shiller CAPE: workbook is older than the retained reading")
            if (retained_date == row["As Of Date"] and retained.get("source") == SHILLER_SOURCE
                    and retained.get("cape") == row["Value"]):
                return {"source_mode": "retained_current", "as_of_date": retained_date}
            atomic_write_csv(pd.DataFrame([row]), target, lock=False)
        return {"source_mode": "live_refresh", "as_of_date": row["As Of Date"], "value": row["Value"]}
    except Exception as exc:
        return {"source_mode": "retained_fallback" if retained_date else "unavailable",
                "as_of_date": retained_date, "error": safe_error(exc)}
