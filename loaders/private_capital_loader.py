"""Broad public-pension private equity disclosure ingestion and refresh."""

from __future__ import annotations

from datetime import date, datetime, timezone
from io import BytesIO, StringIO
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlparse
from urllib.error import HTTPError, URLError
import ssl
from urllib.request import Request, urlopen

import pandas as pd
from pypdf import PdfReader
from bs4 import BeautifulSoup

from analytics.private_capital import (
    build_private_capital_realization,
    validate_private_capital_snapshot,
    validate_broad_pe_snapshot,
)
from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_bundle

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_CAPITAL_REFRESH_VERSION = "broad-pe-wsib-calpers-v5"
INDEX_URL = "https://www.sib.wa.gov/reports.html"
CSV_PATH = ROOT / "data/private_capital/wsib_fund_performance.csv"
METADATA_PATH = ROOT / "data/private_capital/wsib_metadata.json"
CALPERS_URL = "https://www.calpers.ca.gov/investments/about-investment-office/investment-organization/pep-fund-performance"
CALPERS_PRINT_URL = CALPERS_URL + "-print"
CALPERS_CSV_PATH = ROOT / "data/private_capital/calpers_fund_performance.csv"
CALPERS_METADATA_PATH = ROOT / "data/private_capital/calpers_metadata.json"
COLUMNS = ["Manager", "Fund", "Vintage", "Exposure Tier", "Capital Committed",
           "Paid In Capital", "Distributions", "NAV", "Net IRR", "Source As Of"]
PDF_PATH = re.compile(r"^/docs/reports/quarterly/ir(\d{6})\.pdf$", re.I)
DATE_IN_ROW = re.compile(r"^(?P<fund>.+?)\s+(?P<started>\d{1,2}/\d{1,2}/\d{4}|N/A)\s+(?P<values>.*)$", re.I)
AMOUNT = r"(?:\(?-?\d[\d,]*(?:\.\d+)?\)?|-)"
# WSIB publishes a whole-dollar ledger and rounded multiples. These are
# financial token types, not fund-name or quarter-specific exceptions.
_SIGNED = r"(?:[+-]?\d+(?:\.\d+)?|\(\d+(?:\.\d+)?\))"
_WSIB_AMOUNT = r"(?:[+-]?\$?\d[\d,]*(?:\.\d+)?|\(\$?\d[\d,]*(?:\.\d+)?\)|-)"
_MULTIPLE = rf"(?:{_SIGNED}x|\(\d+(?:\.\d+)?x\)|N/A)"
_IRR = r"(?:[+-]?\d+(?:\.\d+)?%|\(\d+(?:\.\d+)?%\)|(?:[<>]=?|[≤≥])\s*[+-]?\d+(?:\.\d+)?%|N/A)"
ROW_VALUES = re.compile(
    rf"^(?P<committed>{_WSIB_AMOUNT})\s+(?P<paid>{_WSIB_AMOUNT})\s+"
    rf"(?P<unfunded>{_WSIB_AMOUNT})\s+(?P<nav>{_WSIB_AMOUNT})\s+"
    rf"(?P<distributed>{_WSIB_AMOUNT})\s+(?P<total>{_WSIB_AMOUNT})\s+"
    rf"(?P<multiple>{_MULTIPLE})\s+(?P<gain>{_WSIB_AMOUNT})\s+(?P<irr>{_IRR})$", re.I,
)
WSIB_AMOUNTS = ("committed", "paid", "unfunded", "nav", "distributed", "total", "gain")
_WSIB_HEADER_TERMS = ("investment name", "initial investment", "committed", "paid-in",
                      "unfunded commitment", "market value", "distributed", "total value",
                      "multiple", "gain since", "irr")
