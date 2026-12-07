from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import numpy as np
import pandas as pd
import streamlit as st
import yfinance as yf

from archive.archive_reader import (
    filter_expected_tickers,
    has_expected_tickers,
    latest_complete_ticker_rows,
    load_yf_history,
    rows_for_date,
)
from config.debug_config import debug_print
from config.deployment import automation_mode
from config.market_clock import (
    is_market_hours,
    market_cache_token,
    utc_now,
    yfinance_load_decision,
)
from loaders.company_fundamentals import extract_fundamental_fields, safe_float
from loaders.market_currency import CURRENCY_FIELDS, normalize_financial_amounts, quarantine_legacy_amounts, restore_latest_financial_fields
from loaders.market_valuation_loader import refresh_market_valuation_context
from loaders.yahoo_statement_cache import StatementPlan
from loaders.edgar_client import load_ticker_cik_map
from automation.refresh_graph import force_full_refresh_requested
from loaders.acquisition_scope import scoped_refresh
from loaders.edgar_loader import (
    describe_edgar_freshness_status,
    load_edgar,
    load_edgar_with_report,
)
from loaders.market_freshness import merge_live_with_archive, valid_market_rows
from loaders.market_prices import (
    PRESSURE_COLUMNS,
    calc_trading_pressure_fields,
    one_year_return,
    year_to_date_snapshot,
)

EVG_REQUIRED_COLUMNS = ["Revenue Growth", "CapEx", "CapEx Growth"]
FORWARD_VALUATION_COLUMNS = [
    "Forward Revenue",
    "Operating Income",
    "Operating Margin",
    "Forward EBIT",
    "Enterprise Value",
    "Forward EV/EBIT",
]
FINANCIAL_CONDITION_COLUMNS = [
    "Operating Cash Flow",
    "Free Cash Flow",
    "Net Income",
    "EBITDA",
    "Total Debt",
    "Cash",
    "Net Debt",
    "FCF Margin YoY Change",
    "Net Debt / EBITDA YoY Change",
    "CapEx / OCF YoY Change",
]

YFINANCE_PULL_MAX_ATTEMPTS = 3
YFINANCE_PULL_INITIAL_WORKERS = 2
YFINANCE_PULL_BATCH_SIZE = 24
YFINANCE_PULL_BATCH_PAUSE_SECONDS = 0.35
YFINANCE_PULL_RETRY_DELAY_SECONDS = 2.0
YFINANCE_PULL_RATE_LIMIT_DELAY_SECONDS = 6.0


def _is_yfinance_rate_limit_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".casefold()
    tokens = (
        "429",
        "too many requests",
        "rate limit",
        "ratelimit",
        "rate-limit",
        "yf rate limit",
    )
    return any(token in text for token in tokens)


def _chunked(items, size):
    size = max(1, int(size))
    for start in range(0, len(items), size):
        yield items[start:start + size]

YF_REQUIRED_COLUMNS = [
    "Date",
    "Market Data Date",
    "Sector",
    "Ticker",
    "Company",
    "Price",
    "P/E",
    "Forward EV/EBIT",
    "Market Cap",
    "Enterprise Value",
    "Revenue",
    "Forward Revenue",
    "Operating Income",
    "Operating Margin",
    "Forward EBIT",
    *EVG_REQUIRED_COLUMNS,
    *FINANCIAL_CONDITION_COLUMNS,
    "Beta",
    "52W High",
    "52W Low",
    "1Y Return",
    "1Y Price Return",
    "YTD Return",
    "YTD Start Market Cap",
    "YTD Year",
    *PRESSURE_COLUMNS,
    "Basket Score",
    "Basket Tier",
    "Basket Weight",
    *CURRENCY_FIELDS,
]

def ensure_yf_schema(df):
    df = df.copy()
    for column in YF_REQUIRED_COLUMNS:
        if column not in df.columns:
            df[column] = np.nan
    return df

def _expected_ticker_set(tickers):
    raw = tickers.keys() if isinstance(tickers, dict) else tickers
    return {str(ticker).upper().strip() for ticker in raw}

