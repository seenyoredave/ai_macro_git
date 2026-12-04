"""Live Shiller CAPE valuation pipeline (hybrid numerator).

Replaces the static, pasted value formerly kept in
data/market_valuation_context.csv with a refresh-time computation taken
directly from Robert Shiller's official dataset (``ie_data.xls`` published at
shillerdata.com, mirrored at econ.yale.edu). No scraping is involved: the file
is a plain direct download, no API key required.

Pipeline contract (fail-closed: any validation failure raises and the previous
retained row is left untouched):

  1. Download ``ie_data.xls`` from the first reachable mirror.
  2. Parse the ``Data`` sheet and *independently* recompute CAPE from the raw
     components: real price divided by the trailing 120-month average of
     CPI-deflated earnings.
  3. Cross-validate the recomputed CAPE against Shiller's published CAPE
     column over the trailing observations (tolerance ``PUBLISHED_COMPUTED_TOLERANCE``).
  4. Build the hybrid estimate: live S&P 500 close (yfinance ``^GSPC``)
     divided by the latest trailing real-earnings average. If the live quote
     is unavailable, fall back to Shiller's own most recent monthly price.
     The hybrid value is drift-guarded against the published CAPE so a
     corrupted spot quote cannot poison the retained row.
  5. Overwrite the retained ``data/market_valuation_context.csv`` atomically
     (same schema ``loaders/market_valuation_loader.py`` has always read, so
     the Market tab needs zero changes) and append an audit row to
     ``data/shiller_cape_history.csv``.

Standalone test from the project root::

    python -m loaders.shiller_loader

Wired integration: call :func:`refresh_shiller_valuation` from the finance
domain refresh path (``loaders/finance_domain_refresh.py`` ->
``refresh_finance_pe_sources``) and merge the returned report dict into the
refresh report under ``"shiller_cape"``.
"""

from __future__ import annotations

import io
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VALUATION_CONTEXT_PATH = PROJECT_ROOT / "data" / "market_valuation_context.csv"
HISTORY_PATH = PROJECT_ROOT / "data" / "shiller_cape_history.csv"

# Direct file downloads (in preference order). Override the first attempt via
# the AI_MACRO_SHILLER_URL environment variable if a mirror moves.
SHILLER_URLS = (
    "http://www.econ.yale.edu/~shiller/data/ie_data.xls",
    "https://shillerdata.com/ie_data.xls",
)
URL_OVERRIDE_ENV = "AI_MACRO_SHILLER_URL"
HTTP_TIMEOUT_SEC = 60
MIN_PAYLOAD_BYTES = 100_000

# Validation contract.
ROLLING_MONTHS = 120
MIN_MONTHLY_ROWS = 1_200          # ~100 years; guards against truncated parses
CAPE_MIN, CAPE_MAX = 0.0, 100.0
PUBLISHED_COMPUTED_TOLERANCE = 0.5
CROSS_VALIDATION_ROWS = 12
STALE_MONTHS_ERROR = 18           # error if Shiller series is older than this
HYBRID_DRIFT_MIN, HYBRID_DRIFT_MAX = 0.70, 1.45

CONTEXT_COLUMNS = (
    "Metric", "Value", "As Of Date", "Historical Peak", "Historical Peak Date",
    "Historical Mean", "Historical Median", "Source", "Source URL", "Notes",
)
HISTORY_COLUMNS = (
    "refreshed_at", "source_mode", "as_of_date", "value", "computed_cape",
    "published_cape", "spot_price", "spot_date", "series_through",
)


def refresh_shiller_valuation(force: bool = False) -> dict[str, Any]:
    """Download, validate, compute and persist the current CAPE context.

    ``force`` is accepted for refresh-call-site compatibility; every invocation
    performs a full refresh. Returns a report dict suitable for merging into
    the finance domain refresh report.
    """
    started = time.perf_counter()
    payload, url_used = _download_xls()
    series = _parse_data_sheet(payload)
    frame = _prepare_series(series)
    validation = _cross_validate(frame)
    spot, spot_date = _live_spot_with_fallback(frame)
    row, report = _build_retained_row(frame, validation, spot, spot_date, url_used)
    _persist(row, report)
    report["elapsed_sec"] = round(time.perf_counter() - started, 3)
    return report


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------

