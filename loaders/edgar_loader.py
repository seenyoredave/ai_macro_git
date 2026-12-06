"""Stable public interface for SEC EDGAR data.

Client, archive, and XBRL parsing concerns are separated behind this facade.
"""

from __future__ import annotations

import time
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from config.deployment import automation_mode, repository_writes_enabled
from automation.refresh_graph import force_full_refresh_requested
from helpers.atomic_io import atomic_write_json
from loaders.acquisition_scope import scoped_refresh
from loaders.edgar_client import fetch_submissions, resolve_issuer_cik
from loaders.edgar_observations import reconcile_edgar_payload, METADATA

import numpy as np
import pandas as pd

from config.debug_config import debug_print
from loaders.edgar_archive import (
    EDGAR_CORE_FIELDS,
    EDGAR_FRESHNESS_DAYS,
    EDGAR_MAX_ANNUAL_AGE_DAYS,
    EDGAR_PERIOD_ALIGNMENT_DAYS,
    EDGAR_PRIOR_PERIOD_MAX_DAYS,
    EDGAR_PRIOR_PERIOD_MIN_DAYS,
    EDGAR_RESTORE_FIELDS,
    TERMINAL_EDGAR_STATUS_PREFIXES,
    _edgar_quality_score,
    _expected_ticker_set,
    _is_present,
    _is_usable_edgar_row,
    _latest_edgar_rows,
    _status_prefix,
    _usable_tickers_from_rows,
    describe_edgar_freshness_status,
    edgar_archive_rows_to_dict,
    is_archive_eligible_edgar_payload,
    read_latest_edgar_archive,
    read_recent_edgar_archive,
)
from loaders.edgar_client import (
    DEFAULT_SEC_USER_AGENT,
    SEC_COMPANY_FACTS_URL,
    SEC_TICKER_URL,
    _optional_streamlit_secret,
    _sec_user_agent,
    fetch_company_facts,
    load_ticker_cik_map,
    sec_headers,
    sec_ticker_headers,
)
from loaders.edgar_facts import (
    ANNUAL_FORMS,
    IFRS_CAPEX_CONCEPTS,
    IFRS_REVENUE_CONCEPTS,
    US_GAAP_CAPEX_CONCEPTS,
    US_GAAP_REVENUE_CONCEPTS,
    _all_monetary_unit_facts,
    _annual_fact_rows,
    _extract_taxonomy_metrics,
    _fact_end_date,
    _fact_fiscal_year,
    _fact_period_days,
    _has_non_usd_annual_facts,
    _is_annual_fact,
    _row_for_end,
    _taxonomy_result_rank,
    _value_and_growth_for_period,
    annual_fact_series,
    ats_cad_fx_start,
    discover_capex_concepts,
    extract_company_metrics,
    get_taxonomy_facts,
    get_usd_unit_facts,
)

def _empty_edgar_payload(status, *, source="Failed"):
    return {
        "Revenue": np.nan,
        "Revenue Growth": np.nan,
        "CapEx": np.nan,
        "CapEx Growth": np.nan,
        "Revenue FY": None,
        "CapEx FY": None,
        "CIK": None,
        "EDGAR Status": status,
        "EDGAR Source": source,
        "EDGAR Archive Date": None,
    }


_FILING_STATE_PATH = Path(__file__).resolve().parents[1] / "data" / "edgar_filing_state.json"