def _latest_valid_market_rows(history, tickers, sector=None):
    """Choose the newest market observation, not merely the latest write date."""
    filtered = filter_expected_tickers(valid_market_rows(history), tickers, sector=sector)
    if filtered.empty or "Date" not in filtered.columns:
        return None
    filtered["_market_day"] = pd.to_datetime(filtered["Market Data Date"], errors="coerce", format="mixed", utc=True)
    filtered["_archive_day"] = pd.to_datetime(filtered["Date"], errors="coerce", format="mixed", utc=True)
    filtered = filtered.dropna(subset=["_market_day", "_archive_day"])
    if filtered.empty:
        return None
    latest = (filtered.sort_values(["Ticker", "_market_day", "_archive_day"], kind="stable")
              .drop_duplicates(subset=["Ticker"], keep="last")
              .drop(columns=["_market_day", "_archive_day"]).reset_index(drop=True))
    return quarantine_legacy_amounts(latest)


def _history_for_date(history, tickers, sector=None, target_date=None):
    if history is None or history.empty or not {"Date", "Ticker"}.issubset(history.columns):
        return None
    filtered = _latest_valid_market_rows(rows_for_date(history, target_date=target_date), tickers, sector=sector)
    if not has_expected_tickers(filtered, tickers):
        return None
    return ensure_yf_schema(filtered)


def read_yf_history_for_date(tickers, sector=None, target_date=None):
    return _history_for_date(load_yf_history(), tickers, sector=sector, target_date=target_date)


def read_latest_yf_history(tickers, sector=None):
    history = load_yf_history()
    latest = _latest_valid_market_rows(history, tickers, sector=sector)
    latest = restore_latest_financial_fields(latest, history)
    return ensure_yf_schema(latest) if latest is not None else None

def describe_yf_archive_status(tickers, sector=None):
    expected = _expected_ticker_set(tickers)
    history = load_yf_history()
    status = {
        "expected_tickers": len(expected),
        "today_archive_rows": 0,
        "today_archive_tickers": 0,
        "today_missing_tickers": sorted(expected),
        "today_complete": False,
        "latest_complete_date": None,
        "latest_data_date": None,
    }

    if history is None or history.empty or not {"Date", "Ticker"}.issubset(history.columns):
        return status

    history = valid_market_rows(history)
    today = filter_expected_tickers(rows_for_date(history), expected, sector=sector)
    found = (
        set(today["Ticker"].dropna().astype(str).str.upper().str.strip())
        if today is not None and not today.empty and "Ticker" in today.columns
        else set()
    )

    status.update({
        "today_archive_rows": int(0 if today is None else len(today)),
        "today_archive_tickers": len(found),
        "today_missing_tickers": sorted(expected - found),
        "today_complete": expected.issubset(found),
    })

    latest_complete = latest_complete_ticker_rows(history, expected, sector=sector)
    if latest_complete is not None and not latest_complete.empty and "Date" in latest_complete.columns:
        dates = pd.to_datetime(
            latest_complete["Date"], errors="coerce", format="mixed"
        ).dropna()
        if not dates.empty:
            status["latest_complete_date"] = dates.max().date().isoformat()

    latest_rows = _latest_valid_market_rows(history, expected, sector=sector)
    if latest_rows is not None and not latest_rows.empty and "Market Data Date" in latest_rows.columns:
        market_dates = pd.to_datetime(
            latest_rows["Market Data Date"], errors="coerce", format="mixed"
        ).dropna()
        if not market_dates.empty:
            latest_date = market_dates.max().date()
            status["latest_data_date"] = latest_date.isoformat()
            status["latest_data_date_tickers"] = int(
                (market_dates.dt.date == latest_date).sum()
            )
            status["retained_older_tickers"] = int(len(latest_rows) - status["latest_data_date_tickers"])

    return status

def describe_edgar_archive_status(tickers):
    return describe_edgar_freshness_status(tickers)

def _has_ytd_coverage(frame, tickers, threshold=0.90):
    if frame is None or frame.empty or "Ticker" not in frame.columns:
        return False
    required = {"YTD Return", "YTD Start Market Cap"}
    if not required.issubset(frame.columns):
        return False
    expected = _expected_ticker_set(tickers)
    if not expected:
        return False
    current = frame.copy()
    current["Ticker"] = current["Ticker"].astype(str).str.upper().str.strip()
    valid = current.loc[
        current["Ticker"].isin(expected)
        & pd.to_numeric(current["YTD Return"], errors="coerce").notna()
        & pd.to_numeric(current["YTD Start Market Cap"], errors="coerce").gt(0)
    ]
    return valid["Ticker"].nunique() >= int(np.ceil(len(expected) * float(threshold)))


