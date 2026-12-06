"""Normalize reporting-currency financial amounts for USD market valuation.

FRED H.10 observations are released with a lag. Use the latest available
observation for the target date, using retained official rates where helpful.
Live values use the best available publication or proxy date.
Legacy history uses the quote-date proxy; publication-date reconstruction remains separate.
"""
from datetime import timedelta
import json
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
                   "Financial FX Date", "Financial Currency Status", "Financial FX Provenance")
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



def _retained_fx_rates():
    """Extend the live fallback with new official rates, without rewriting the original archive."""
    from loaders.free_api_transport import read_table
    original=_legacy_rates()
    extra=read_table('fred_fx')
    if extra.empty:return original
    extra['date']=pd.to_datetime(extra['date'],errors='coerce')
    extra['value']=pd.to_numeric(extra['value'],errors='coerce')
    extra=extra.loc[extra.date.notna() & extra.value.gt(0) & np.isfinite(extra.value)]
    if extra.empty:return original
    wide=extra.drop_duplicates(['date','series_id'],keep='last').pivot(index='date',columns='series_id',values='value')
    wide.index.name=original.index.name
    return original.combine_first(wide).sort_index()


def _historical_rate(currency, day):
    series, invert = FX_SERIES[currency]
    values = pd.to_numeric(_legacy_rates()[series], errors="coerce").dropna()
    values = values.loc[(values.index <= day) & values.gt(0) & np.isfinite(values)]
    if values.empty:
        return np.nan, None
    value = float(values.iloc[-1])
    return (1. / value if invert else value), values.index[-1].date().isoformat()


def normalize_legacy_amounts(frame, *, extended_history=True):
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
    rate_table = _retained_fx_rates() if extended_history else _legacy_rates()
    for currency in set(LEGACY_CURRENCIES.values()):
        selected = mask & result["Financial Currency"].eq(currency) & quote_days.notna()
        if not selected.any():
            continue
        series, invert = FX_SERIES[currency]
        if series not in rate_table:
            continue
        values = pd.to_numeric(rate_table[series], errors="coerce").dropna()
        values = values.loc[values.gt(0) & np.isfinite(values)]
        if values.empty:
            continue
        dates = pd.Series(values.index, index=values.index)
        target = pd.DatetimeIndex(quote_days.loc[selected])
        lookup = values.reindex(target, method="ffill", tolerance=None if extended_history else pd.Timedelta(days=10))
        source_dates = dates.reindex(target, method="ffill", tolerance=None if extended_history else pd.Timedelta(days=10))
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


def _fx_day(value):
    try:
        parsed = pd.Timestamp(value)
        return None if pd.isna(parsed) else parsed.date()
    except (TypeError, ValueError, OverflowError):
        return None


def _quote_period_day(info):
    try:
        stamp = float(info.get("mostRecentQuarter"))
        if not np.isfinite(stamp) or stamp <= 0:
            return None
        return pd.to_datetime(stamp, unit="s", utc=True).date()
    except (TypeError, ValueError, OverflowError):
        return None


def _matched_filing_date(submissions, period, as_of):
    """SEC filing for the exact fiscal period; a proxy for Yahoo publication."""
    if period is None or not isinstance(submissions, dict):
        return None
    filings = submissions.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        return None
    columns = [recent.get(k, []) for k in ("form", "reportDate", "filingDate")]
    if not all(isinstance(col, (list, tuple)) for col in columns) or len({len(col) for col in columns}) != 1:
        return None
    dates = []
    for form, report, filed in zip(*columns):
        if str(form).upper() not in {"10-K", "10-Q", "20-F", "40-F"}:
            continue
        d = _fx_day(filed)
        if _fx_day(report) == period and d is not None and period <= d <= as_of:
            dates.append(d)
    return min(dates) if dates else None


