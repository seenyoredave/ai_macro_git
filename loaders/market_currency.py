"""Normalize reporting-currency financial amounts for USD market valuation.

FRED H.10 observations are released with a lag. Use the latest available
observation dated on or before the quote, never an invented current rate.
These are quote-date USD equivalents, not restated historical statements.
"""
from datetime import timedelta
from pathlib import Path
from functools import lru_cache
import numpy as np
import pandas as pd

from config.market_clock import market_date
from loaders.acquisition_scope import acquire
from loaders.official_series_refresh import fetch_fred_series_batch

# Series identifier, True when quoted as foreign currency units per USD.
FX_SERIES = {
    "JPY": ("DEXJPUS", True), "TWD": ("DEXTAUS", True),
    "CNY": ("DEXCHUS", True), "CAD": ("DEXCAUS", True),
    "EUR": ("DEXUSEU", False), "GBP": ("DEXUSUK", False),
    "SEK": ("DEXSDUS", True), "CHF": ("DEXSZUS", True),
    "HKD": ("DEXHKUS", True),
}
CURRENCY_FIELDS = ("Quote Currency", "Financial Currency", "Financial USD Rate",
                   "Financial FX Date", "Financial Currency Status")
TRANSLATED_FIELDS = frozenset({"Revenue", "Forward Revenue", "Operating Income", "Forward EBIT",
    "CapEx", "Operating Cash Flow", "Free Cash Flow", "Net Income", "EBITDA",
    "Total Debt", "Cash", "Net Debt"})
MONETARY_FIELDS = TRANSLATED_FIELDS | {"Enterprise Value", "Forward EV/EBIT"}

# Verified non-USD reporting currencies in the existing retained universe.
# Applies only to legacy rows without currency provenance. New observations
# always use provider metadata, never these issuer defaults.
# FANUC/OMRON: issuer financial results in yen; TSMC: investor.tsmc.com;
# BABA/HSAI: issuer financial statements in RMB; ASML/SAP/SPOT: euro statements;
# ATS: CAD financial statements. Raw historical CSV values remain unchanged.
LEGACY_CURRENCIES = {"FANUY": "JPY", "OMRNY": "JPY", "TSM": "TWD", "BABA": "CNY",
                     "HSAI": "CNY", "ASML": "EUR", "SAP": "EUR", "ATS": "CAD", "SPOT": "EUR"}
LEGACY_NON_USD = set(LEGACY_CURRENCIES)
LEGACY_FX_PATH = Path(__file__).resolve().parents[1] / "data" / "market_fx_h10_2026.csv"

# Archived EDGAR substitutions already expressed in USD. Exact values from
# Alibaba FY2026 and Hesai FY2025 20-F tables, not magnitude-based heuristics.
# The June 15 manual snapshot additionally contains USD income/cash-flow
# values and RMB balance-sheet values. Leave original records on disk intact.
_LEGACY_USD_VALUES = {
    "BABA": {"Revenue": 148401000000.},
    "HSAI": {"Revenue": 432937000., "CapEx": 44239000.},
}
_JUNE15_USD_VALUES = {
    "BABA": {"Operating Cash Flow": 11049000000., "Net Income": 15018000000.,
             "Operating Income": 7270000000.},
    "HSAI": {"Operating Cash Flow": 16732000., "Free Cash Flow": -27507000.,
             "Net Income": 62330000., "Operating Income": 24131000.},
}
# These few manually entered amounts have no independently identified unit
# or calculation. Do not apply an assumed unit to an unverifiable amount.
_JUNE15_UNVERIFIED = {"BABA": {"EBITDA", "Total Debt", "Net Debt"}, "HSAI": {"EBITDA"}}


@lru_cache(maxsize=1)
def _legacy_rates():
    """Official Federal Reserve H.10 daily rates, downloaded for the legacy archive.

    Source: https://www.federalreserve.gov/releases/h10/hist/
    The retained series run through November 27, 2026 (November 30 release).
    No interpolation across unreported dates.
    """
    frame = pd.read_csv(LEGACY_FX_PATH, parse_dates=["Date"]).set_index("Date").sort_index()
    if frame.index.has_duplicates or frame.index.hasnans:
        raise ValueError("Invalid retained exchange-rate dates")
    return frame