MANAGERS = (
    (re.compile(r"^Francisco Partners\b", re.I), "Francisco Partners"),
    (re.compile(r"^Thoma Bravo\b", re.I), "Thoma Bravo"),
    (re.compile(r"^Silver Lake Partners\b", re.I), "Silver Lake"),
    (re.compile(r"^Insight (?:Venture Partners|Partners)\b", re.I), "Insight Partners"),
    (re.compile(r"^Sequoia (?:Capital )?Global Growth\b", re.I), "Sequoia"),
    (re.compile(r"^General Catalyst\b", re.I), "General Catalyst"),
    (re.compile(r"^Menlo (?:Ventures|Inflection|Olympic)\b", re.I), "Menlo Ventures"),
    (re.compile(r"^New Enterprise Associates\b", re.I), "NEA"),
)


_REPORT_DATE = re.compile(r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s*\d{4}\b", re.I)


def _report_dates(text: str) -> set[date]:
    return {datetime.strptime(re.sub(r",\s*", ", ", value), "%B %d, %Y").date()
            for value in _REPORT_DATE.findall(" ".join(text.split()))}


def latest_report(index_html: str, *, today: date | None = None) -> tuple[date, str]:
    """Use the publisher's named report section and labeled observation dates.

    Historical URL naming is a fallback for indexes without a report section,
    not a requirement for newly published reports.
    """
    soup = BeautifulSoup(index_html, "html.parser")
    sections = []
    for heading in soup.find_all(re.compile(r"^h[1-6]$")):
        if not re.fullmatch(r"private equity (?:irr|(?:portfolio )?performance)",
                            " ".join(heading.get_text(" ", strip=True).split()), re.I):
            continue
        for parent in heading.parents:
            if parent.name in {"body", "html", "[document]"}:
                break
            if parent.find("a", href=re.compile(r"\.pdf(?:[?#]|$)", re.I)):
                sections.append(parent)
                break
    if sections:
        links = [anchor for section in sections for anchor in section.find_all("a", href=True)]
    else:
        links = soup.find_all("a", href=True)
    candidates = set()
    for anchor in links:
        url = urljoin(INDEX_URL, anchor["href"])
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.hostname != "www.sib.wa.gov" or
                parsed.username or parsed.password or not parsed.path.lower().endswith(".pdf")):
            continue
        match = PDF_PATH.fullmatch(parsed.path)
        if not sections and not match:
            continue
        label_dates = _report_dates(anchor.get_text(" ", strip=True))
        if len(label_dates) > 1:
            raise ValueError("WSIB report link has ambiguous observation dates")
        try:
            file_date = datetime.strptime(match.group(1), "%m%d%y").date() if match else None
        except ValueError:
            continue
        as_of = next(iter(label_dates), file_date)
        if file_date and label_dates and file_date != as_of:
            raise ValueError("WSIB report link date conflicts with its filename")
        if as_of and as_of <= (today or date.today()):
            candidates.add((as_of, url))
    if not candidates:
        raise ValueError("WSIB index contains no dated private-equity performance PDF links")
    latest = max(day for day, _ in candidates)
    urls = {url for day, url in candidates if day == latest}
    if len(urls) != 1:
        raise ValueError("WSIB index contains ambiguous latest private-equity report links")
    return latest, urls.pop()


def _amount(value: str) -> float:
    if value == "-":
        return 0.0
    value = value.replace(",", "").replace("$", "")
    return -float(value[1:-1]) if value.startswith("(") else float(value)


def _manager(fund: str) -> str:
    """Approximate fund-family grouping; the exact reported Fund title is authoritative."""
    for pattern, name in MANAGERS:
        if pattern.search(fund):
            return name
    # The source has no distinct manager field. This is a grouping aid only.
    return " ".join(fund.split()[:2])


def _wsib_line(value: str) -> str:
    return " ".join(value.split())


def _wsib_values(value: str):
    # PDF extractors sometimes insert whitespace inside a comma-grouped
    # number. Normalize it only in the numeric columns, never the fund title.
    value = re.sub(r"(?<=\d),\s+(?=\d)", ",", _wsib_line(value.replace("−", "-").replace("–", "-").replace("—", "-")))
    return ROW_VALUES.fullmatch(value)