def _fx_rows(frame, source):
    if not isinstance(frame, pd.DataFrame) or not {"Date", "Value"}.issubset(frame.columns):
        return pd.DataFrame(columns=["date", "value", "source"])
    rows = pd.DataFrame({"date": pd.to_datetime(frame["Date"], errors="coerce").dt.date,
                         "value": pd.to_numeric(frame["Value"], errors="coerce"),
                         "source": source})
    rows = rows.dropna(subset=["date", "value"])
    rows = rows.loc[rows["value"].gt(0) & np.isfinite(rows["value"])]
    # Ambiguous duplicate dates are not authoritative. Other valid dates survive.
    conflict = rows.groupby("date")["value"].transform("nunique").gt(1)
    return rows.loc[~conflict].drop_duplicates("date", keep="last")


def _fx_history(currency):
    """One acquisition per series per refresh, with independent retained fallback."""
    series_id, invert = FX_SERIES[currency]
    def retrieve():
        frames, errors = [], []
        try:
            batch = fetch_fred_series_batch([series_id])
            rows = _fx_rows(batch.get(series_id), "FRED")
            if rows.empty:
                errors.append("FRED: no usable observations")
            else:
                frames.append(rows)
        except Exception as exc:
            # Do not expose authenticated URLs or API credentials.
            errors.append("FRED: " + type(exc).__name__)
        try:
            raw = _retained_fx_rates()
            if series_id in raw:
                rows = _fx_rows(raw[series_id].rename("Value").reset_index(), "Federal Reserve H.10 retained")
                if not rows.empty:
                    frames.append(rows)
        except Exception as exc:
            errors.append("Retained H.10: " + type(exc).__name__)
        if not frames:
            return pd.DataFrame(columns=["date", "value", "source"]), errors
        # The newest *date* wins; for the same date prefer the live source and
        # record conflicting source observations rather than silently averaging.
        combined = pd.concat(frames, ignore_index=True)
        conflicts = combined.groupby("date")["value"].transform("nunique").gt(1)
        combined["source_conflict"] = conflicts
        combined = combined.drop_duplicates("date", keep="first").sort_values("date")
        if invert:
            combined["value"] = 1. / combined["value"]
        return combined.reset_index(drop=True), errors
    history, _ = acquire(("FRED", "market-fx-history", series_id), retrieve)
    return history


def _select_fx(rows, target, as_of):
    """Closest preceding usable rate; next known date only if none precedes it.

    The latter is an explicitly labelled approximation and may never use an
    observation after the snapshot as-of date. No arbitrary age rejection.
    """
    available = rows.loc[rows["date"].le(as_of)]
    if available.empty:
        return None
    prior = available.loc[available["date"].le(target)]
    chosen = prior.iloc[-1] if not prior.empty else available.iloc[0]
    observed = chosen["date"]
    return {"rate": float(chosen["value"]), "fx_date": observed.isoformat(),
            "fx_source": str(chosen["source"]), "fx_offset_days": (observed-target).days,
            "fx_match": "same_day" if observed == target else ("preceding" if observed < target else "following"),
            "source_conflict": bool(chosen.get("source_conflict", False))}


def usd_rate(currency, quote_day):
    """Compatibility API: USD per unit and actual observation date."""
    currency = _code(currency)
    if currency == "USD":
        return 1.0, None
    if currency not in FX_SERIES:
        raise ValueError("Unsupported reporting currency")
    day = _fx_day(quote_day)
    if day is None:
        raise ValueError("Missing FX target date")
    rows, errors = _fx_history(currency)
    selected = _select_fx(rows, day, day)
    if selected is None:
        raise ValueError("Exchange rate unavailable" + ("; " + "; ".join(errors) if errors else ""))
    return selected["rate"], selected["fx_date"]


