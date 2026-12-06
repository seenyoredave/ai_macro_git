from __future__ import annotations

import numpy as np
import pandas as pd

from config.market_clock import utc_now
from config.sector_config import UNIVERSE_VERSION, RETIRED_TICKERS, all_tickers
from loaders.market_currency import CURRENCY_FIELDS, MONETARY_FIELDS, monetary_backfill_compatible, record_retained_fx, restore_missing_valuations

# These values describe the market observation itself, rather than a company
# reporting period. Do not attach an older quote or rolling return to a newly
# dated row. A whole retained ticker row retains its own Market Data Date.
_MARKET_DATE_FIELDS = frozenset({
    "Price", "P/E", "Market Cap", "Enterprise Value", "Forward EV/EBIT",
    "Beta", "52W High", "52W Low", "1Y Return", "1Y Price Return", "YTD Return",
    "YTD Start Market Cap", "YTD Year", "Price Extension 200D",
    "Momentum Acceleration", "Volatility Expansion", "Volume Activity",
})
_YTD_FIELDS = ("YTD Return", "YTD Start Market Cap", "YTD Year")


def _ticker_order(tickers):
    raw = tickers.keys() if isinstance(tickers, dict) else tickers
    return [str(ticker).upper().strip() for ticker in raw]


def _normalize_rows(frame, expected, required_columns):
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame(columns=list(required_columns))
    normalized = frame.copy()
    if "Ticker" not in normalized.columns:
        return pd.DataFrame(columns=list(required_columns))
    for column in required_columns:
        if column not in normalized.columns:
            normalized[column] = pd.NA
    normalized["Ticker"] = normalized["Ticker"].astype(str).str.upper().str.strip()
    normalized = normalized.loc[normalized["Ticker"].isin(expected)].copy()
    return normalized.drop_duplicates(subset=["Ticker"], keep="last")


def _market_day(value):
    parsed = pd.to_datetime(value, errors="coerce", utc=True)
    if pd.isna(parsed):
        return None
    return parsed.date()


def _number(value):
    try:
        result = float(value)
        return result if np.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _valid_price(value):
    number = _number(value)
    return number is not None and number > 0


def valid_market_rows(frame):
    """Filter retained history to rows with a valid dated, positive price."""
    if frame is None or not isinstance(frame, pd.DataFrame):
        return pd.DataFrame()
    if not {"Market Data Date", "Price"}.issubset(frame.columns):
        return frame.iloc[0:0].copy()
    dates = pd.to_datetime(frame["Market Data Date"], errors="coerce", format="mixed", utc=True)
    prices = pd.to_numeric(frame["Price"], errors="coerce")
    return frame.loc[dates.notna() & prices.gt(0) & np.isfinite(prices)].copy()


def _valid_ytd(row, day):
    """A YTD tuple must refer to one calendar year and one market snapshot."""
    if day is None:
        return False
    year = _number(row.get("YTD Year"))
    ret = _number(row.get("YTD Return"))
    opening_cap = _number(row.get("YTD Start Market Cap"))
    return (year == day.year and ret is not None and ret > -1
            and opening_cap is not None and opening_cap > 0)