def _count_returned_tickers(payload):
    if isinstance(payload, pd.DataFrame):
        if payload.empty or "Ticker" not in payload.columns:
            return 0
        return int(payload["Ticker"].dropna().astype(str).str.upper().str.strip().nunique())
    if isinstance(payload, dict):
        return int(sum(value is not None for value in payload.values()))
    return 0

def merge_live_yfinance_with_archive(fresh, fallback, tickers):
    return merge_live_with_archive(
        fresh,
        fallback,
        tickers,
        required_columns=YF_REQUIRED_COLUMNS,
        metadata_columns=(
            "Date",
            "Sector",
            "Ticker",
            "Company",
            "Basket Score",
            "Basket Tier",
            "Basket Weight",
        ),
    )


def resolve_yfinance_market_date_mismatch(merged, fallback, tickers):
    """Preserve the current-best row for each ticker when market dates differ.

    A stale or failed constituent is a local data-quality problem. Successful
    ticker rows remain current, while only the affected ticker falls back to its
    most recent retained row. Mixed market dates are therefore expected and are
    recorded explicitly in the load report instead of rolling the entire
    universe back to an older common snapshot.
    """
    del fallback, tickers  # retained for compatibility with existing callers
    if not isinstance(merged, pd.DataFrame) or merged.empty:
        return merged

    result = merged.copy()
    prior_report = dict(getattr(merged, "attrs", {}).get("load_report", {}) or {})
    dates = pd.to_datetime(
        result.get("Market Data Date"), errors="coerce", format="mixed"
    ) if "Market Data Date" in result.columns else pd.Series(dtype="datetime64[ns]")
    valid_dates = dates.dropna()
    date_counts = {
        value.date().isoformat(): int(count)
        for value, count in valid_dates.value_counts().sort_index().items()
    }
    newest = valid_dates.max().date().isoformat() if not valid_dates.empty else None
    oldest = valid_dates.min().date().isoformat() if not valid_dates.empty else None
    current_tickers = int((dates.dt.date == valid_dates.max().date()).sum()) if not valid_dates.empty else 0

    report = {
        **prior_report,
        "market_data_dates": date_counts,
        "latest_market_data_date": newest,
        "oldest_market_data_date": oldest,
        "current_market_date_tickers": current_tickers,
        "mixed_market_dates": len(date_counts) > 1,
    }
    if len(date_counts) > 1 and str(report.get("source_mode") or "").startswith("live"):
        report["source_mode"] = "live_with_archive_row_fallback"
    result.attrs["load_report"] = report
    return result

def _safe_market_number(fast_info, info, *keys):
    for key in keys:
        value = (fast_info or {}).get(key)
        if value is None:
            value = (info or {}).get(key)
        value = safe_float(value)
        if pd.notna(value):
            return value
    return np.nan