def _wsib_table_pages(pages: list[str], *, as_of: date) -> pd.DataFrame:
    """Read the published ledger, verify its schema and reconcile its totals.

    Every holding contributes to the portfolio control totals, including older
    holdings and undated commitments. Eligibility for the analytical cohort
    is applied only after extraction and reconciliation. An ambiguous layout
    cannot silently lose rows or shift a numeric column into another metric.
    """
    expected = f"As of {as_of:%B} {as_of.day}, {as_of.year}".casefold()
    rows, censored_irr, observed, portfolio = [], {}, [], []
    for page_number, text in enumerate(pages, 1):
        lines = [_wsib_line(raw) for raw in text.splitlines() if raw.strip()]
        header = " ".join(lines[:32]).casefold()
        if not all(term in header for term in _WSIB_HEADER_TERMS) or expected not in header:
            raise ValueError(f"WSIB page {page_number} table schema or report date not recognized")
        i = 0
        while i < len(lines):
            line = lines[i]
            i += 1
            if line.casefold().startswith("total portfolio "):
                values = _wsib_values(line[len("total portfolio "):])
                if values is None:
                    raise ValueError("WSIB portfolio control totals are unreadable")
                portfolio.append({key: _amount(values[key]) for key in WSIB_AMOUNTS})
                continue
            candidate = DATE_IN_ROW.fullmatch(line)
            if candidate is None:
                continue
            fund = candidate["fund"]
            # A row can be wrapped after its date. Only a numeric continuation
            # is admissible; never absorb an adjacent fund or subtotal.
            values = _wsib_values(candidate["values"])
            if values is None and i < len(lines) and re.match(r"^[($+\-\d]", lines[i]) and not DATE_IN_ROW.fullmatch(lines[i]):
                values = _wsib_values(candidate["values"] + " " + lines[i])
                if values is not None:
                    i += 1
            if values is None:
                raise ValueError(f"Unrecognized WSIB financial row on page {page_number}: {fund}")
            amounts = {key: _amount(values[key]) for key in WSIB_AMOUNTS}
            paid, nav, distributed, total = (amounts[k] for k in ("paid", "nav", "distributed", "total"))
            if (paid < 0 or distributed < 0 or amounts["committed"] < 0 or
                    abs(nav + distributed - total) > 2 or abs(total - paid - amounts["gain"]) > 2):
                raise ValueError(f"WSIB fund cash-flow columns do not reconcile: {fund}")
            multiple = values["multiple"]
            if paid > 0 and multiple.upper() != "N/A":
                number = _amount(multiple.replace("x", "").replace("X", ""))
                precision = len(multiple.split(".")[-1].rstrip("xX)")) if "." in multiple else 0
                if abs(total / paid - number) > 0.5 * 10 ** (-precision) + 2 / paid:
                    raise ValueError(f"WSIB reported value multiple does not reconcile: {fund}")
            observed.append(amounts)
            if candidate["started"].upper() == "N/A":
                if paid > 0:
                    raise ValueError(f"WSIB funded holding is missing its investment date: {fund}")
                continue
            started = datetime.strptime(candidate["started"], "%m/%d/%Y").date()
            # Uncalled commitments can have a post-period investment date in
            # the publisher ledger. Include their control totals, not them
            # in the funded cohort. A funded future-dated holding is invalid.
            if paid <= 0:
                continue
            if started > as_of:
                raise ValueError(f"WSIB funded holding has a future investment date: {fund}")
            if started.year < 2012:
                continue
            irr = values["irr"]
            if irr.startswith(("<", ">", "≤", "≥")):
                censored_irr[fund] = irr
            rows.append({"Manager": _manager(fund), "Fund": fund, "Vintage": started.year,
                         "Exposure Tier": "Disclosed PE holding", "Capital Committed": amounts["committed"],
                         "Paid In Capital": paid, "Distributions": distributed, "NAV": nav,
                         "Net IRR": None if irr.upper() == "N/A" or fund in censored_irr else _amount(irr.replace("%", "")),
                         "Source As Of": as_of.isoformat()})
    if len(portfolio) != 1 or not observed:
        raise ValueError("WSIB did not yield one complete portfolio ledger")
    # Each source cell is rounded to whole dollars. The maximal sum-of-rounding
    # error is half a dollar per row plus half a dollar for the total itself.
    sums = {key: sum(row[key] for row in observed) for key in WSIB_AMOUNTS}
    differences = {key: sums[key] - portfolio[0][key] for key in WSIB_AMOUNTS}
    if any(abs(diff) > (len(observed) + 1) / 2 for diff in differences.values()):
        raise ValueError(f"WSIB extracted holdings do not reconcile to portfolio controls: {differences}")
    frame = pd.DataFrame(rows, columns=COLUMNS)
    validate_broad_pe_snapshot(frame, metadata={"cohort_scope": "broad_pe", "source_as_of": as_of.isoformat()})
    frame = frame.sort_values(["Vintage", "Manager", "Fund"], ascending=[False, True, True]).reset_index(drop=True)
    frame.attrs.update(censored_irr=censored_irr, reported_holding_rows=len(observed),
                       portfolio_control_differences=differences)
    return frame