def _download_xls() -> tuple[bytes, str]:
    urls: list[str] = []
    override = os.environ.get(URL_OVERRIDE_ENV, "").strip()
    if override:
        urls.append(override)
    urls.extend(SHILLER_URLS)

    failures: list[str] = []
    for url in urls:
        try:
            request = Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ai-macro-research/1.0)"},
            )
            with urlopen(request, timeout=HTTP_TIMEOUT_SEC) as response:
                payload = response.read()
            if len(payload) >= MIN_PAYLOAD_BYTES:
                return payload, url
            failures.append(f"{url}: payload too small ({len(payload)} bytes)")
        except Exception as exc:  # noqa: BLE001 - collector reports every mirror
            failures.append(f"{url}: {type(exc).__name__}: {exc}")
    raise RuntimeError(
        "Unable to download ie_data.xls from any known mirror. Attempts:\n  "
        + "\n  ".join(failures)
    )


# --------------------------------------------------------------------------
# Parse
# --------------------------------------------------------------------------

def _read_excel(payload: bytes) -> pd.DataFrame:
    buffer = io.BytesIO(payload)
    engine = "openpyxl" if payload[:2] == b"PK" else "xlrd"
    return pd.read_excel(buffer, sheet_name="Data", header=None, engine=engine)


def _locate_columns(header_row: pd.Series, width: int) -> dict[str, int]:
    def norm(value: Any) -> str:
        text = str(value).strip().lower()
        return "".join(ch for ch in text if ch.isalnum())

    by_name: dict[str, int] = {}
    for idx, value in header_row.items():
        by_name[norm(value)] = idx

    wanted = {
        "date": ("date",),
        "price": ("spcomp", "snpcomp"),
        "earnings": ("earnings",),
        "cpi": ("cpi",),
        "cape": ("cape",),
        "real_price": ("realprice",),
    }
    resolved: dict[str, int] = {}
    for key, names in wanted.items():
        hit = next((by_name[n] for n in names if n in by_name), None)
        if hit is not None:
            resolved[key] = hit
    # Positional fallback for the canonical layout if any header is renamed.
    defaults = {"date": 0, "price": 1, "earnings": 3, "cpi": 4, "cape": 12, "real_price": 7}
    for key, default in defaults.items():
        if key not in resolved and width > default:
            resolved[key] = default
    missing = [k for k in ("date", "price", "earnings", "cpi", "cape") if k not in resolved]
    if missing:
        raise ValueError(f"ie_data.xls parse failed; missing columns: {missing}")
    return resolved


def _parse_data_sheet(payload: bytes) -> pd.DataFrame:
    raw = _read_excel(payload)
    header_idx = None
    for i in range(min(30, len(raw))):
        if str(raw.iat[i, 0]).strip().lower() == "date":
            header_idx = i
            break
    if header_idx is None:
        raise ValueError("ie_data.xls Data sheet: 'Date' header row not found")

    cols = _locate_columns(raw.iloc[header_idx], raw.shape[1])
    body = raw.iloc[header_idx + 1:].reset_index(drop=True)

    def numeric(idx: int) -> pd.Series:
        return pd.to_numeric(body.iloc[:, idx], errors="coerce")

    dates = numeric(cols["date"])
    years = np.floor(dates).astype("Int64")
    months = ((dates - np.floor(dates)) * 100).round().astype("Int64")

    frame = pd.DataFrame({
        "year": years,
        "month": months,
        "price": numeric(cols["price"]),
        "earnings": numeric(cols["earnings"]),
        "cpi": numeric(cols["cpi"]),
        "cape_published": numeric(cols["cape"]),
        "real_price_sheet": numeric(cols["real_price"]) if "real_price" in cols else pd.Series(np.nan, index=body.index),
    })
    valid = (
        frame["year"].between(1871, 2100)
        & frame["month"].between(1, 12)
        & frame["price"].notna()
    )
    frame = frame.loc[valid].drop_duplicates(subset=["year", "month"], keep="last")
    frame["period"] = pd.to_datetime(
        frame["year"].astype(str) + "-" + frame["month"].astype(str).str.zfill(2) + "-01"
    )
    frame = frame.sort_values("period").reset_index(drop=True)
    if len(frame) < MIN_MONTHLY_ROWS:
        raise ValueError(
            f"ie_data.xls parse yielded only {len(frame)} monthly rows; expected >= {MIN_MONTHLY_ROWS}"
        )
    return frame