def _fetch_company_attempt(ticker, company, statement_plan=None):
    """Fetch one YFinance company and preserve transport/rate-limit diagnostics."""
    try:
        ticker_obj = yf.Ticker(ticker)
        info = getattr(ticker_obj, "info", {}) or {}
        raw = ticker_obj.history(period="2y", auto_adjust=False)
        if raw is None or raw.empty or not {"Close", "Adj Close", "High", "Low"}.issubset(raw):
            raise ValueError("price history lacks raw and adjusted observations")
        raw = raw.sort_index().dropna(subset=["Close", "Adj Close"])
        if raw.empty or raw.index.has_duplicates:
            raise ValueError("price history empty or duplicate dates")
        price = safe_float(raw["Close"].iloc[-1])
        market_data_date = pd.to_datetime(raw.index[-1], errors="coerce", utc=True)
        if pd.isna(price) or price <= 0 or not np.isfinite(price) or pd.isna(market_data_date):
            raise ValueError("invalid dated market price")
        history = raw.copy()
        history["Close"] = raw["Adj Close"]
        trailing = raw.loc[raw.index >= raw.index[-1] - pd.Timedelta(days=365)]
        # FastInfo can trigger additional history and shares requests. Derive
        # the price-dependent fields from this one history and quote payload.
        fast_info = {}
        shares = _safe_market_number({}, info, "sharesOutstanding")
        market_cap = price * shares if pd.notna(shares) and shares > 0 else _safe_market_number({}, info, "marketCap")
        view = statement_plan.view(ticker,ticker_obj,info) if statement_plan is not None else None
        fx_periods = {}
        fundamentals = extract_fundamental_fields(view if view is not None else ticker_obj, info, periods=fx_periods)
        fundamentals.setdefault("Revenue", _safe_market_number(fast_info, info, "totalRevenue", "total_revenue"))
        submissions = getattr(view, "fx_submissions", None) if view is not None else None
        # Manual refreshes lack a StatementPlan. For foreign observations with
        # an actual period, use the same SEC date proxy when available.
        if view is None and any(v for k, v in fx_periods.items() if k != "_derived"):
            from loaders.market_currency import _code, LEGACY_CURRENCIES
            native_currency = _code(info.get("financialCurrency")) or LEGACY_CURRENCIES.get(str(ticker).upper(), "")
            if native_currency and native_currency != "USD":
                try:
                    from loaders.edgar_client import fetch_submissions, resolve_issuer_cik
                    cik = resolve_issuer_cik(ticker, load_ticker_cik_map())
                    if cik:
                        submissions = fetch_submissions(cik)
                except Exception:
                    pass  # Fiscal-period or quote-date proxy remains available.
        fundamentals = normalize_financial_amounts(
            fundamentals, info, market_data_date.date(), periods=fx_periods, ticker=ticker,
            submissions=submissions)
        net_debt = pd.to_numeric(fundamentals.get("Net Debt", np.nan), errors="coerce")
        forward_ebit = pd.to_numeric(
            fundamentals.get("Forward EBIT", np.nan), errors="coerce"
        )
        enterprise_value = (
            float(market_cap) + float(net_debt)
            if pd.notna(market_cap) and pd.notna(net_debt)
            else (_safe_market_number(fast_info, info, "enterprise_value", "enterpriseValue")
                  if fundamentals["Financial Currency Status"] == "USD" else np.nan)
        )
        forward_ev_ebit = (
            float(enterprise_value) / float(forward_ebit)
            if pd.notna(enterprise_value)
            and pd.notna(forward_ebit)
            and enterprise_value > 0
            and abs(float(forward_ebit)) > 1e-9
            else np.nan
        )

        result = {
            "Ticker": ticker,
            "Company": company,
            "Market Data Date": (
                market_data_date.date().isoformat()
                if pd.notna(market_data_date)
                else None
            ),
            "Price": price,
            "Beta": _safe_market_number(fast_info, info, "beta"),
            "P/E": _safe_market_number(fast_info, info, "trailing_pe", "trailingPE"),
            "Forward EV/EBIT": forward_ev_ebit,
            "Market Cap": market_cap,
            "Enterprise Value": enterprise_value,
            **fundamentals,
            "52W High": safe_float(trailing["High"].max()),
            "52W Low": safe_float(trailing["Low"].min()),
            # Keep the adjusted return used by existing factors; the price-only
            # return uses the same observations without dividend adjustment.
            "1Y Return": one_year_return(history),
            "1Y Price Return": one_year_return(raw),
            **year_to_date_snapshot(history, market_cap),
            **calc_trading_pressure_fields(history),
        }
        if view is not None:
            statement_plan.accept(ticker,view)
        return {
            "ticker": str(ticker).upper().strip(),
            "result": result,
            "statements_reused":view.reused if view is not None else 0,
            "statements_fetched":view.fetched if view is not None else 0,
            "statements_failed":view.failed if view is not None else 0,
            "statement_failures":list(view.failures) if view is not None else [],
            "error": "",
            "rate_limited": False,
        }
    except Exception as exc:
        return {
            "ticker": str(ticker).upper().strip(),
            "result": None,
            "error": f"{type(exc).__name__}: {exc}",
            "rate_limited": _is_yfinance_rate_limit_error(exc),
        }