def parse_report(pdf_bytes: bytes, *, as_of: date) -> pd.DataFrame:
    if not pdf_bytes.startswith(b"%PDF") or len(pdf_bytes) > 12_000_000:
        raise ValueError("WSIB response is not a plausible report PDF")
    reader = PdfReader(BytesIO(pdf_bytes))
    if not reader.pages:
        raise ValueError("WSIB report has no pages")
    # The source's table schema and control totals, not the extractor's layout,
    # decide whether either extraction mode is safe to use.
    issues = []
    for mode in ("layout", "plain"):
        try:
            pages = [(page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
                      if mode == "layout" else page.extract_text()) or ""
                     if "/Contents" in page else "" for page in reader.pages]
            # Covers and explanatory pages need not occupy a particular page.
            # Never skip an apparent holding page, even if its schema is invalid.
            ledger_pages = [text for text in pages if any(DATE_IN_ROW.fullmatch(_wsib_line(line))
                            for line in text.splitlines()) or "total portfolio" in text.casefold()
                            or all(term in _wsib_line(text).casefold() for term in _WSIB_HEADER_TERMS)]
            frame = _wsib_table_pages(ledger_pages, as_of=as_of)
            frame.attrs["extraction_mode"] = mode
            return frame
        except (ValueError, TypeError) as exc:
            issues.append(f"{mode}: {exc}")
    raise ValueError("WSIB no validated extraction: " + "; ".join(issues))


CALSTRS_ROW = re.compile(
    rf"^(?P<fund>.+?)\s+(?P<year>(?:19|20)\d{{2}})\s+"
    rf"(?P<committed>{AMOUNT})\s+(?P<paid>{AMOUNT})\s+"
    rf"(?P<distributed>{AMOUNT})\s+(?P<nav>{AMOUNT})\s+"
    r"(?P<irr>\(?-?\d+(?:\.\d+)?\)?|N/A)$",
    re.I,
)
CALSTRS_NO_CASH = re.compile(
    rf"^.+?\s+(?:19|20)\d{{2}}\s+{AMOUNT}\s+-\s+-\s+0\.00$"
)