def _historical_rate(currency, day):
    series, invert = FX_SERIES[currency]
    values = pd.to_numeric(_legacy_rates()[series], errors="coerce").dropna()
    values = values.loc[(values.index <= day) & values.gt(0) & np.isfinite(values)]
    if values.empty or (day - values.index[-1]).days > 10:
        return np.nan, None
    value = float(values.iloc[-1])
    return (1. / value if invert else value), values.index[-1].date().isoformat()


def normalize_legacy_amounts(frame):
    """Convert old unlabelled records on read; never mutate the archive.

    Keep market quotes and USD market capitalization unchanged. Apply the
    same quote-date conversion convention as live retrieval, preserving the
    actual source date. Verified already-USD values are not converted twice.
    """
    result = frame.copy()
    if "Ticker" not in result or result.empty:
        return result
    status = result.get("Financial Currency Status", pd.Series(index=result.index, dtype=object))
    mask = result["Ticker"].isin(LEGACY_NON_USD) & (status.isna() | status.fillna("").eq(""))
    if not mask.any():
        return result
    for field in CURRENCY_FIELDS:
        if field not in result:
            result[field] = np.nan if field == "Financial USD Rate" else pd.Series(index=result.index, dtype=object)
        elif field != "Financial USD Rate":
            result[field] = result[field].astype(object)
    # Vectorize by reporting currency, preserving input order and labels.
    original_index = result.index
    result = result.reset_index(drop=True)
    mask = pd.Series(mask.to_numpy(), index=result.index)
    quote_days = pd.to_datetime(result.get("Market Data Date", pd.Series(index=result.index, dtype=object)),
                                errors="coerce", utc=True).dt.tz_localize(None).dt.normalize()
    archive_days = pd.to_datetime(result.get("Date", pd.Series(index=result.index, dtype=object)),
                                  errors="coerce", utc=True).dt.tz_localize(None).dt.normalize()
    original = result.loc[mask, list(TRANSLATED_FIELDS.intersection(result.columns))].copy()
    rates = pd.Series(np.nan, index=result.index, dtype=float)
    observed = pd.Series(index=result.index, dtype=object)
    result.loc[mask, "Quote Currency"] = "USD"
    result.loc[mask, "Financial Currency"] = result.loc[mask, "Ticker"].map(LEGACY_CURRENCIES)
    for currency in set(LEGACY_CURRENCIES.values()):
        selected = mask & result["Financial Currency"].eq(currency) & quote_days.notna()
        if not selected.any():
            continue
        series, invert = FX_SERIES[currency]
        values = pd.to_numeric(_legacy_rates()[series], errors="coerce").dropna()
        values = values.loc[values.gt(0) & np.isfinite(values)]
        if values.empty:
            continue
        dates = pd.Series(values.index, index=values.index)
        target = pd.DatetimeIndex(quote_days.loc[selected])
        lookup = values.reindex(target, method="ffill", tolerance=pd.Timedelta(days=10))
        source_dates = dates.reindex(target, method="ffill", tolerance=pd.Timedelta(days=10))
        rates.loc[selected] = (1. / lookup if invert else lookup).to_numpy()
        observed.loc[selected] = source_dates.dt.strftime("%Y-%m-%d").to_numpy()
    result.loc[mask, "Financial USD Rate"] = rates.loc[mask]
    result.loc[mask, "Financial FX Date"] = observed.loc[mask]
    result.loc[mask, "Financial Currency Status"] = np.where(rates.loc[mask].notna(), "legacy_converted", "legacy_currency_unverified")
    # USD substitutions must match both the ticker and the original amount.
    # An exact already-USD observation remains unchanged, not multiplied again.
    for field in original.columns:
        raw = pd.to_numeric(original[field], errors="coerce")
        result.loc[mask, field] = raw.mul(rates.loc[mask]).where(np.isfinite(raw))
        for ticker, values in _LEGACY_USD_VALUES.items():
            if field in values:
                keep = mask & result["Ticker"].eq(ticker) & rates.notna()
                keep.loc[mask] &= raw.eq(values[field])
                result.loc[keep, field] = values[field]
        for ticker, values in _JUNE15_USD_VALUES.items():
            if field in values:
                keep = mask & result["Ticker"].eq(ticker) & archive_days.eq(pd.Timestamp("2026-06-15")) & rates.notna()
                keep.loc[mask] &= raw.eq(values[field])
                result.loc[keep, field] = values[field]
    for ticker, fields in _JUNE15_UNVERIFIED.items():
        selected = mask & result["Ticker"].eq(ticker) & archive_days.eq(pd.Timestamp("2026-06-15"))
        result.loc[selected, list(fields.intersection(result.columns))] = np.nan
        result.loc[selected & rates.notna(), "Financial Currency Status"] = "legacy_converted_partial"

    def numbers(field):
        return pd.to_numeric(result.get(field, pd.Series(np.nan, index=result.index)), errors="coerce")

    debt, cash, net = (numbers(field) for field in ("Total Debt", "Cash", "Net Debt"))
    net = (debt - cash).where(debt.notna() & cash.notna(), net)
    cap, ebit = numbers("Market Cap"), numbers("Forward EBIT")
    ev = cap + net
    ratio = (ev / ebit).where(ev.gt(0) & ebit.abs().gt(1e-9))
    for field, values in (("Net Debt", net), ("Enterprise Value", ev), ("Forward EV/EBIT", ratio)):
        if field in result:
            result.loc[mask, field] = values.loc[mask].where(np.isfinite(values.loc[mask]))
    result.index = original_index
    return result