def _prepare_series(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    latest_cpi = float(frame["cpi"].dropna().iloc[-1])
    if not np.isfinite(latest_cpi) or latest_cpi <= 0:
        raise ValueError("CPI series is unusable (empty or non-positive latest value)")

    real_price = frame["price"] * (latest_cpi / frame["cpi"])
    frame["real_price"] = frame["real_price_sheet"].fillna(real_price)

    real_earnings = frame["earnings"] * (latest_cpi / frame["cpi"])
    frame["real_earnings_avg_120m"] = real_earnings.rolling(ROLLING_MONTHS).mean()
    frame["cape_computed"] = frame["real_price"] / frame["real_earnings_avg_120m"]

    usable = frame.loc[
        frame["cape_published"].notna() & frame["cape_computed"].notna()
    ]
    if usable.empty:
        raise ValueError("No observations with both published and computed CAPE")
    if float(usable["cape_published"].max()) > CAPE_MAX or float(usable["cape_published"].min()) <= CAPE_MIN:
        raise ValueError("Published CAPE outside sane bounds; parse likely misaligned")
    return frame


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def _cross_validate(frame: pd.DataFrame) -> dict[str, Any]:
    usable = frame.loc[frame["cape_published"].notna() & frame["cape_computed"].notna()]
    tail = usable.tail(CROSS_VALIDATION_ROWS)
    diffs = (tail["cape_published"] - tail["cape_computed"]).abs()
    worst = float(diffs.max())
    if worst > PUBLISHED_COMPUTED_TOLERANCE:
        offending = tail.loc[diffs > PUBLISHED_COMPUTED_TOLERANCE, ["period", "cape_published", "cape_computed"]]
        raise ValueError(
            f"Computed CAPE diverges from Shiller's published column (max diff {worst:.3f} "
            f"> {PUBLISHED_COMPUTED_TOLERANCE}). First offending rows:\n{offending.to_string(index=False)}"
        )

    series_through = usable["period"].iloc[-1]
    age_months = (pd.Timestamp.today().to_period("M") - series_through.to_period("M")).n
    if age_months > STALE_MONTHS_ERROR:
        raise ValueError(
            f"Shiller series ends {series_through.date()} ({age_months} months stale > {STALE_MONTHS_ERROR})"
        )
    return {
        "max_validation_diff": worst,
        "rows_checked": int(len(tail)),
        "series_through": series_through,
        "series_age_months": age_months,
    }


def _live_spot_with_fallback(frame: pd.DataFrame) -> tuple[float, Any, bool]:
    """Live ^GSPC close; falls back to Shiller's own latest monthly price."""
    try:
        import yfinance as yf  # deferred import; already an application dependency

        history = yf.Ticker("^GSPC").history(period="5d", auto_adjust=False)
        if history is None or history.empty:
            raise RuntimeError("empty ^GSPC history")
        last = history.dropna(subset=["Close"]).iloc[-1]
        spot = float(last["Close"])
        spot_date = last.name.to_pydatetime().date()
        if not np.isfinite(spot) or spot <= 0:
            raise RuntimeError(f"invalid spot value {spot}")
        return spot, spot_date, True
    except Exception:
        last = frame.loc[frame["price"].notna()].iloc[-1]
        return float(last["price"]), last["period"].date(), False


# --------------------------------------------------------------------------
# Persist
# --------------------------------------------------------------------------

def _build_retained_row(
    frame: pd.DataFrame,
    validation: dict[str, Any],
    spot_pack: tuple[float, Any, bool],
    url_used: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    spot, spot_date, live_spot = spot_pack
    usable = frame.loc[frame["cape_published"].notna() & frame["cape_computed"].notna()]
    published_cape = float(usable["cape_published"].iloc[-1])
    eps_avg = float(frame["real_earnings_avg_120m"].dropna().iloc[-1])
    if not np.isfinite(eps_avg) or eps_avg <= 0:
        raise ValueError("Trailing real-earnings average is unusable")
    hybrid_cape = spot / eps_avg

    drift = hybrid_cape / published_cape
    if not (HYBRID_DRIFT_MIN <= drift <= HYBRID_DRIFT_MAX):
        raise ValueError(
            f"Hybrid CAPE {hybrid_cape:.2f} (spot {spot:.2f}) drifts {drift:.2f}x from "
            f"published {published_cape:.2f}; outside guard [{HYBRID_DRIFT_MIN}, {HYBRID_DRIFT_MAX}]. "
            "Refusing to persist a suspicious spot quote."
        )

    peak_idx = usable["cape_published"].idxmax()
    peak_value = float(usable.at[peak_idx, "cape_published"])
    peak_date = usable.at[peak_idx, "period"].date()
    stats = usable["cape_published"]
    historical_mean = round(float(stats.mean()), 2)
    historical_median = round(float(stats.median()), 2)

    series_through = validation["series_through"].date()
    mode = "hybrid-live" if live_spot else "hybrid-fallback-monthly"
    metric = "Shiller CAPE (hybrid)" if live_spot else "Shiller CAPE"
    refreshed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    row = {
        "Metric": metric,
        "Value": round(hybrid_cape, 2),
        "As Of Date": spot_date.isoformat(),
        "Historical Peak": round(peak_value, 2),
        "Historical Peak Date": peak_date.isoformat(),
        "Historical Mean": historical_mean,
        "Historical Median": historical_median,
        "Source": (
            "Robert J. Shiller (Yale University), ie_data.xls; hybrid live S&P via yfinance"
            if live_spot else
            "Robert J. Shiller (Yale University), ie_data.xls (monthly series fallback)"
        ),
        "Source URL": "https://shillerdata.com",
        "Notes": (
            f"Independent recompute vs published CAPE: max diff {validation['max_validation_diff']:.3f} "
            f"over {validation['rows_checked']} trailing months (tolerance {PUBLISHED_COMPUTED_TOLERANCE}). "
            f"Published CAPE {published_cape:.2f}; computed {float(usable['cape_computed'].iloc[-1]):.2f}; "
            f"trailing {ROLLING_MONTHS}m real EPS avg {eps_avg:.2f}; S&P {'spot' if live_spot else 'monthly price'} "
            f"{spot:.2f} as of {spot_date.isoformat()}; Shiller series through {series_through.isoformat()} "
            f"({validation['series_age_months']} months old); refreshed {refreshed_at}. "
            "Valuation context only; not an AEI input or a short-horizon timing signal."
        ),
    }

    report = {
        "source_mode": mode,
        "value": row["Value"],
        "computed_cape": round(float(usable["cape_computed"].iloc[-1]), 2),
        "published_cape": round(published_cape, 2),
        "spot_price": round(spot, 2),
        "spot_date": spot_date.isoformat(),
        "series_through": series_through.isoformat(),
        "series_age_months": validation["series_age_months"],
        "source_url_used": url_used,
        "error": None,
    }
    return row, report


def _atomic_write_csv(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, dir=path.parent, newline="")
    try:
        frame.to_csv(handle.name, index=False)
    finally:
        handle.close()
    os.replace(handle.name, path)


def _append_history(report: dict[str, Any]) -> None:
    history = pd.DataFrame([{
        "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_mode": report["source_mode"],
        "as_of_date": report["spot_date"],
        "value": report["value"],
        "computed_cape": report["computed_cape"],
        "published_cape": report["published_cape"],
        "spot_price": report["spot_price"],
        "spot_date": report["spot_date"],
        "series_through": report["series_through"],
    }])
    if HISTORY_PATH.exists():
        existing = pd.read_csv(HISTORY_PATH)
        history = pd.concat([existing, history], ignore_index=True)
    _atomic_write_csv(HISTORY_PATH, history)


def _persist(row: dict[str, Any], report: dict[str, Any]) -> None:
    context = pd.DataFrame([row], columns=CONTEXT_COLUMNS)
    _atomic_write_csv(VALUATION_CONTEXT_PATH, context)
    _append_history(report)


if __name__ == "__main__":
    import json

    try:
        print(json.dumps(refresh_shiller_valuation(force=True), indent=2))
        print("\nRetained context row:")
        print(pd.read_csv(VALUATION_CONTEXT_PATH).to_string(index=False))
    except Exception as exc:  # noqa: BLE001 - CLI should surface the full failure
        raise SystemExit(f"Shiller refresh FAILED (retained row left untouched): {exc}") from exc
