from __future__ import annotations

import os
import time
from threading import Lock
from loaders.acquisition_scope import acquire

import requests
import streamlit as st

from config.debug_config import debug_print

SEC_TICKER_URL = "https://www.sec.gov/files/company_tickers.json"


SEC_COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"


DEFAULT_SEC_USER_AGENT = "AI Macro Dashboard contact@example.com"

# OTC ADR symbols omitted from the SEC ticker map. The issuer identity, not
# the existence of current standardized annual facts, is verified by SEC filings.
# FANUC: https://www.sec.gov/Archives/edgar/data/1446596/000110465926117241/0001104659-26-117241-index.htm
# OMRON: https://www.sec.gov/Archives/edgar/data/800954/000080095422000006/xslFormDX01/primary_doc.xml
ISSUER_CIK_ALIASES = {"FANUY": "0001446596", "OMRNY": "0000800954"}


def resolve_issuer_cik(symbol, mapping):
    symbol = str(symbol).upper().strip()
    return mapping.get(symbol) or ISSUER_CIK_ALIASES.get(symbol)


def _optional_streamlit_secret(name, default=None):
    try:
        return st.secrets.get(name, default)
    except Exception as exc:
        debug_print(f"Optional Streamlit secret unavailable: {name} -> {exc}")
        return default


def _sec_user_agent():
    return (
        os.getenv("SEC_USER_AGENT")
        or _optional_streamlit_secret("SEC_USER_AGENT")
        or DEFAULT_SEC_USER_AGENT
    )


def sec_headers():
    return {
        "User-Agent": _sec_user_agent(),
        "Accept-Encoding": "gzip, deflate",
        "Host": "data.sec.gov",
    }


def sec_ticker_headers():
    return {
        "User-Agent": _sec_user_agent(),
        "Accept-Encoding": "gzip, deflate",
    }


@st.cache_data(ttl=86400)
def load_ticker_cik_map():
    def retrieve():
        response = requests.get(
            SEC_TICKER_URL,
            headers=sec_ticker_headers(),
            timeout=30,
        )
        response.raise_for_status()

        raw = response.json()
        ticker_map = {}

        for _, row in raw.items():
            ticker = str(row.get("ticker", "")).upper().strip()
            raw_cik = str(row.get("cik_str", "")).strip()
            if ticker and raw_cik.isdigit() and 0 < int(raw_cik) < 10**10:
                ticker_map[ticker] = raw_cik.zfill(10)
        if not ticker_map:
            raise ValueError("SEC ticker map has no valid issuer identities")

        return ticker_map
    return acquire(("SEC", "ticker-map"), retrieve)[0]



_SEC_LOCK = Lock()
_SEC_NEXT = 0.0


def _sec_json(url, *, strict=False):
    global _SEC_NEXT
    with _SEC_LOCK:
        time.sleep(max(0., _SEC_NEXT - time.monotonic()))
        _SEC_NEXT = time.monotonic() + .15
    kwargs = {"allow_redirects": False} if strict else {}
    response = requests.get(url, headers=sec_headers(), timeout=30, **kwargs)
    response.raise_for_status()
    if strict and response.status_code != 200:
        raise ValueError(f"SEC HTTP {response.status_code}")
    return response.json()


def fetch_submissions(cik):
    cik = str(int(cik)).zfill(10)
    def retrieve():
        payload = _sec_json(f"https://data.sec.gov/submissions/CIK{cik}.json", strict=True)
        if not isinstance(payload, dict) or str(payload.get("cik", "")).lstrip("0") != cik.lstrip("0"):
            raise ValueError("SEC submissions issuer mismatch")
        filings = payload.get("filings")
        if not isinstance(filings, dict) or not isinstance(filings.get("recent"), dict):
            raise ValueError("SEC submissions schema mismatch")
        return payload
    return acquire(("SEC", "submissions", cik), retrieve)[0]


def fetch_company_facts(cik, refresh_token: int = 0):
    # refresh_token is intentionally unused in the request body; it is part of
    # Streamlit's cache key so an explicit EDGAR refresh cannot reuse a stale
    # Companyfacts payload from earlier in the 24-hour cache window.
    del refresh_token
    cik = str(int(cik)).zfill(10)
    def retrieve():
        payload = _sec_json(SEC_COMPANY_FACTS_URL.format(cik=cik))
        if not isinstance(payload, dict) or not isinstance(payload.get("facts"), dict):
            raise ValueError("SEC CompanyFacts schema mismatch")
        if payload.get("cik") is not None and int(payload["cik"]) != int(cik):
            raise ValueError("SEC CompanyFacts issuer mismatch")
        return payload
    return acquire(("SEC", "companyfacts", cik), retrieve)[0]