def _read_filing_state():
    try:
        state = json.loads(_FILING_STATE_PATH.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _filing_fingerprint(payload, cik):
    if int(payload.get("cik", -1)) != int(cik):
        raise ValueError("SEC submissions CIK mismatch")
    recent = payload["filings"]["recent"]
    columns = [recent[k] for k in ("accessionNumber", "form", "filingDate")]
    if not columns[0] or len({len(c) for c in columns}) != 1 or not all(columns[0]):
        raise ValueError("SEC submissions incomplete")
    # All forms, not only 10-K/Q: amendments and foreign issuer releases matter.
    rows = sorted(zip(*columns))
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def _facts_signature(payload):
    fields = {}
    for field in EDGAR_RESTORE_FIELDS:
        value = payload.get(field)
        if value is None or pd.isna(value):
            fields[field] = None
        elif field == "CIK":
            fields[field] = str(int(float(value)))
        elif field in ("Revenue", "Revenue Growth", "CapEx", "CapEx Growth", "Revenue FY", "CapEx FY"):
            try:
                fields[field] = format(float(value), ".12g")
            except (ValueError, TypeError):
                fields[field] = str(value)
        else:
            fields[field] = str(value)
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _can_retain_facts(record, fallback, fingerprint, today):
    try:
        age = (today - date.fromisoformat(record["facts_date"])).days
        return (0 <= age < 7 and fingerprint == record["filing_fingerprint"]
                and fallback and _is_usable_edgar_row(fallback)
                and _facts_signature(fallback) == record["facts_signature"])
    except (KeyError, TypeError, ValueError):
        return False


def _safe_failure(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    detail = {"type": type(exc).__name__}
    if isinstance(status, int):
        detail["http_status"] = status
    return detail


@scoped_refresh
def _fetch_live_edgar_subset(tickers_to_fetch, ticker_cik_map, archive_fallback_data, *, refresh_token=0):
    edgar_data = {}
    attempted = []
    succeeded = []
    failed = []
    rejected_quality = []
    verified_unchanged = []
    filing_check_failed = []
    failures = {}
    quality_rejections = {}
    reconciled_fields = {}
    filing_failures = {}
    foreign_failures = {}
    filing_aware = automation_mode() and repository_writes_enabled()
    state = _read_filing_state() if filing_aware else {}
    today = date.today()
    force_all = force_full_refresh_requested()

    for ticker_upper in sorted(tickers_to_fetch):
        stage = "ticker_mapping"
        try:
            cik = resolve_issuer_cik(ticker_upper, ticker_cik_map)
            if not cik:
                raise ValueError(f"No CIK found for ticker {ticker_upper}")

            fingerprint = None
            fallback = archive_fallback_data.get(ticker_upper)
            from loaders.edinet_api import JAPANESE_ISSUERS, load_japanese_annual_metrics
            from loaders.free_api_transport import expanded_live_enabled, safe_error
            from loaders.provider_credentials import provider_key
            if ticker_upper in JAPANESE_ISSUERS and expanded_live_enabled(True) and provider_key("EDINET_API_KEY"):
                try:
                    candidate=load_japanese_annual_metrics(ticker_upper,today,retained=fallback,force=force_all)
                    if candidate.get("EDGAR Source")=="EDINET Retained":
                        edgar_data[ticker_upper]=candidate
                        verified_unchanged.append(ticker_upper)
                    else:
                        attempted.append(ticker_upper)
                        reconciled,actions,count=reconcile_edgar_payload(candidate,fallback)
                        edgar_data[ticker_upper]=reconciled
                        if actions:reconciled_fields[ticker_upper]=actions
                        if count:succeeded.append(ticker_upper)
                        else:verified_unchanged.append(ticker_upper)
                    continue
                except Exception as foreign_error:
                    # Existing SEC and retained paths remain available; do not
                    # publish the exception body or credential-bearing URLs.
                    foreign_failures[ticker_upper]=safe_error(foreign_error)
            if filing_aware:
                try:
                    fingerprint = _filing_fingerprint(fetch_submissions(cik), cik)
                except Exception as exc:
                    filing_check_failed.append(ticker_upper)
                    filing_failures[ticker_upper] = _safe_failure(exc)
                if fingerprint and not force_all and _can_retain_facts(state.get(ticker_upper, {}), fallback, fingerprint, today):
                    edgar_data[ticker_upper] = fallback.copy()
                    edgar_data[ticker_upper]["EDGAR Source"] = "Archive Filing Verified"
                    verified_unchanged.append(ticker_upper)
                    continue
            attempted.append(ticker_upper)
            stage = "companyfacts"
            company_facts = fetch_company_facts(cik, refresh_token=int(refresh_token))
            stage = "metric_extraction"
            metrics = extract_company_metrics(company_facts)
            live_payload = {
                "Revenue": metrics["Revenue"],
                "Revenue Growth": metrics["Revenue Growth"],
                "CapEx": metrics["CapEx"],
                "CapEx Growth": metrics["CapEx Growth"],
                "Revenue FY": metrics["Revenue FY"],
                "CapEx FY": metrics["CapEx FY"],
                "CIK": cik,
                "EDGAR Status": metrics["EDGAR Status"],
                "EDGAR Source": "SEC Live",
                "EDGAR Archive Date": None,
                "EDGAR Taxonomy": metrics.get("EDGAR Taxonomy"),
                "Revenue Period End": metrics.get("Revenue Period End"),
                "CapEx Period End": metrics.get("CapEx Period End"),
                "CapEx Concept": metrics.get("CapEx Concept"),
                "Revenue Concept": metrics.get("Revenue Concept"),
                "EDGAR Field Provenance": metrics.get("EDGAR Field Provenance"),
            }

            fallback = archive_fallback_data.get(ticker_upper)
            reconciled, actions, live_amounts = reconcile_edgar_payload(live_payload, fallback)
            edgar_data[ticker_upper] = reconciled
            if actions:
                reconciled_fields[ticker_upper] = actions
            if live_amounts:
                succeeded.append(ticker_upper)
                if filing_aware and fingerprint and _is_usable_edgar_row(reconciled):
                    state[ticker_upper] = {"filing_fingerprint": fingerprint,
                                          "facts_signature": _facts_signature(reconciled),
                                          "facts_date": today.isoformat()}
                elif filing_aware:
                    state.pop(ticker_upper, None)
            else:
                # A true lack of new financial observations is distinguishable
                # from an incomplete but useful live record. No quality-score veto.
                failed.append(ticker_upper)
                failures[ticker_upper] = {"type": "NoNewNormalizedFinancialAmounts", "stage": stage,
                                           "live_status": str(live_payload.get("EDGAR Status") or "")[:160]}
                if filing_aware:
                    state.pop(ticker_upper, None)

        except Exception as exc:
            debug_print(f"EDGAR failed: {ticker_upper} -> {exc}")
            failed.append(ticker_upper)
            failures[ticker_upper] = {**_safe_failure(exc), "stage":stage}
            fallback = archive_fallback_data.get(ticker_upper)

            if fallback:
                fallback = fallback.copy()
                # Preserve the retained financial status; live failure is recorded separately.
                fallback["EDGAR Source"] = "Archive Fallback"
                edgar_data[ticker_upper] = fallback
            else:
                edgar_data[ticker_upper] = _empty_edgar_payload(
                    f"Failed: {exc}",
                    source="Failed",
                )

    # The signature check on the next run prevents this state from authorizing
    # a skip if the corresponding facts archive did not persist successfully.
    if filing_aware:
        atomic_write_json(state, _FILING_STATE_PATH)
    return edgar_data, {
        "verified_unchanged_tickers": verified_unchanged,
        "filing_check_failed_tickers": filing_check_failed,
        "live_attempted_tickers": attempted,
        "live_succeeded_tickers": succeeded,
        "live_failed_tickers": failed,
        "live_rejected_quality_tickers": rejected_quality,
        "live_failure_details": failures,
        "quality_rejection_details": quality_rejections,
        "field_reconciliation_details": reconciled_fields,
        "filing_failure_details": filing_failures,
        "foreign_filing_failure_details": foreign_failures,
    }


def load_edgar_with_report(tickers, force_refresh=False, allow_live=False, refresh_token=0):
    expected = _expected_ticker_set(tickers)

    recent_rows = read_recent_edgar_archive(
        tickers,
        max_age_days=EDGAR_FRESHNESS_DAYS,
        require_complete=False,
    )
    latest_rows = read_latest_edgar_archive(tickers, require_complete=False)

    recent_data = edgar_archive_rows_to_dict(recent_rows, source_label="Archive Recent")
    archive_fallback_data = edgar_archive_rows_to_dict(
        latest_rows,
        source_label="Archive Fallback",
    )

    usable_recent = {
        ticker
        for ticker, payload in recent_data.items()
        if _is_usable_edgar_row(payload)
    }

    # EDGAR is a desktop-only explicit refresh. Public startup and ordinary
    # developer rebuilds always consume retained facts.
    if not (force_refresh and allow_live):
        # Use the newest retained row for every ticker. Freshness is reported
        # separately; it is never a reason to contact EDGAR during startup.
        retained_data = dict(archive_fallback_data)
        for ticker, recent in recent_data.items():
            retained_data[ticker], _, _ = reconcile_edgar_payload(recent, retained_data.get(ticker))
        edgar_data = {}
        missing_retained = []
        for ticker_upper in sorted(expected):
            payload = retained_data.get(ticker_upper)
            if payload is None:
                missing_retained.append(ticker_upper)
                payload = _empty_edgar_payload(
                    "No retained EDGAR payload",
                    source="Retained Missing",
                )
            edgar_data[ticker_upper] = payload

        report = describe_edgar_freshness_status(tickers)
        report.update({
            "source_mode": "archive_read_mode",
            "refresh_trigger": "retained_snapshot",
            "archive_recent_tickers_used": int(sum(t in recent_data for t in expected)),
            "retained_tickers_used": int(len(expected) - len(missing_retained)),
            "missing_tickers": missing_retained,
            "live_needed_tickers": [],
            "live_attempted_tickers": [],
            "live_succeeded_tickers": [],
            "live_failed_tickers": [],
            "live_rejected_quality_tickers": [],
        })
        return edgar_data, report

    tickers_to_fetch = sorted(expected)

    edgar_data = {}

    report = describe_edgar_freshness_status(tickers)
    report.update({
        "source_mode": "manual_live",
        "refresh_trigger": "manual",
        "archive_recent_tickers_used": int(len(edgar_data)),
        "live_needed_tickers": tickers_to_fetch,
        "live_attempted_tickers": [],
        "live_succeeded_tickers": [],
        "live_failed_tickers": [],
        "live_rejected_quality_tickers": [],
    })

    try:
        ticker_cik_map = load_ticker_cik_map()
    except Exception as exc:
        debug_print(f"EDGAR ticker-CIK map failed -> {exc}")
        report["source_mode"] = "archive_fallback_map_failed"
        report["live_failed_tickers"] = tickers_to_fetch
        report["ticker_map_failure"] = _safe_failure(exc)

        for ticker_upper in tickers_to_fetch:
            edgar_data[ticker_upper] = archive_fallback_data.get(
                ticker_upper,
                _empty_edgar_payload(
                    f"Ticker-CIK map failed: {exc}",
                    source="Failed",
                ),
            )

        return edgar_data, report

    live_data, live_report = _fetch_live_edgar_subset(
        tickers_to_fetch,
        ticker_cik_map,
        archive_fallback_data,
        refresh_token=int(refresh_token),
    )
    edgar_data.update(live_data)
    report.update(live_report)

    if len(live_report.get("verified_unchanged_tickers", [])) == len(expected) and expected:
        report["source_mode"] = "verified_unchanged"
    elif force_refresh:
        report["source_mode"] = (
            "manual_live"
            if live_report.get("live_succeeded_tickers") or live_report.get("verified_unchanged_tickers")
            else "manual_archive_fallback"
        )
    elif len(tickers_to_fetch) == len(expected):
        report["source_mode"] = "full_live"
    elif live_report.get("live_succeeded_tickers"):
        report["source_mode"] = "partial_live"
    else:
        report["source_mode"] = "archive_fallback"

    for ticker_upper in sorted(expected):
        if ticker_upper not in edgar_data:
            edgar_data[ticker_upper] = archive_fallback_data.get(
                ticker_upper,
                _empty_edgar_payload("No EDGAR payload", source="Failed"),
            )

    return edgar_data, report


def load_edgar(tickers, *, allow_live=False):
    edgar_data, _ = load_edgar_with_report(tickers, allow_live=allow_live)
    return edgar_data


def build_edgar_archive_snapshot(sector_data, raw_edgar_data):
    columns = [
        "Sector", "Ticker", "Revenue", "Revenue Growth", "CapEx",
        "CapEx Growth", "Revenue FY", "CapEx FY", "CIK", "EDGAR Status",
        *METADATA,
    ]
    if not raw_edgar_data:
        return pd.DataFrame(columns=columns)

    rows = []
    for sector, frame in (sector_data or {}).items():
        if frame is None or frame.empty or "Ticker" not in frame.columns:
            continue

        for ticker in frame["Ticker"].dropna().astype(str).str.upper().str.strip():
            payload = raw_edgar_data.get(ticker, {}) or {}
            if not is_archive_eligible_edgar_payload(payload):
                continue
            rows.append({
                "Sector": sector,
                "Ticker": ticker,
                "Revenue": payload.get("Revenue", np.nan),
                "Revenue Growth": payload.get("Revenue Growth", np.nan),
                "CapEx": payload.get("CapEx", np.nan),
                "CapEx Growth": payload.get("CapEx Growth", np.nan),
                "Revenue FY": payload.get("Revenue FY", np.nan),
                "CapEx FY": payload.get("CapEx FY", np.nan),
                "CIK": payload.get("CIK", np.nan),
                "EDGAR Status": payload.get("EDGAR Status", np.nan),
                **{field: payload.get(field, np.nan) for field in METADATA},
            })

    return pd.DataFrame(rows, columns=columns)


__all__ = [name for name in globals() if not name.startswith("__")]