def parse_calstrs_pdf(pdf_bytes: bytes, *, as_of: date) -> pd.DataFrame:
    """Rebuild the bundled CalSTRS broad-cohort CSV from its original PDF."""
    if not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("CalSTRS source is not a PDF")
    reader = PdfReader(BytesIO(pdf_bytes))
    if not 2 <= len(reader.pages) <= 25:
        raise ValueError("CalSTRS PDF page count changed")
    expected = f"As of {as_of:%B} {as_of.day}, {as_of.year}"
    if expected.lower() not in " ".join((reader.pages[0].extract_text() or "").split()).lower():
        raise ValueError("CalSTRS report observation date mismatch")
    rows = []
    observed = 0
    for page in reader.pages:
        for raw in (page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False) or "").splitlines():
            line = " ".join(raw.split())
            if not re.match(r"^.+?\s+(?:19|20)\d{2}\s", line):
                continue
            observed += 1
            match = CALSTRS_ROW.fullmatch(line)
            if match is None:
                if CALSTRS_NO_CASH.fullmatch(line):
                    continue
                raise ValueError(f"Unrecognized CalSTRS holding: {line}")
            details = match.groupdict()
            year = int(details["year"])
            paid = _amount(details["paid"])
            if year < 2012 or paid <= 0:
                continue
            irr = details["irr"]
            rows.append({
                "Manager": _manager(details["fund"]), "Fund": details["fund"],
                "Vintage": year, "Exposure Tier": "Disclosed PE holding",
                "Capital Committed": _amount(details["committed"]),
                "Paid In Capital": paid, "Distributions": _amount(details["distributed"]),
                "NAV": _amount(details["nav"]),
                "Net IRR": None if irr.upper() == "N/A" else _amount(irr),
                "Source As Of": as_of.isoformat(),
            })
    if observed < 150:
        raise ValueError("CalSTRS PDF extraction omitted too many holdings")
    frame = pd.DataFrame(rows, columns=COLUMNS)
    validate_broad_pe_snapshot(frame, metadata={"cohort_scope": "broad_pe", "source_as_of": as_of.isoformat()})
    return frame.sort_values(["Vintage", "Manager", "Fund"], ascending=[False, True, True]).reset_index(drop=True)



def _financial_number(value, *, missing_ok=False) -> float | None:
    raw = str(value).strip().replace("$", "").replace(",", "").replace("%", "").replace("−", "-")
    if raw.upper() in {"N/M", "N/A", "NM", "NA", "", "NAN"}:
        if missing_ok:
            return None
        raise ValueError("CalPERS is missing a required cash-flow amount")
    if raw in {"-", "—", "–"}:
        return 0.0
    if not re.fullmatch(r"\(?-?\d+(?:\.\d+)?\)?", raw):
        raise ValueError(f"Unrecognized CalPERS number: {value}")
    return _amount(raw)