# Compatibility with the existing market-loader import. The old quarantine
# now restores provably convertible historical observations instead.
quarantine_legacy_amounts = normalize_legacy_amounts


def _code(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip().upper()


def usd_rate(currency, quote_day):
    """Return (USD per reporting unit, source observation date)."""
    if currency == "USD":
        return 1.0, None
    if currency not in FX_SERIES:
        raise ValueError("Unsupported reporting currency")
    series_id, invert = FX_SERIES[currency]
    # Identical window for all ticker consumers within a refresh.
    start = (market_date() - timedelta(days=40)).isoformat()
    batch, _ = acquire(("FRED", "market-fx", series_id, start),
                       lambda: fetch_fred_series_batch([series_id], start_date=start))
    frame = batch.get(series_id)
    if frame is None or frame.empty or not {"Date", "Value"}.issubset(frame.columns):
        raise ValueError("Exchange rate unavailable")
    dates = pd.to_datetime(frame["Date"], errors="coerce").dt.date
    values = pd.to_numeric(frame["Value"], errors="coerce")
    clean = pd.DataFrame({"date": dates, "value": values}).dropna()
    clean = clean[clean["date"].le(quote_day) & clean["value"].gt(0) & np.isfinite(clean["value"])]
    if clean.empty or clean["date"].duplicated().any():
        raise ValueError("Invalid exchange-rate observations")
    last = clean.sort_values("date").iloc[-1]
    if (quote_day - last["date"]).days > 10:
        raise ValueError("Exchange rate too old for quote")
    rate = float(last["value"])
    return (1.0 / rate if invert else rate), last["date"].isoformat()


def normalize_financial_amounts(fields, info, quote_day):
    result = dict(fields)
    quote = _code(info.get("currency")) or "USD"  # configured US-listed universe
    currency = _code(info.get("financialCurrency"))
    if quote != "USD":
        raise ValueError("Non-USD quote outside configured market universe")
    rate, observed = np.nan, None
    status = "missing_reporting_currency"
    if currency:
        try:
            rate, observed = usd_rate(currency, quote_day)
            status = "USD" if currency == "USD" else "converted"
        except Exception:
            status = "exchange_rate_unavailable"
    for field in TRANSLATED_FIELDS.intersection(result):
        try:
            value = float(result[field])
        except (ValueError, TypeError, OverflowError):
            value = np.nan
        result[field] = value * rate if np.isfinite(value) and np.isfinite(rate) else np.nan
    result.update(dict(zip(CURRENCY_FIELDS, (quote, currency or None, rate, observed, status))))
    return result


def monetary_backfill_compatible(current, retained):
    """Never attach unlabelled legacy foreign amounts to a normalized row."""
    status = _code(current.get("Financial Currency Status"))
    prior = _code(retained.get("Financial Currency Status"))
    # Historical snapshots predate provenance; preserve the existing policy
    # only if the incoming observation also predates the currency contract.
    if not status:
        return not prior
    if status == "USD":
        return prior == "USD" and _code(retained.get("Financial Currency")) == "USD"
    if status != "CONVERTED" or prior != "CONVERTED":
        return False
    return (_code(current.get("Financial Currency")) == _code(retained.get("Financial Currency"))
            and str(current.get("Financial FX Date")) == str(retained.get("Financial FX Date"))
            and str(current.get("Financial USD Rate")) == str(retained.get("Financial USD Rate")))