def normalize_financial_amounts(fields, info, quote_day, *, periods=None, submissions=None,
                                ticker=None, publication_dates=None):
    """Keep native amounts and field-level FX provenance, even on partial failure.

    Yahoo aggregates rarely identify the actual publication document. Exact
    supplied dates outrank matched SEC filing proxies, known fiscal period ends,
    and the snapshot date. Forecasts use the snapshot as their as-of date.
    """
    result = dict(fields)
    periods = periods or {}
    publication_dates = publication_dates or {}
    day = _fx_day(quote_day)
    if day is None:
        raise ValueError("Missing quote date")
    quote = _code(info.get("currency")) or "USD"
    currency = _code(info.get("financialCurrency"))
    currency_source = "Yahoo financialCurrency"
    if not currency:
        currency = LEGACY_CURRENCIES.get(str(ticker or "").upper(), "")
        currency_source = "verified issuer reporting currency fallback" if currency else "unknown"
    if quote != "USD":
        raise ValueError("Non-USD quote outside configured market universe")
    history = pd.DataFrame(columns=["date", "value", "source"])
    errors = []
    if currency in FX_SERIES:
        history, errors = _fx_history(currency)
    elif currency and currency != "USD":
        errors = ["Unsupported reporting currency"]
    provenance = {}
    for field in sorted(TRANSLATED_FIELDS.intersection(result)):
        try:
            value = float(result[field])
        except (ValueError, TypeError, OverflowError):
            value = np.nan
        if not np.isfinite(value):
            result[field] = np.nan
            continue
        period = _fx_day(periods.get(field))
        if period is not None and period > day:
            period = None
        explicit = _fx_day(publication_dates.get(field))
        if explicit is not None and (explicit > day or (period and explicit < period)):
            explicit = None
        filing = _matched_filing_date(submissions, period, day)
        if field in {"Forward Revenue", "Forward EBIT"}:
            target, basis = day, "forecast_snapshot_as_of"
        elif explicit:
            target, basis = explicit, "document_publication_date"
        elif filing:
            target, basis = filing, "matched_SEC_filing_proxy"
        elif period:
            target, basis = period, "fiscal_period_end_proxy"
        else:
            target, basis = day, "quote_date_proxy"
        entry = {"native_amount": value, "native_currency": currency or None,
                 "currency_source": currency_source, "period_end": period.isoformat() if period else None,
                 "target_date": target.isoformat(), "date_basis": basis}
        if currency == "USD":
            selected = {"rate": 1.0, "fx_date": None, "fx_source": "USD identity", "fx_match": "not_required"}
        elif currency in FX_SERIES:
            selected = _select_fx(history, target, day)
        else:
            selected = None
        if selected is None:
            result[field] = np.nan
            entry.update({"status": "unavailable", "errors": errors or ["No eligible FX observations"]})
        else:
            result[field] = value * selected["rate"]
            entry.update(selected)
            entry["status"] = ("exact" if currency == "USD" or (basis == "document_publication_date" and selected["fx_match"] == "same_day") else "approximation")
            if errors:
                entry["acquisition_notes"] = errors
        provenance[field] = entry
    # Keep derived balance-sheet and cash flow arithmetic internally coherent
    # even when their constituent observations use different exchange rates.
    for field, parts in periods.get("_derived", {}).items():
        if field not in provenance or len(parts) != 2 or not all(np.isfinite(result.get(p, np.nan)) for p in parts):
            continue
        result[field] = result[parts[0]] - result[parts[1]]
        entry = provenance[field]
        for key in ("rate", "fx_date", "fx_offset_days", "fx_match", "source_conflict", "fx_source"):
            entry.pop(key, None)
        entry.update({"date_basis": "derived_normalized_components", "components": parts,
                      "status": "exact" if all(provenance[p]["status"] == "exact" for p in parts) else "approximation"})
    successful = [entry for entry in provenance.values() if entry.get("rate") is not None]
    # Scalar compatibility fields apply only if all directly converted fields
    # use the same rate and FX date. The JSON is authoritative per field.
    pairs = {(entry["rate"], entry["fx_date"]) for entry in successful}
    rate, observed = next(iter(pairs)) if len(pairs) == 1 else (np.nan, None)
    if currency == "USD":
        rate, observed, status = 1., None, "USD"
    elif successful:
        status = "converted" if all(e["status"] != "unavailable" for e in provenance.values()) else "converted_partial"
    else:
        status = "exchange_rate_unavailable" if currency else "missing_reporting_currency"
    result.update({"Quote Currency": quote, "Financial Currency": currency or None,
                   "Financial USD Rate": rate, "Financial FX Date": observed,
                   "Financial Currency Status": status,
                   "Financial FX Provenance": json.dumps(provenance, sort_keys=True, allow_nan=False)})
    return result