def parse_calpers(html: str) -> tuple[date, pd.DataFrame]:
    """Read the dated PE table, ignoring superscript footnotes and other tables."""
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.find_all(["script", "style", "sup"]):
        node.decompose()
    required = {"fund", "vintageyear", "capitalcommitted", "cashin", "cashout", "cashoutremainingvalue", "netirr"}
    aliases = {"fundname": "fund", "initialinvestmentyear": "vintageyear", "investmentyear": "vintageyear",
               "committedcapital": "capitalcommitted", "paidincapital": "cashin", "capitalcontributed": "cashin",
               "distributions": "cashout", "cashoutandremainingvalue": "cashoutremainingvalue",
               "distributionsandremainingvalue": "cashoutremainingvalue", "netinternalrateofreturn": "netirr",
               "totalvaluemultiple": "investmentmultiple"}
    def semantic_name(value):
        raw = re.sub(r"[^a-z0-9]", "", str(value).casefold())
        return aliases.get(raw, raw)
    matching = []
    for element in soup.find_all("table"):
        try:
            tables = pd.read_html(StringIO(str(element)), keep_default_na=False)
        except ValueError:
            continue
        for table in tables:
            names = [semantic_name(column) for column in table.columns]
            if required.issubset(names):
                if len(names) != len(set(names)):
                    raise ValueError("CalPERS table has ambiguous financial columns")
                table.columns = names
                matching.append((element, table))
    if len(matching) != 1:
        raise ValueError("CalPERS did not return one recognizable PE cash-flow table")
    element, table = matching[0]
    # Bind the date to this specific table's caption or its adjacent report
    # description, not the page's overall performance figures or boilerplate.
    dates = set()
    caption = element.find("caption")
    if caption:
        dates = _report_dates(caption.get_text(" ", strip=True))
    if not dates:
        for node in element.find_all_previous(["p", "h1", "h2", "h3", "table"]):
            if node.name in {"table", "h1"}:
                break
            text = " ".join(node.get_text(" ", strip=True).split())
            if (re.search(r"\bactive\b", text, re.I) and
                    re.search(r"\b(?:PE|private equity)\b", text, re.I) and
                    re.search(r"\b(?:partnerships?|investments?|commitments?)\b", text, re.I)):
                dates.update(_report_dates(text))
    if len(dates) != 1:
        raise ValueError("CalPERS PE table observation date was not uniquely identified")
    as_of = dates.pop()
    rows = []
    for _, record in table.iterrows():
        if all(semantic_name(record[name]) == name for name in required):
            continue  # Repeated print-table header, not a holding.
        fund = str(record["fund"]).strip()
        if not fund or fund.casefold().startswith(("total", "subtotal")):
            continue
        manager = _manager(fund)
        year = _financial_number(record["vintageyear"])
        if year != int(year) or not 1900 <= year <= as_of.year:
            raise ValueError(f"CalPERS invalid investment year: {fund}: {year}")
        if year < 2012:
            continue
        paid = _financial_number(record["cashin"])
        if paid <= 0:
            continue
        distributed = _financial_number(record["cashout"])
        total_value = _financial_number(record["cashoutremainingvalue"])
        nav = total_value - distributed
        if "investmentmultiple" in table.columns:
            multiple = str(record["investmentmultiple"]).strip().replace("−", "-")
            if multiple.upper() not in {"N/M", "N/A", "NM", "NA", "", "NAN", "-", "—", "–"}:
                if not re.fullmatch(_MULTIPLE, multiple, re.I):
                    raise ValueError(f"Unrecognized CalPERS investment multiple: {fund}: {multiple}")
                number = _amount(multiple.lower().replace("x", ""))
                precision = len(multiple.split(".")[-1].rstrip("xX)")) if "." in multiple else 0
                if abs(total_value / paid - number) > 0.5 * 10 ** (-precision) + 2 / paid:
                    raise ValueError(f"CalPERS reported investment multiple does not reconcile: {fund}")
        rows.append({
            "Manager": manager, "Fund": fund, "Vintage": year,
            "Exposure Tier": "Disclosed PE holding",
            "Capital Committed": _financial_number(record["capitalcommitted"]),
            "Paid In Capital": paid, "Distributions": distributed,
            "NAV": nav, "Net IRR": _financial_number(record["netirr"], missing_ok=True),
            "Source As Of": as_of.isoformat(),
        })
    frame = pd.DataFrame(rows, columns=COLUMNS)
    validate_broad_pe_snapshot(frame, metadata={"cohort_scope": "broad_pe", "source_as_of": as_of.isoformat()})
    return as_of, frame.sort_values(["Vintage", "Manager", "Fund"], ascending=[False, True, True]).reset_index(drop=True)


def _fetch(url: str, *, timeout=25, limit=12_000_000) -> bytes:
    parsed = urlparse(url)
    allowed = {"www.sib.wa.gov", "www.calpers.ca.gov", "www3.calpers.ca.gov"}
    if parsed.scheme != "https" or parsed.hostname not in allowed or parsed.username or parsed.password:
        raise ValueError(f"Unapproved private-fund disclosure URL: {url}")
    request = Request(url, headers={"User-Agent": "AI Macro research refresh (public investment disclosures)"})
    with urlopen(request, timeout=timeout) as response:
        final = urlparse(response.geturl())
        if final.scheme != "https" or final.hostname not in allowed or final.username or final.password:
            raise ValueError(f"Unapproved private-fund disclosure redirect: {response.geturl()}")
        if (parsed.hostname == "www.sib.wa.gov") != (final.hostname == "www.sib.wa.gov"):
            raise ValueError("Private-fund disclosure redirect changed the publisher")
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Private-fund disclosure response exceeds the expected size")
    return content