@scoped_refresh
def pull_yfinance(ticker_tuple, attempts=YFINANCE_PULL_MAX_ATTEMPTS):
    """Pull the configured universe with provider-friendly adaptive pacing.

    Provider failures are isolated by ticker. Successful rows are retained even
    when another ticker needs an archive fallback; retry logic targets only the
    failed or stale constituent.
    """
    started = time.perf_counter()
    tickers = {str(key).upper().strip(): value for key, value in dict(ticker_tuple).items()}
    pending = dict(tickers)
    collected = {}
    attempt_counts = {ticker: 0 for ticker in tickers}
    last_errors = {}
    rate_limit_events = 0
    market_date_mismatch_events = 0
    market_date_retry_tickers = set()
    retry_delays = []
    rounds_run = 0
    statement_plan = None
    if automation_mode():
        try:
            cik_map=load_ticker_cik_map()
        except Exception:
            cik_map={}
        statement_plan=StatementPlan(cik_map,force=force_full_refresh_requested())
    statement_counts={name:0 for name in ('statements_reused','statements_fetched','statements_failed')}
    statement_failures=[]
    max_attempts = max(1, int(attempts))

    for attempt in range(max_attempts):
        if not pending:
            break
        rounds_run += 1
        workers = YFINANCE_PULL_INITIAL_WORKERS if attempt == 0 else 1
        batch_size = YFINANCE_PULL_BATCH_SIZE if attempt == 0 else min(12, YFINANCE_PULL_BATCH_SIZE)
        items = list(pending.items())
        round_rate_limited = False

        batches = list(_chunked(items, batch_size))
        for batch_index, batch in enumerate(batches):
            with ThreadPoolExecutor(max_workers=workers) as executor:
                # Context variables are not inherited by new pool threads.
                # Propagate the acquisition scope to coalesce SEC submissions.
                futures = [executor.submit(copy_context().run, _fetch_company_attempt, *item,
                            *([statement_plan] if statement_plan is not None else [])) for item in batch]
                outcomes = [future.result() for future in futures]

            for outcome in outcomes:
                for key in statement_counts:
                    statement_counts[key] += int(outcome.get(key) or 0)
                ticker = str(outcome.get("ticker") or "").upper().strip()
                if not ticker:
                    continue
                statement_failures.extend({"ticker":ticker,**item} for item in outcome.get("statement_failures", []))
                attempt_counts[ticker] = int(attempt_counts.get(ticker, 0)) + 1
                result = outcome.get("result")
                if result:
                    collected[ticker] = result
                    pending.pop(ticker, None)
                    last_errors.pop(ticker, None)
                    continue
                error = str(outcome.get("error") or "unknown provider failure")
                last_errors[ticker] = error
                if bool(outcome.get("rate_limited")):
                    rate_limit_events += 1
                    round_rate_limited = True

            # A tiny inter-batch pause reduces burstiness without materially
            # extending a successful 204-company refresh.
            if batch_index + 1 < len(batches):
                time.sleep(YFINANCE_PULL_BATCH_PAUSE_SECONDS)

        # Successful transport does not guarantee a coherent market
        # observation. Yahoo can briefly return the prior close for one ticker
        # while the rest of the universe has advanced. Retry only those
        # outliers inside the existing bounded attempt budget.
        dated = {}
        for ticker, row in collected.items():
            parsed = pd.to_datetime(
                row.get("Market Data Date"), errors="coerce", format="mixed"
            )
            dated[ticker] = parsed.date() if pd.notna(parsed) else None
        valid_dates = [value for value in dated.values() if value is not None]
        if valid_dates:
            counts = pd.Series(valid_dates).value_counts()
            dominant_date = max(counts.index, key=lambda value: (int(counts[value]), value))
            outliers = sorted(
                ticker for ticker, value in dated.items() if value != dominant_date
            )
            if outliers:
                market_date_mismatch_events += 1
                market_date_retry_tickers.update(outliers)
                for ticker in outliers:
                    collected.pop(ticker, None)
                    pending[ticker] = tickers[ticker]
                    last_errors[ticker] = (
                        "Market Data Date did not match the dominant live observation "
                        f"date {dominant_date.isoformat()}"
                    )

        if pending and attempt + 1 < max_attempts:
            base = (
                YFINANCE_PULL_RATE_LIMIT_DELAY_SECONDS
                if round_rate_limited
                else YFINANCE_PULL_RETRY_DELAY_SECONDS
            )
            delay = min(20.0, float(base) * (1.0 + attempt))
            retry_delays.append(delay)
            time.sleep(delay)

    ordered = [
        collected[ticker]
        for ticker in tickers
        if ticker in collected
    ]
    frame = pd.DataFrame(ordered)
    cache_write_error = ""
    if statement_plan is not None:
        # Only coherent, successful market rows can advance statement state.
        try:
            statement_plan.persist(set(collected))
        except Exception as exc:
            cache_write_error = type(exc).__name__
            debug_print(f"Yahoo statement cache write failed: {cache_write_error}")
    frame.attrs["provider_report"] = {
        **statement_counts,
        "statement_failures":statement_failures,
        "statement_cache_write_error":cache_write_error,
        "requested_tickers": len(tickers),
        "succeeded_tickers": len(collected),
        "failed_tickers": sorted(pending),
        "failed_errors": {ticker: last_errors.get(ticker, "") for ticker in sorted(pending)},
        "attempt_rounds": int(rounds_run),
        "retry_rounds": max(0, int(rounds_run) - 1),
        "total_fetch_attempts": int(sum(attempt_counts.values())),
        "rate_limit_events": int(rate_limit_events),
        "market_date_mismatch_events": int(market_date_mismatch_events),
        "market_date_retry_tickers": sorted(market_date_retry_tickers),
        "retry_delays_sec": retry_delays,
        "initial_workers": int(YFINANCE_PULL_INITIAL_WORKERS),
        "retry_workers": 1,
        "batch_size": int(YFINANCE_PULL_BATCH_SIZE),
        "elapsed_sec": time.perf_counter() - started,
    }
    return frame

