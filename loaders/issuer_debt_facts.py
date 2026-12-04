"""Issuer-specific, definition-preserving SEC debt acquisition.

Companyfacts supplies consolidated standard facts; the extracted XBRL instance
supplies Supermicro's issuer extensions. Never infer a missing component is zero.
All components belong to one filed report and one balance-sheet date.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from io import BytesIO
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import pandas as pd
import requests

from loaders.edgar_client import sec_headers, sec_ticker_headers

CONTRACTS = {
    "META": ("0001326801", "Fixed-rate senior unsecured notes, carrying amount"),
    "ORCL": ("0001341439", "Notes payable and other borrowings, current plus non-current"),
    "SMCI": ("0001375365", "Bank debt and convertible notes, current plus non-current"),
}
STANDARD = {
    "META": ("LongTermDebtCurrent", "LongTermDebtNoncurrent"),
    "ORCL": ("NotesPayableCurrent", "LongTermNotesAndLoans"),
}
SMCI_GROUPS = (
    ("smci:LineOfCreditAndTermLoansCurrentMaturities",
     "smci:LineOfCreditAndTermLoansNoncurrentMaturities",
     "us-gaap:ConvertibleLongTermNotesPayable"),
    ("smci:ShortTermDebtAndLongTermDebtCurrentMaturities",
     "smci:LongTermDebtExcludingConvertibleNotesAndCurrentMaturities",
     "us-gaap:ConvertibleLongTermNotesPayable"),
)
FORMS = {"10-Q", "10-K", "10-Q/A", "10-K/A"}
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}\Z")
XBRLI = "{http://www.xbrl.org/2003/instance}"


def is_issuer_contract(ticker, definition):
    return ticker in CONTRACTS and definition == CONTRACTS[ticker][1]


def _amount(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid debt amount") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Non-finite or negative debt amount")
    return result


def _day(value):
    timestamp = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(timestamp) else timestamp.date().isoformat()


def _row(ticker, period, filed, amount, tags, accession, url):
    return {"Ticker": ticker, "Period End": period, "Filing Date": filed,
            "Debt": float(amount), "Definition": CONTRACTS[ticker][1],
            "Source URL": url,
            "Evidence Note": "SEC structured debt; accession " + accession + "; " + ";".join(tags),
            "_tags": ";".join(tags)}


def _standard_observation(ticker, facts, period, cutoff):
    cik, _ = CONTRACTS[ticker]
    if str(facts.get("cik", "")).lstrip("0") != cik.lstrip("0"):
        raise ValueError("Companyfacts issuer mismatch")
    concepts = facts.get("facts", {}).get("us-gaap", {})
    groups = {}
    for tag in STANDARD[ticker]:
        for fact in concepts.get(tag, {}).get("units", {}).get("USD", []):
            accession, filed = fact.get("accn", ""), _day(fact.get("filed"))
            if (fact.get("end") != period or fact.get("start") or
                    fact.get("form") not in FORMS or not ACCESSION.fullmatch(str(accession)) or
                    not filed or not period <= filed <= cutoff):
                continue
            groups.setdefault((filed, accession), {}).setdefault(tag, set()).add(_amount(fact.get("val")))
    # An incomplete later presentation must not be assembled from earlier accessions.
    # A complete earlier filing remains an as-reported observation, with its date.
    for (filed, accession), values in sorted(groups.items(), reverse=True):
        if all(tag in values for tag in STANDARD[ticker]):
            if any(len(values[tag]) != 1 for tag in STANDARD[ticker]):
                raise ValueError(f"Conflicting debt facts in {accession}")
            amount = sum(next(iter(values[tag])) for tag in STANDARD[ticker])
            return _row(ticker, period, filed, amount, STANDARD[ticker], accession,
                        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    return None


def _retained_observation(ticker, retained, period, cutoff):
    if retained is None or retained.empty:
        return None
    cik, definition = CONTRACTS[ticker]
    candidates = []
    for row in retained.to_dict("records"):
        if row.get("Ticker") != ticker or row.get("Definition") != definition or _day(row.get("Period End")) != period:
            continue
        filed = _day(row.get("Filing Date"))
        url = str(row.get("Source URL", ""))
        parsed = urlsplit(url)
        issuer_path = (f"/Archives/edgar/data/{int(cik)}/" if parsed.hostname == "www.sec.gov" else
                       f"/api/xbrl/companyfacts/CIK{cik}.json" if parsed.hostname == "data.sec.gov" else "")
        if (not filed or not period <= filed <= cutoff or parsed.scheme != "https" or
                not issuer_path or not parsed.path.startswith(issuer_path)):
            continue
        try:
            amount = _amount(row.get("Debt"))
        except ValueError:
            continue
        candidates.append({**row, "Period End": period, "Filing Date": filed, "Debt": float(amount)})
    if not candidates:
        return None
    latest = max(row["Filing Date"] for row in candidates)
    rows = [row for row in candidates if row["Filing Date"] == latest]
    if len({row["Debt"] for row in rows}) != 1:
        raise ValueError("Conflicting same-date retained debt observations")
    return rows[-1]


def _get(url, headers):
    response = requests.get(url, headers=headers, timeout=30, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f"SEC HTTP {response.status_code}: {url}")
    return response


def _submissions(cik):
    payload = _get(f"https://data.sec.gov/submissions/CIK{cik}.json", sec_headers()).json()
    if str(payload.get("cik", "")).lstrip("0") != cik.lstrip("0"):
        raise ValueError("SEC submissions issuer mismatch")
    recent = payload["filings"]["recent"]
    keys = ("form", "reportDate", "filingDate", "accessionNumber", "primaryDocument")
    arrays = [recent[key] for key in keys]
    if len({len(array) for array in arrays}) != 1:
        raise ValueError("Inconsistent SEC submissions columns")
    return list(zip(*arrays))


def _report(filings, period, cutoff):
    eligible = [(filed, accession, doc) for form, end, filed, accession, doc in filings
                if form in FORMS and end == period and period <= filed <= cutoff
                and ACCESSION.fullmatch(accession) and re.fullmatch(r"[A-Za-z0-9_-]+\.htm", doc)]
    if not eligible:
        raise ValueError(f"No eligible SEC report for {period} by {cutoff}")
    return max(eligible)


def _instance_amount(raw, cik, period):
    """Read numeric, USD, dimensionless consolidated instant facts from SEC XML."""
    namespaces = {}
    for event, obj in ET.iterparse(BytesIO(raw), events=("start-ns",)):
        prefix, uri = obj
        if prefix in namespaces and namespaces[prefix] != uri:
            raise ValueError("Ambiguous XBRL namespace prefix")
        namespaces[prefix] = uri
    root = ET.fromstring(raw)
    if root.tag != XBRLI + "xbrl":
        raise ValueError("Not an extracted XBRL instance")
    gaap, extension = namespaces.get("us-gaap", ""), namespaces.get("smci", "")
    if not re.fullmatch(r"https?://fasb\.org/us-gaap/\d{4}", gaap) or not extension or extension == gaap:
        raise ValueError("Missing expected XBRL taxonomies")
    contexts = set()
    for context in root.findall(XBRLI + "context"):
        entity = context.find(XBRLI + "entity")
        dates = context.find(XBRLI + "period")
        if entity is None or dates is None or len(entity) != 1 or len(dates) != 1 or len(context) != 2:
            continue
        identifier = entity.find(XBRLI + "identifier")
        if identifier is None or str(identifier.text or "").strip().lstrip("0") != cik.lstrip("0"):
            continue
        if dates.findtext(XBRLI + "instant") == period:
            contexts.add(context.get("id"))
    units = set()
    for unit in root.findall(XBRLI + "unit"):
        if len(unit) != 1 or unit[0].tag != XBRLI + "measure":
            continue
        prefix, separator, local = str(unit[0].text or "").strip().partition(":")
        if separator and local == "USD" and namespaces.get(prefix) == "http://www.xbrl.org/2003/iso4217":
            units.add(unit.get("id"))
    totals = []
    for tags in SMCI_GROUPS:
        values = []
        for tag in tags:
            prefix, local = tag.split(":")
            qualified = "{" + namespaces[prefix] + "}" + local
            matches = {_amount(node.text) for node in root.findall(qualified)
                       if node.get("contextRef") in contexts and node.get("unitRef") in units
                       and node.get("{http://www.w3.org/2001/XMLSchema-instance}nil") not in ("true", "1")}
            if len(matches) > 1:
                raise ValueError(f"Conflicting consolidated XBRL facts: {tag}")
            if not matches:
                break
            values.append(next(iter(matches)))
        if len(values) == len(tags):
            totals.append((sum(values), tags))
    if not totals:
        raise ValueError(f"Incomplete issuer debt components for {period}")
    if len({amount for amount, _ in totals}) != 1:
        raise ValueError("Conflicting issuer debt tag families")
    return totals[0]


def resolve_issuer_debt_pair(*, ticker, companyfacts, retained_debt, current_cutoff,
                             prior_cutoff, current_capex_period_end):
    cik, _ = CONTRACTS[ticker]
    target = pd.to_datetime(current_capex_period_end, errors="coerce")
    if pd.isna(target):
        raise ValueError("Missing CapEx period for issuer debt alignment")
    filings = None
    result = []
    for period, cutoff in ((target.date().isoformat(), _day(current_cutoff)),
                           ((target - pd.DateOffset(years=1)).date().isoformat(), _day(prior_cutoff))):
        if not cutoff or period > cutoff:
            raise ValueError("Invalid debt observation cutoff")
        retained = _retained_observation(ticker, retained_debt, period, cutoff)
        if ticker in STANDARD:
            row = _standard_observation(ticker, companyfacts, period, cutoff) or retained
            if row is None:
                raise ValueError(f"No complete definition-matched standard facts for {period}")
        else:
            # Reuse exact reviewed observations. For new dates or amended reports,
            # discover the actual primary document from the SEC's filing index.
            if filings is None:
                filings = _submissions(cik)
            filed, accession, document = _report(filings, period, cutoff)
            url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                   f"{accession.replace('-', '')}/{document[:-4]}_htm.xml")
            if retained and retained["Filing Date"] == filed and (
                    retained["Source URL"] == url or accession.replace("-", "") in retained["Source URL"]):
                row = retained
            else:
                amount, tags = _instance_amount(_get(url, sec_ticker_headers()).content, cik, period)
                row = _row(ticker, period, filed, amount, tags, accession, url)
        result.append(row)
    return result[0], result[1]


def retained_issuer_debt_pair(*, ticker, retained_debt, current_cutoff, prior_cutoff,
                              current_capex_period_end):
    """On acquisition failure, retain only exact-period, as-of valid evidence."""
    try:
        target = pd.to_datetime(current_capex_period_end, errors="coerce")
        if pd.isna(target):
            raise ValueError("Missing CapEx period")
        current = _retained_observation(ticker, retained_debt, target.date().isoformat(), _day(current_cutoff))
        prior = _retained_observation(ticker, retained_debt,
                                      (target - pd.DateOffset(years=1)).date().isoformat(), _day(prior_cutoff))
        if current is not None and prior is not None:
            return current, prior, None
        return None, None, "Exact-period reviewed issuer pair unavailable"
    except Exception as exc:
        return None, None, f"Retained issuer pair: {type(exc).__name__}: {exc}"