def _existing(data_path: Path, metadata_path: Path) -> tuple[pd.DataFrame, dict]:
    try:
        metadata = json.loads(metadata_path.read_text())
        frame = pd.read_csv(data_path)
        validate_broad_pe_snapshot(frame, metadata=metadata)
        return frame, metadata
    except (OSError, ValueError, KeyError, TypeError):
        return pd.DataFrame(), {}


def _same_source(prior, metadata, data_path, hash_key, checksum) -> bool:
    return (not prior.empty and metadata.get(hash_key) == checksum
            and metadata.get("parser_version") == PRIVATE_CAPITAL_REFRESH_VERSION
            and metadata.get("snapshot_sha256") == hashlib.sha256(data_path.read_bytes()).hexdigest())


def _save_snapshot(frame, metadata, *, data_path, metadata_path) -> dict:
    as_of = validate_broad_pe_snapshot(frame, metadata=metadata)
    csv_bytes = frame[COLUMNS].to_csv(index=False).encode()
    metadata = dict(metadata, snapshot_sha256=hashlib.sha256(csv_bytes).hexdigest())
    prior, prior_meta = _existing(data_path, metadata_path)
    if not prior.empty:
        if as_of < pd.Timestamp(prior_meta["source_as_of"]):
            raise ValueError("Rejected a regressed private-fund report; retained newer records")
        if len(frame) < len(prior) * 0.6:
            raise ValueError("Private-fund coverage fell by more than 40%; retained prior records")
        unchanged_metadata = all(prior_meta.get(key) == metadata.get(key) for key in metadata if key != "retrieved_at_utc")
        if unchanged_metadata and data_path.read_bytes() == csv_bytes:
            return {"status": "checked_current", "source_as_of": metadata["source_as_of"], "rows": len(frame)}
    atomic_write_bundle(
        {data_path: csv_bytes,
         metadata_path: (json.dumps(metadata, indent=2) + "\n").encode()},
        transaction_key=data_path,
    )
    return {"status": "updated", "source_as_of": metadata["source_as_of"], "rows": len(frame)}


def _metadata(*, source_short, source_url, as_of) -> dict:
    return {
        "source": "Washington State Investment Board Private Equity IRR" if source_short == "WSIB" else "CalPERS Private Equity Program Fund Performance Review",
        "source_short": source_short, "source_url": source_url,
        "source_as_of": as_of.isoformat(), "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "cohort_scope": "broad_pe", "year_basis": "initial investment year",
        "parser_version": PRIVATE_CAPITAL_REFRESH_VERSION,
        "selection_method": f"All reported {source_short} private-equity fund holdings with an initial investment year of 2012 or later and positive paid-in capital; no manager- or sector-based filter.",
        "important_limitations": [
            "These are one pension investor's holdings, not an industry-wide fund-return estimate.",
            "Valuations are reported fund NAV, not transaction valuation multiples.",
            "Investment year reflects the reporting LP's first investment and may differ from fund vintage.",
        ] + (["CalPERS lists active partnerships; exited partnerships are excluded."] if source_short == "CalPERS" else []),
    }


def _refresh_wsib() -> dict:
    as_of, url = latest_report(_fetch(INDEX_URL).decode("utf-8"))
    content = _fetch(url, timeout=50)
    checksum = hashlib.sha256(content).hexdigest()
    prior, prior_meta = _existing(CSV_PATH, METADATA_PATH)
    if (_same_source(prior, prior_meta, CSV_PATH, "source_pdf_sha256", checksum)
            and prior_meta["source_as_of"] == as_of.isoformat()):
        return {"status": "checked_current", "source_as_of": as_of.isoformat(), "rows": len(prior)}
    frame = parse_report(content, as_of=as_of)
    metadata = _metadata(source_short="WSIB", source_url=url, as_of=as_of)
    metadata.update(index_url=INDEX_URL, source_pdf_sha256=checksum, fund_count=len(frame), manager_count=int(frame["Manager"].nunique()),
                    censored_irr=frame.attrs.get("censored_irr", {}),
                    reported_holding_rows=frame.attrs["reported_holding_rows"],
                    portfolio_control_differences=frame.attrs["portfolio_control_differences"],
                    extraction_mode=frame.attrs["extraction_mode"])
    return _save_snapshot(frame, metadata, data_path=CSV_PATH, metadata_path=METADATA_PATH)