def _archive_yfinance_result(frame, tickers, *, source_mode, decision):
    archived = ensure_yf_schema(frame).copy()
    expected = _expected_ticker_set(tickers)
    returned = (
        set(archived["Ticker"].dropna().astype(str).str.upper().str.strip())
        if "Ticker" in archived.columns
        else set()
    )
    archived.attrs["load_report"] = {
        "source_mode": source_mode,
        "decision": decision,
        "requested_at_utc": utc_now().isoformat(timespec="seconds"),
        "archive_tickers": len(returned),
        "missing_tickers": sorted(expected - returned),
    }
    return archived

def load_yfinance(
    ticker_tuple,
    sector=None,
    *,
    force_refresh=False,
    refresh_token=0,
    clock_token=None,
    allow_live=False,
):
    # Both an explicit refresh request and developer-policy authorization are
    # required. Neither flag is sufficient on its own.
    live_enabled = bool(allow_live and force_refresh)
    return _load_yfinance_cached(
        ticker_tuple,
        sector=sector,
        force_refresh=bool(force_refresh),
        refresh_token=int(refresh_token),
        clock_token=(clock_token or market_cache_token()) if live_enabled else "retained-snapshot",
        allow_live=live_enabled,
    )

@st.cache_data(ttl=900)
def _load_yfinance_cached(
    ticker_tuple,
    sector=None,
    *,
    force_refresh=False,
    refresh_token=0,
    clock_token=None,
    allow_live=False,
):

    del refresh_token, clock_token

    tickers = dict(ticker_tuple)
    history = load_yf_history()
    latest = _latest_valid_market_rows(history, tickers, sector=sector)
    # Normal Reader and live fallback must use the same financial-field recovery
    # as read_latest_yf_history. Keep the newest dated quote and market cap.
    latest = restore_latest_financial_fields(latest, history)
    latest_archive = ensure_yf_schema(latest) if latest is not None else None

    # Reader startup is intentionally freshness-agnostic. A stale retained
    # snapshot may warrant a warning, but it must never authorize a provider
    # call. Live access is reserved for an explicit developer refresh.
    if not (force_refresh and allow_live):
        retained = latest_archive
        if retained is None or retained.empty:
            raise RuntimeError(
                "YFinance retained history is unavailable. Use Refresh YFinance "
                "in Developer Tools to create a snapshot."
            )
        return _archive_yfinance_result(
            retained,
            tickers,
            source_mode="archive_read_mode",
            decision="retained_snapshot",
        )
    archived_today = _history_for_date(history, tickers, sector=sector)
    decision = yfinance_load_decision(
        force_refresh=bool(force_refresh),
        market_open=is_market_hours(),
        has_current_archive=archived_today is not None and not archived_today.empty,
        has_latest_archive=latest_archive is not None and not latest_archive.empty,
    )

    ytd_archive = latest_archive
    if (
        decision in {"archive_current", "archive_closed"}
        and not _has_ytd_coverage(ytd_archive, tickers)
    ):
        decision = "live_ytd_bootstrap"

    if decision == "archive_current":
        debug_print(f"Using current-date YFinance archive: {sector}")
        return _archive_yfinance_result(
            latest_archive,
            tickers,
            source_mode="archive_current",
            decision=decision,
        )

    if decision == "archive_closed":
        debug_print(f"Market closed; using latest complete YFinance archive: {sector}")
        return _archive_yfinance_result(
            latest_archive,
            tickers,
            source_mode="archive_market_closed",
            decision=decision,
        )

    if decision == "unavailable":
        raise RuntimeError(
            "YFinance archive is unavailable outside regular market hours. "
            "Use Refresh YFinance to request a manual live pull."
        )

    fallback = latest_archive

    try:
        trigger = (
            "manual"
            if force_refresh
            else "ytd_bootstrap"
            if decision == "live_ytd_bootstrap"
            else "automatic_daily"
        )
        debug_print(f"Pulling current YFinance data ({trigger}): {sector}")
        fresh = pull_yfinance(ticker_tuple)
        provider_report = dict(getattr(fresh, "attrs", {}).get("provider_report", {}))
        if fresh is None or fresh.empty:
            failures = provider_report.get("failed_tickers") or []
            detail = f"; failed tickers={','.join(failures[:12])}" if failures else ""
            raise ValueError(f"yfinance returned an empty DataFrame{detail}")

        merged = merge_live_yfinance_with_archive(fresh, fallback, tickers)
        merged = resolve_yfinance_market_date_mismatch(merged, fallback, tickers)
        report = dict(getattr(merged, "attrs", {}).get("load_report", {}))
        report.update({
            "decision": decision,
            "refresh_trigger": trigger,
            **{key:int(provider_report.get(key) or 0) for key in ("statements_reused","statements_fetched","statements_failed")},
            "statement_failures":list(provider_report.get("statement_failures") or []),
            "statement_cache_write_error":str(provider_report.get("statement_cache_write_error") or ""),
            "provider_attempt_rounds": int(provider_report.get("attempt_rounds") or 0),
            "provider_retry_rounds": int(provider_report.get("retry_rounds") or 0),
            "provider_fetch_attempts": int(provider_report.get("total_fetch_attempts") or 0),
            "provider_rate_limit_events": int(provider_report.get("rate_limit_events") or 0),
            "provider_market_date_mismatch_events": int(
                provider_report.get("market_date_mismatch_events") or 0
            ),
            "provider_market_date_retry_tickers": (
                provider_report.get("market_date_retry_tickers") or []
            ),
            "financial_currency_failures": sorted(merged.loc[merged["Financial Currency Status"].isin(
                ["missing_reporting_currency", "exchange_rate_unavailable", "converted_partial", "legacy_currency_unverified", "legacy_converted_partial"]), "Ticker"].tolist()),
            "provider_failed_tickers": provider_report.get("failed_tickers") or [],
            "provider_failed_errors": provider_report.get("failed_errors") or {},
            "provider_retry_delays_sec": provider_report.get("retry_delays_sec") or [],
            "provider_initial_workers": int(provider_report.get("initial_workers") or YFINANCE_PULL_INITIAL_WORKERS),
            "provider_batch_size": int(provider_report.get("batch_size") or YFINANCE_PULL_BATCH_SIZE),
        })
        merged.attrs["load_report"] = report
        return ensure_yf_schema(merged)

    except Exception as exc:
        debug_print(f"Current YFinance pull failed -> {exc}")
        if fallback is not None and not fallback.empty:
            result = _archive_yfinance_result(
                fallback,
                tickers,
                source_mode="archive_fallback",
                decision=decision,
            )
            result.attrs["load_report"]["live_error"] = str(exc)
            return result

        raise RuntimeError(
            "YFinance failed and no usable yf_history fallback exists."
        ) from exc