def _read_fx_provenance(row):
    try:
        raw = row.get("Financial FX Provenance")
        value = json.loads(raw) if isinstance(raw, str) else {}
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def monetary_backfill_compatible(current, retained, field=None):
    """Retain known USD observations; same FX date is not a prerequisite.

    Never attach an unlabelled foreign amount to a normalized row. The caller
    separately enforces market-date compatibility for price-dependent fields.
    """
    status = _code(current.get("Financial Currency Status"))
    prior = _code(retained.get("Financial Currency Status"))
    if field in TRANSLATED_FIELDS:
        entry = _read_fx_provenance(retained).get(field, {})
        if entry:
            try:
                return (entry.get("status") in {"exact", "approximation", "retained"}
                        and np.isfinite(float(retained[field])))
            except (TypeError, ValueError, OverflowError, KeyError):
                return False
    if not prior:
        return not status
    if prior not in {"USD", "CONVERTED", "CONVERTED_PARTIAL", "LEGACY_CONVERTED", "LEGACY_CONVERTED_PARTIAL"}:
        return False
    if prior == "USD":
        return _code(retained.get("Financial Currency")) == "USD"
    if field is None:
        return False
    if field in {"Enterprise Value", "Forward EV/EBIT"}:
        try:
            return np.isfinite(float(retained[field]))
        except (TypeError, ValueError, OverflowError, KeyError):
            return False
    # Older normalized snapshots have row-level currency evidence only.
    try:
        rate = float(retained.get("Financial USD Rate"))
        return bool(np.isfinite(rate) and rate > 0 and _fx_day(retained.get("Financial FX Date")))
    except (TypeError, ValueError, OverflowError):
        return False


def record_retained_fx(row, retained, field):
    if not _code(retained.get("Financial Currency Status")):
        return  # Existing pre-provenance USD fallback policy.
    provenance = _read_fx_provenance(row)
    previous = provenance.get(field)
    entry = dict(_read_fx_provenance(retained).get(field, {}))
    if not entry:
        rate = pd.to_numeric(retained.get("Financial USD Rate"), errors="coerce")
        day = _fx_day(retained.get("Financial FX Date"))
        entry = {"native_currency": _code(retained.get("Financial Currency")) or None,
                 "native_amount": (float(retained[field]) if field in TRANSLATED_FIELDS and _code(retained.get("Financial Currency Status")) == "USD" else None),
                 "rate": float(rate) if pd.notna(rate) and np.isfinite(rate) else None,
                 "fx_date": day.isoformat() if day else None,
                 "date_basis": "retained_row_level_provenance"}
    original_status = entry.get("status")
    entry.setdefault("retained_original_status", original_status)
    entry.setdefault("retained_market_date", str(retained.get("Market Data Date")))
    entry["status"] = "retained"
    if previous:
        entry["unconverted_live"] = previous
    provenance[field] = entry
    row["Financial FX Provenance"] = json.dumps(provenance, sort_keys=True, allow_nan=False)
    if field in TRANSLATED_FIELDS:
        rate = pd.to_numeric(row.get("Financial USD Rate"), errors="coerce")
        current_day = _fx_day(row.get("Financial FX Date"))
        current_date = current_day.isoformat() if current_day else None
        if entry.get("rate") != rate or entry.get("fx_date") != current_date:
            row["Financial USD Rate"] = np.nan
            row["Financial FX Date"] = None