def _refresh_calpers() -> dict:
    # The official printer-friendly report carries the same source table.
    # Try another official endpoint if transport, schema, or freshness fails.
    # urllib uses its verified default TLS context; never disable verification.
    errors = []
    for url in (CALPERS_PRINT_URL, CALPERS_URL):
        try:
            content = _fetch(url)
            checksum = hashlib.sha256(content).hexdigest()
            prior, prior_meta = _existing(CALPERS_CSV_PATH, CALPERS_METADATA_PATH)
            if _same_source(prior, prior_meta, CALPERS_CSV_PATH, "source_html_sha256", checksum):
                return {"status": "checked_current", "source_as_of": prior_meta["source_as_of"], "rows": len(prior)}
            as_of, frame = parse_calpers(content.decode("utf-8"))
            metadata = _metadata(source_short="CalPERS", source_url=url, as_of=as_of)
            metadata.update(fund_count=len(frame), manager_count=int(frame["Manager"].nunique()),
                            source_html_sha256=checksum)
            return _save_snapshot(frame, metadata, data_path=CALPERS_CSV_PATH,
                                  metadata_path=CALPERS_METADATA_PATH)
        except (URLError, ssl.SSLError, ValueError, OSError) as exc:
            errors.append((url, exc))
    if all(isinstance(exc, HTTPError) and exc.code in {401, 403} for _, exc in errors):
        raise errors[-1][1]
    raise ValueError("; ".join(f"{url}: {type(exc).__name__}: {exc}" for url, exc in errors))


def _retained_status() -> dict:
    try:
        realization = build_private_capital_realization()
    except (OSError, ValueError, KeyError, TypeError):
        return {"source": "", "source_url": "", "source_as_of": "", "rows": 0, "snapshot_signature": ""}
    funds = realization["funds"]
    metadata = realization["metadata"]
    return {
        "source": metadata.get("source_short", ""), "source_url": metadata.get("source_url", ""),
        "source_as_of": funds["Source As Of"].max().date().isoformat() if not funds.empty else "",
        "rows": len(funds),
        "snapshot_signature": hashlib.sha256(funds[COLUMNS].to_csv(index=False, date_format="%Y-%m-%d").encode()).hexdigest() if not funds.empty else "",
    }


def refresh_private_capital(*, force_refresh: bool = False, allow_live: bool = False) -> dict:
    """Check each provider independently; a blocked optional provider cannot discard good data."""
    report = {"source_mode": "retained", **_retained_status()}
    if not (force_refresh and allow_live and repository_writes_enabled()):
        return report
    providers = {}
    for name, refresh in (("WSIB", _refresh_wsib), ("CalPERS", _refresh_calpers)):
        try:
            providers[name] = refresh()
        except HTTPError as exc:
            providers[name] = {"status": "blocked" if exc.code in {401, 403} else "failed", "http_status": exc.code, "detail": f"{name}: HTTP {exc.code} {exc.reason}; retained prior records"}
        except Exception as exc:
            providers[name] = {"status": "failed", "detail": f"{name}: {type(exc).__name__}: {exc}"}
    successful = [row for row in providers.values() if row["status"] in {"updated", "checked_current"}]
    warnings = [row["detail"] for row in providers.values() if row.get("detail")]
    report.update(_retained_status())
    report.update(providers=providers, provider_warnings=warnings,
                  source_mode="live_refresh" if any(row["status"] == "updated" for row in successful) else "checked_current" if successful else "retained_fallback")
    if not successful:
        report["error"] = "; ".join(warnings)
    return report