@st.cache_data(ttl=900)
def load_sector_data(tickers, sector=None):
    return {
        "yfinance": load_yfinance(
            tuple(sorted(tickers.items())), sector=sector, allow_live=False
        ),
        "edgar": load_edgar(tickers, allow_live=False),
    }

def _market_source_concurrency_enabled(
    *,
    force_yfinance_refresh: bool,
    allow_yfinance_live: bool,
    force_edgar_refresh: bool,
    allow_edgar_live: bool,
) -> bool:
    """Overlap market providers only in the headless automation runtime.

    Streamlit cache-decorated loader boundaries must remain on the script thread
    in developer mode; moving them to worker threads produces repeated missing
    ScriptRunContext warnings. The automation worker installs a headless
    Streamlit stub, so the independent provider legs can safely overlap there.
    """
    return bool(
        automation_mode()
        and force_yfinance_refresh
        and allow_yfinance_live
        and force_edgar_refresh
        and allow_edgar_live
    )


def load_market_universe(
    tickers,
    *,
    force_yfinance_refresh=False,
    yfinance_refresh_token=0,
    force_edgar_refresh=False,
    edgar_refresh_token=0,
    clock_token=None,
    allow_yfinance_live=False,
    allow_edgar_live=False,
):
    yfinance_live_enabled = bool(
        allow_yfinance_live and force_yfinance_refresh
    )
    edgar_live_enabled = bool(allow_edgar_live and force_edgar_refresh)
    return _load_market_universe_cached(
        tickers,
        force_yfinance_refresh=bool(force_yfinance_refresh),
        yfinance_refresh_token=int(yfinance_refresh_token),
        force_edgar_refresh=bool(force_edgar_refresh),
        edgar_refresh_token=int(edgar_refresh_token),
        clock_token=(
            clock_token or market_cache_token()
            if yfinance_live_enabled
            else "retained-snapshot"
        ),
        allow_yfinance_live=yfinance_live_enabled,
        allow_edgar_live=edgar_live_enabled,
    )