def restore_missing_valuations(row):
    """Derive missing valuations using the retained latest market cap and USD financials."""
    def number(field):
        try:
            value = float(row.get(field))
            return value if np.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            return None
    cap, debt = number("Market Cap"), number("Net Debt")
    if "Enterprise Value" in row and number("Enterprise Value") is None and cap is not None and debt is not None and cap > 0:
        row["Enterprise Value"] = cap + debt
        provenance = _read_fx_provenance(row)
        provenance["Enterprise Value"] = {"status": "derived", "date_basis": "current_market_cap_plus_normalized_net_debt",
                                          "market_date": str(row.get("Market Data Date")), "components": ["Market Cap", "Net Debt"]}
        row["Financial FX Provenance"] = json.dumps(provenance, sort_keys=True, allow_nan=False)
    ev, ebit = number("Enterprise Value"), number("Forward EBIT")
    if "Forward EV/EBIT" in row and number("Forward EV/EBIT") is None and ev is not None and ev > 0 and ebit is not None and abs(ebit) > 1e-9:
        row["Forward EV/EBIT"] = ev / ebit
        provenance = _read_fx_provenance(row)
        provenance["Forward EV/EBIT"] = {"status": "derived", "date_basis": "normalized_enterprise_value_over_forward_ebit",
                                          "market_date": str(row.get("Market Data Date")), "components": ["Enterprise Value", "Forward EBIT"]}
        row["Financial FX Provenance"] = json.dumps(provenance, sort_keys=True, allow_nan=False)


def restore_latest_financial_fields(latest, history):
    """Fill holes in the latest snapshot from prior normalized financial fields.

    No historical rows are mutated. Quotes, returns and dated valuations remain
    on their own dates. Retained values are explicitly labelled as retained.
    """
    if latest is None or latest.empty or history is None or history.empty:
        return latest
    if not {"Ticker", "Date", "Market Data Date"}.issubset(history.columns):
        return latest
    fields = sorted(TRANSLATED_FIELDS.intersection(latest.columns).intersection(history.columns))
    if not fields:
        return latest
    missing_tickers = set(latest.loc[latest[fields].isna().any(axis=1), "Ticker"])
    old = history.loc[history["Ticker"].isin(missing_tickers)].copy()
    # Callers may supply a raw archive rather than archive_reader output.
    # Existing normalized observations are idempotent; never convert them twice.
    old = normalize_legacy_amounts(old)
    old["_market_sort"] = pd.to_datetime(old["Market Data Date"], errors="coerce", utc=True)
    old["_archive_sort"] = pd.to_datetime(old["Date"], errors="coerce", utc=True)
    old = old.dropna(subset=["_market_sort", "_archive_sort"]).sort_values(["_market_sort", "_archive_sort"], ascending=False, kind="stable")
    groups = {ticker: frame.to_dict("records") for ticker, frame in old.groupby("Ticker", sort=False)}
    output = []
    for row in latest.to_dict("records"):
        market_day = _fx_day(row.get("Market Data Date"))
        archive_day = _fx_day(row.get("Date"))
        missing = [field for field in fields if pd.isna(row.get(field))]
        for field in missing:
            for prior in groups.get(row["Ticker"], []):
                # Never fill a historical snapshot from a later observation.
                pmarket, parchive = _fx_day(prior.get("Market Data Date")), _fx_day(prior.get("Date"))
                if not all((market_day, archive_day, pmarket, parchive)) or pmarket > market_day or parchive > archive_day:
                    continue
                value = pd.to_numeric(prior.get(field), errors="coerce")
                if pd.isna(value) or not np.isfinite(value) or not monetary_backfill_compatible(row, prior, field):
                    continue
                row[field] = value
                record_retained_fx(row, prior, field)
                break
        restore_missing_valuations(row)
        output.append(row)
    return pd.DataFrame(output, index=latest.index)