def merge_live_with_archive(
    fresh,
    fallback,
    tickers,
    *,
    required_columns,
    metadata_columns=("Date", "Sector", "Ticker", "Company"),
):
    expected_order = _ticker_order(tickers)
    expected = set(expected_order)
    live = _normalize_rows(fresh, expected, required_columns)
    archive = _normalize_rows(fallback, expected, required_columns)
    live_lookup = {row["Ticker"]: row for row in live.to_dict("records")}
    archive_lookup = {row["Ticker"]: row for row in archive.to_dict("records")}
    check_dates = "Market Data Date" in required_columns
    check_ytd = all(col in required_columns for col in _YTD_FIELDS)
    check_price = "Price" in required_columns
    metadata = set(metadata_columns)
    rejected_live = {}
    rejected_archive = {}
    invalid_archive_prices = []
    backfill_details = []
    backfill_columns = {}
    backfill_source_dates = {}
    blocked_details = []
    merged_rows = []
    live_tickers = set()
    archive_row_fallback = []
    ytd_invalid = []
    invalid_prices = []

    for ticker in expected_order:
        current = live_lookup.get(ticker)
        retained = archive_lookup.get(ticker)
        live_day = _market_day(current.get("Market Data Date")) if current else None
        archive_day = _market_day(retained.get("Market Data Date")) if retained else None
        if check_dates and retained is not None and archive_day is None:
            # An undated archive cannot serve as a retained market observation.
            rejected_archive[ticker] = "Retained market date unavailable"
            retained = None
        if check_price and retained is not None and not _valid_price(retained.get("Price")):
            invalid_archive_prices.append(ticker)
            retained = None
        if retained is None:
            archive_day = None
        if check_price and current is not None and not _valid_price(current.get("Price")):
            invalid_prices.append(ticker)
            rejected_live[ticker] = "Live market price unavailable or invalid"
            current = None
        if check_dates and current is not None:
            if live_day is None:
                rejected_live[ticker] = "Live market date unavailable"
                current = None
            elif archive_day is not None and live_day < archive_day:
                rejected_live[ticker] = (
                    f"Live market date {live_day} predates retained market date {archive_day}"
                )
                current = None
        if current is None:
            if retained is not None and (not check_dates or archive_day is not None):
                row = retained.copy()
                if check_ytd:
                    year = _number(row.get("YTD Year"))
                    if year is not None and archive_day is not None and year != archive_day.year:
                        for field in _YTD_FIELDS:
                            row[field] = np.nan
                        ytd_invalid.append(ticker)
                archive_row_fallback.append(ticker)
                merged_rows.append(row)
            continue
        live_tickers.add(ticker)
        row = current.copy()
        same_date = not check_dates or (live_day is not None and archive_day == live_day)
        retained = retained or {}

        # Keep the optional-fundamentals fallback policy, but never splice a
        # historical quote, price-derived metric, or YTD tuple into another
        # market date. Same-date missing fields may be recovered from a valid
        # retained observation of that same date.
        def record_fill(column):
            backfill_details.append(f"{ticker}: {column}")
            backfill_columns[column] = backfill_columns.get(column, 0) + 1
            backfill_source_dates[f"{ticker}: {column}"] = archive_day.isoformat() if archive_day else None

        for column in required_columns:
            if column in {"Ticker", "Market Data Date"} or (check_ytd and column in _YTD_FIELDS):
                continue
            if pd.isna(row.get(column)) and pd.notna(retained.get(column)):
                if column in CURRENCY_FIELDS:
                    continue
                if column in MONETARY_FIELDS and not monetary_backfill_compatible(row, retained, column):
                    blocked_details.append(f"{ticker}: {column}")
                    continue
                if column in _MARKET_DATE_FIELDS and not same_date:
                    blocked_details.append(f"{ticker}: {column}")
                    continue
                row[column] = retained[column]
                if column in MONETARY_FIELDS:
                    record_retained_fx(row, retained, column)
                if column not in metadata:
                    record_fill(column)

        if check_ytd:
            current_year = _number(row.get("YTD Year"))
            if current_year is not None and live_day is not None and current_year != live_day.year:
                for field in _YTD_FIELDS:
                    row[field] = np.nan
                ytd_invalid.append(ticker)
            # Use the intact retained tuple only when the observation date is
            # identical and the live tuple is incomplete. Do not mix two
            # return/market-cap constructions, even within the same year.
            if not _valid_ytd(row, live_day) and same_date and _valid_ytd(retained, archive_day):
                # Preserve genuine live values if they disagree with the retained
                # tuple; filling the missing legs would not be coherent.
                compatible = all(pd.isna(row.get(field)) or (
                    _number(row.get(field)) is not None and
                    np.isclose(_number(row[field]), _number(retained[field]), rtol=1e-9, atol=1e-12)
                ) for field in _YTD_FIELDS)
                if compatible:
                    for field in _YTD_FIELDS:
                        if pd.isna(row.get(field)):
                            row[field] = retained[field]
                            record_fill(field)
            for field in _YTD_FIELDS:
                if pd.isna(row.get(field)) and pd.notna(retained.get(field)):
                    blocked_details.append(f"{ticker}: {field}")
        restore_missing_valuations(row)
        merged_rows.append(row)

    merged = _normalize_rows(pd.DataFrame(merged_rows), expected, required_columns)
    merged = merged.reset_index(drop=True)
    returned = set(merged["Ticker"]) if not merged.empty else set()
    missing = sorted(expected - returned)
    invalid_prices = sorted(invalid_prices)
    if not live_tickers and returned:
        source_mode = "archive_fallback"
    elif archive_row_fallback:
        source_mode = "live_with_archive_row_fallback"
    elif live_tickers:
        source_mode = "live_complete" if not missing and not invalid_prices else "live_partial"
    else:
        source_mode = "unavailable"

    merged.attrs["load_report"] = {
        "source_mode": source_mode,
        "requested_at_utc": utc_now().isoformat(timespec="seconds"),
        "live_tickers": len(live_tickers),
        "archive_fallback_tickers": len(archive_row_fallback),
        "archive_fallback_symbols": sorted(archive_row_fallback),
        "archive_field_backfills": len(backfill_details),
        "archive_field_backfill_details": sorted(backfill_details),
        "archive_field_backfill_columns": dict(sorted(backfill_columns.items())),
        "archive_field_backfill_source_market_dates": dict(sorted(backfill_source_dates.items())),
        "archive_field_backfills_blocked": len(blocked_details),
        "archive_field_backfills_blocked_details": sorted(blocked_details),
        "rejected_live_market_rows": rejected_live,
        "undated_archive_market_rows": rejected_archive,
        "invalid_ytd_year_tickers": sorted(ytd_invalid),
        "invalid_price_tickers": invalid_prices,
        "invalid_archive_price_tickers": sorted(invalid_archive_prices),
        "missing_tickers": missing,
        "returned_tickers": len(returned),
    }
    if expected == set(all_tickers()):
        merged.attrs["load_report"].update({
            "universe_version": UNIVERSE_VERSION,
            "universe_retirements": RETIRED_TICKERS,
        })
    return merged