@st.cache_data(ttl=900)
def _load_market_universe_cached(
    tickers,
    *,
    force_yfinance_refresh=False,
    yfinance_refresh_token=0,
    force_edgar_refresh=False,
    edgar_refresh_token=0,
    clock_token=None,
    allow_yfinance_live=False,
    allow_edgar_live=False,
):

    load_started = time.perf_counter()
    expected_count = len(tickers)
    yf_archive_status = describe_yf_archive_status(tickers, sector=None)
    edgar_archive_status = describe_edgar_archive_status(tickers)

    def load_yfinance_leg():
        started = time.perf_counter()
        payload = load_yfinance(
            tuple(sorted(tickers.items())),
            sector=None,
            force_refresh=force_yfinance_refresh,
            refresh_token=yfinance_refresh_token,
            clock_token=clock_token,
            allow_live=allow_yfinance_live,
        )
        return payload, time.perf_counter() - started

    def load_edgar_leg():
        started = time.perf_counter()
        payload, report = load_edgar_with_report(
            tickers,
            force_refresh=force_edgar_refresh,
            allow_live=allow_edgar_live,
            refresh_token=edgar_refresh_token,
        )
        return payload, report, time.perf_counter() - started

    # YFinance and SEC Company Facts are independent upstream providers. When
    # both live legs are explicitly authorized, overlap their network latency
    # while preserving each loader's own retry/rate-limit policy. Retained or
    # single-provider rebuilds stay serial and deterministic.
    concurrent_live = _market_source_concurrency_enabled(
        force_yfinance_refresh=force_yfinance_refresh,
        allow_yfinance_live=allow_yfinance_live,
        force_edgar_refresh=force_edgar_refresh,
        allow_edgar_live=allow_edgar_live,
    )
    if concurrent_live:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="market-source") as executor:
            yf_future = executor.submit(copy_context().run, load_yfinance_leg)
            edgar_future = executor.submit(copy_context().run, load_edgar_leg)
            raw_yf, yf_elapsed = yf_future.result()
            raw_edgar, edgar_runtime_report, edgar_elapsed = edgar_future.result()
    else:
        raw_yf, yf_elapsed = load_yfinance_leg()
        raw_edgar, edgar_runtime_report, edgar_elapsed = load_edgar_leg()

    yf_runtime_report = dict(getattr(raw_yf, "attrs", {}).get("load_report", {}))
    cape_report = refresh_market_valuation_context() if allow_yfinance_live and force_yfinance_refresh else {}

    return {
        "yfinance": raw_yf,
        "edgar": raw_edgar,
        "_load_report": {
            "loader": "load_market_universe",
            "expected_tickers": expected_count,
            "total_elapsed_sec": time.perf_counter() - load_started,
            "cape": cape_report,
            "yfinance": {
                **yf_archive_status,
                **yf_runtime_report,
                "elapsed_sec": yf_elapsed,
                "returned_tickers": _count_returned_tickers(raw_yf),
            },
            "edgar": {
                **edgar_archive_status,
                **edgar_runtime_report,
                "elapsed_sec": edgar_elapsed,
                "returned_tickers": _count_returned_tickers(raw_edgar),
            },
        },
    }
