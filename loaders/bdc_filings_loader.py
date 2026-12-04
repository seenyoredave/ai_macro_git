"""Discover BDC quarterly filings and retain validated consolidated cost facts.

Cost-based nonaccrual ratios are not interchangeable with fair-value ratios.
Portfolio cost is acquired from structured XBRL facts. Human-readable
disclosures are consulted only for a nonaccrual ratio not tagged by the
issuer, or an independently reconciled structured nonaccrual table.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urljoin, urlparse
import re
import time
from decimal import Decimal, InvalidOperation
import numpy as np
import pandas as pd
import requests
from lxml import etree

from config.deployment import PROJECT_ROOT, repository_writes_enabled
from helpers.atomic_io import atomic_write_csv
from loaders.edgar_client import sec_headers, sec_ticker_headers, load_ticker_cik_map

HISTORY_PATH = PROJECT_ROOT / "data" / "private_credit_bdc_history.csv"
TICKERS = ("ARCC", "OBDC", "FSK", "GBDC", "CION")
COST_CONCEPTS = {"investmentsownedatcost", "investmentownedatcost", "investmentsatamortizedcost",
                 "totalinvestmentsatamortizedcost", "investmentsatcost", "totalinvestmentsatcost"}
NUM = r"\d[\d,]*(?:\.\d+)?"
PCT = r"(\d+(?:\.\d+)?)\s*%"
# Exact issuer extension observed in both original ARCC quarterly filings.
# The similarly named fair-value concept is deliberately excluded.
COST_RATIO_CONCEPTS = {"investmentownednonaccrualstatuspercentofcost"}
PRIMARY_STATEMENT_ANCHORS = {"us-gaap:assets", "us-gaap:liabilities"}


def _local(tag):
    return str(tag).split("}")[-1].split(":")[-1].lower()


def _clean(text):
    return re.sub(r"\s+", " ", str(text).replace("\u00a0", " ").replace("\u200b", "")).strip()


def _text(node):
    return _clean(" ".join(node.itertext()))


def _number(value):
    return float(value.replace(",", ""))


def _date_pattern(period):
    dt = pd.Timestamp(period)
    return rf"{dt.strftime('%B')}\s+0?{dt.day},?\s+{dt.year}"


def _root(content):
    root = etree.fromstring(content, etree.HTMLParser(recover=True, huge_tree=True))
    if root is None:
        raise ValueError("Empty SEC HTML document")
    return root


def _inline_candidates(root, period):
    contexts, units = {}, {}
    for node in root.iter():
        if _local(node.tag) == "context":
            children = list(node.iter())
            if any(_local(child.tag) in {"segment", "scenario", "explicitmember", "typedmember"} for child in children):
                continue
            instants = [str(child.text).strip() for child in children if _local(child.tag) == "instant"]
            if instants == [str(period)]:
                contexts[node.get("id")] = True
        elif _local(node.tag) == "unit":
            units[node.get("id")] = " ".join(str(child.text or "") for child in node.iter() if _local(child.tag) == "measure").lower()
    candidates = {"cost": [], "nonaccrual": [], "cost_facts": [], "statement_cost": []}
    # Locate primary statements by machine-readable balance-sheet concepts,
    # never by a printed heading, column position, or nearby prose. Only
    # needed to preserve the primary statement precision of rounded duplicates.
    statement_tables = {}
    for node in root.iter():
        if _local(node.tag) != "nonfraction" or node.get("contextref") not in contexts:
            continue
        concept = _local(node.get("name", ""))
        unit = units.get(node.get("unitref"), "")
        text = "".join(node.itertext()).replace(",", "").replace("%", "").strip()
        if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
            continue
        try:
            value = float(text) * 10 ** int(node.get("scale", "0"))
        except (ValueError, OverflowError):
            continue
        if node.get("sign") == "-":
            value = -value
        qualified = node.get("name", "").casefold()
        if concept in COST_CONCEPTS and unit in {"iso4217:usd", "usd"}:
            candidates["cost"].append(value / 1e6)
            # XBRL decimals describes accuracy in the original USD unit, not
            # the displayed number of digits. Repeated consolidated facts may
            # differ solely because one is rounded to millions.
            try:
                exact = Decimal(text).scaleb(int(node.get("scale", "0")))
                if node.get("sign") == "-":
                    exact = -exact
                accuracy = node.get("decimals", "")
                radius = (Decimal(0) if accuracy.upper() == "INF" else
                          Decimal("0.5").scaleb(-int(accuracy)))
                if not radius.is_finite() or radius < 0:
                    raise ValueError("Invalid XBRL accuracy")
            except (InvalidOperation, ValueError, OverflowError):
                exact, radius = None, None
            candidates["cost_facts"].append((qualified,
                                             node.get("contextref"), node.get("unitref"),
                                             exact, radius))
            # Standard, consolidated investment-cost facts on a statement
            # containing tagged consolidated assets and liabilities establish
            # the statement's reporting precision without a text parser.
            if qualified == "us-gaap:investmentownedatcost":
                tables = node.xpath('ancestor::table[1]')
                if tables:
                    table = tables[0]
                    key = (table, node.get("contextref"))
                    if key not in statement_tables:
                        statement_tables[key] = {
                            other.get("name", "").casefold()
                            for other in table.iter()
                            if _local(other.tag) == "nonfraction"
                            and other.get("contextref") == key[1]
                            and units.get(other.get("unitref"), "") in {"iso4217:usd", "usd"}
                        }
                    if PRIMARY_STATEMENT_ANCHORS <= statement_tables[key]:
                        candidates["statement_cost"].append(value / 1e6)
        if ((concept in COST_RATIO_CONCEPTS or
                ("nonaccrual" in concept and ("percentage" in concept or "percent" in concept)
                 and ("amortizedcost" in concept or "atcost" in concept)
                 and "fairvalue" not in concept and "debt" not in concept and "loan" not in concept))
                and unit in {"xbrli:pure", "pure"}):
            candidates["nonaccrual"].append(100 * value)
    return candidates


def _unique(values, field):
    unique = {round(float(v), 8) for v in values if np.isfinite(v)}
    if not unique:
        return None
    if len(unique) != 1:
        raise ValueError(f"Conflicting consolidated {field} facts")
    return unique.pop()


def _consolidated_inline_cost(candidates):
    """Resolve only documented rounding differences in the same XBRL fact.

    For different amounts, all tags must identify the same concept, context
    and unit; their declared accuracy intervals must overlap. A tagged
    primary-statement observation preserves the prior reporting precision.
    Otherwise use the unique most precise reported observation. Neither
    decision needs a printed heading or a visible balance-sheet label.
    A contradictory fact is never discarded to manufacture agreement.
    """
    values = sorted({round(float(v), 8) for v in candidates['cost'] if np.isfinite(v)})
    if len(values) <= 1:
        return values[0] if values else None
    facts = candidates['cost_facts']
    def reject(reason):
        raise ValueError(f"Conflicting consolidated inline XBRL cost facts {values}: {reason}")
    if not facts or any(v is None or r is None for _, _, _, v, r in facts):
        reject('missing declared accuracy')
    if len({(concept, context, unit) for concept, context, unit, _, _ in facts}) != 1:
        reject('different concept, reporting context or unit')
    lower = max(v-r for _, _, _, v, r in facts)
    upper = min(v+r for _, _, _, v, r in facts)
    if lower > upper:
        reject('declared rounding intervals do not overlap')
    best_radius = min(r for _, _, _, _, r in facts)
    most_precise = {v for _, _, _, v, r in facts if r == best_radius}
    if len(most_precise) != 1:
        reject('most precise values disagree')
    # The primary tagged statement, when present, preserves the historical
    # series' precision. If a publisher changes how it lays out its filing,
    # the valid most precise duplicate is still the identical financial fact.
    statement = _unique(candidates.get('statement_cost', []), 'tagged balance sheet cost')
    return statement if statement is not None else float(next(iter(most_precise)) / Decimal(1_000_000))


def _table_rows(table):
    return [_text(row) for row in table.xpath('.//tr') if row.xpath('ancestor::table[1]')[0] is table]


def _table_unit(table):
    # Units may be in the table heading or immediately before the balance sheet.
    # Inspect only nearby explicit units; never infer units from magnitude.
    # First rows, not footnotes or other figures farther down the page.
    rows = _table_rows(table)
    lead = ' '.join(rows[:8])
    unit_pattern = r"\b(?:dollars?\s+amounts?\s+in|dollars?\s+in|\$\s*in|amounts?\s+in|in)\s+(thousands|millions)\b"
    found = re.findall(unit_pattern, lead, re.I)
    if not found:
        previous = table.xpath('preceding::*[self::div or self::p or self::span][not(*)][not(ancestor::table)]')
        for element in reversed(previous[-80:]):
            text = _text(element)
            if len(text) > 250:
                continue
            found = re.findall(unit_pattern, text, re.I)
            if found:
                break
    units = set(v.lower() for v in found)
    if len(units) != 1:
        return None
    return 0.001 if units.pop() == 'thousands' else 1.0


def _period_is_first(header, period):
    dates = re.findall(r'\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{4}\b', header, re.I)
    return bool(dates and re.fullmatch(_date_pattern(period), dates[0], re.I))


def _obdc_table(root, period):
    costs, ratios = [], []
    for table in root.xpath('//table'):
        rows = _table_rows(table)
        for i, line in enumerate(rows):
            if not re.match(r'^Non[- ]accrual\s+', line, re.I):
                continue
            header = ' '.join(rows[:i])
            if not _period_is_first(header, period) or not re.search(r'Amortized\s+Cost\s+Percentage\s+Fair\s+value\s+Percentage', header, re.I):
                continue
            performing = next((r for r in rows[:i] if re.match(r'^Performing\s+', r, re.I)), None)
            total = next((r for r in rows[i+1:] if re.match(r'^Total\s+', r, re.I)), None)
            if performing is None or total is None:
                continue
            # Each row: current cost, cost %, fair value, fair-value %, then
            # prior-period equivalents. Dollar signs and % are separate cells.
            nums = [[_number(n) for n in re.findall(NUM, row)] for row in (performing, line, total)]
            if any(len(x) != 8 for x in nums):
                continue
            perf, non, tot = nums
            unit = _table_unit(table)
            if unit is None or tot[0] <= 0 or tot[2] <= 0:
                continue
            if abs(tot[1] - 100) > .01 or abs(tot[3] - 100) > .01:
                continue
            if abs(perf[0] + non[0] - tot[0]) > 2 or abs(perf[2] + non[2] - tot[2]) > 2:
                continue
            if abs(non[0] / tot[0] * 100 - non[1]) > .06 or abs(non[2] / tot[2] * 100 - non[3]) > .06:
                continue
            costs.append(tot[0] * unit)
            ratios.append(non[1])
    return _unique(costs, 'OBDC total cost'), _unique(ratios, 'OBDC cost-based nonaccrual')


def _narrative_ratio(root, period, ticker):
    date = _date_pattern(period)
    if ticker == 'ARCC':
        pattern = rf'As of\s+{date}(?:\s+and\s+[A-Za-z]+\s+\d{{1,2}},?\s+\d{{4}})?\s*,?(?:(?!\.\s+[A-Z]|As of\s)[^;]){{0,400}}?loans\s+on\s+non[- ]accrual\s+status\s+represented\s+{PCT}\s+of\s+the\s+total\s+investments\s+at\s+amortized\s+cost\b'
        group = 1
    elif ticker == 'GBDC':
        pattern = rf'As of\s+{date}\s*,?(?:(?!\.\s+[A-Z]|As of\s)[^;]){{0,400}}?non[- ]accrual\s+investments\s+as\s+a\s+percentage\s+of\s+total\s+investments\s+at\s+cost\s+and\s+fair\s+value\s+were\s+{PCT}\s+and\s+{PCT}\s*,?\s*respectively'
        group = 1
    elif ticker in {'FSK', 'CION'}:
        pattern = rf'As of\s+{date}\s*,?\s*investments\s+on\s+non[- ]accrual\s+status\s+(?:represented|amounted\s+to)\s+{PCT}\s+and\s+{PCT}\s+of\s+the\s+total\s+investment\s+portfolio\s+at\s+fair\s+value\s+and\s+amortized\s+cost\s*,?\s*respectively'
        group = 2
    else:
        return None
    text = _text(root)
    return _unique([float(m[group]) for m in re.finditer(pattern, text, re.I)], f'{ticker} narrative nonaccrual')


def _reconcile(primary, secondary, field, tolerance):
    if primary is not None and secondary is not None and abs(primary-secondary) > tolerance:
        raise ValueError(f"Conflicting {field} between validated sources")
    return primary if primary is not None else secondary


def _extract(content, *, period, ticker):
    root = _root(content)
    candidates = _inline_candidates(root, period)
    ratio = _unique(candidates['nonaccrual'], 'inline XBRL nonaccrual')
    # Evaluate structured facts before touching presentation-dependent code.
    # In particular, an unrecognized label or changed narrative must not
    # invalidate a complete, unambiguous XBRL disclosure.
    cost = _consolidated_inline_cost(candidates)
    if ratio is None:
        if ticker == 'OBDC':
            table_cost, ratio = _obdc_table(root, period)
            # The ratio's denominator is independently reconciled to the
            # consolidated tagged cost, whenever the publisher tags it.
            if cost is not None:
                _reconcile(cost, table_cost, 'OBDC cost', .001)
        else:
            ratio = _narrative_ratio(root, period, ticker)
    return cost, ratio


def parse_bdc_filing(content, *, period, ticker, source_url, filed, supplemental=None):
    """Validate a dated consolidated observation from a filing and optional exhibit.

    supplemental is a sequence of (SEC exhibit URL, filing date, HTML bytes).
    The filing and exhibit must independently refer to the same observation date.
    """
    period_date = pd.to_datetime(period, errors="coerce")
    filed_date = pd.to_datetime(filed, errors="coerce")
    today = pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()
    if pd.isna(period_date) or pd.isna(filed_date) or period_date > filed_date or filed_date > today:
        raise ValueError("Invalid SEC period or filing date")
    if ticker not in TICKERS:
        raise ValueError('Unknown BDC ticker')
    cost, ratio = _extract(content, period=period, ticker=ticker)
    cost_source = ratio_source = source_url
    ratio_filed = filed
    for exhibit_url, exhibit_filed, exhibit in supplemental or ():
        exhibit_date = pd.to_datetime(exhibit_filed, errors='coerce')
        if pd.isna(exhibit_date) or exhibit_date < period_date or exhibit_date > today:
            continue
        exhibit_cost, exhibit_ratio = _extract(exhibit, period=period, ticker=ticker)
        old_cost, old_ratio = cost, ratio
        cost = _reconcile(cost, exhibit_cost, 'filing/exhibit cost', .5)
        ratio = _reconcile(ratio, exhibit_ratio, 'filing/exhibit nonaccrual', .06)
        if old_cost is None and cost is not None:
            cost_source = exhibit_url
        if old_ratio is None and ratio is not None:
            ratio_source, ratio_filed = exhibit_url, exhibit_filed
    if cost is None or ratio is None:
        missing = ', '.join(k for k, v in [('cost', cost), ('nonaccrual at cost', ratio)] if v is None)
        raise ValueError(f"No unambiguous consolidated {missing} fact for {period}")
    if not 0 < cost < 1e6 or not 0 <= ratio <= 100:
        raise ValueError("BDC fact outside valid bounds")
    return {"Date": str(period), "Ticker": ticker, "Portfolio Cost ($mm)": cost,
            "Nonaccrual at Cost (%)": ratio, "Source URL": ratio_source,
            "Portfolio Cost Source URL": cost_source, "Filing Date": str(ratio_filed),
            "Retrieved At": pd.Timestamp.now(tz="UTC").isoformat(),
            "Source Type": "SEC 10-Q/10-K" if ratio_source == source_url and cost_source == source_url else "SEC periodic filing and earnings exhibit",
            "Extraction Status": "validated consolidated cost and nonaccrual"}


def _get(url):
    time.sleep(.15)
    response = requests.get(url, headers=sec_ticker_headers(), timeout=45)
    response.raise_for_status()
    return response.content


def _filing_url(cik, row):
    accession = str(row["accessionNumber"])
    document = str(row["primaryDocument"])
    if not re.fullmatch(r'\d{10}-\d{2}-\d{6}', accession) or not re.fullmatch(r"[A-Za-z0-9_.-]+", document):
        raise ValueError("Unrecognized SEC filing path")
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/"
    return base, base + document, base + accession + '-index.htm'


def _earnings_exhibits(filings, cik, period, filed):
    # Match earnings 8-Ks around the associated periodic filing, then let the
    # parser validate the quarter against the exhibit itself. No fixed URLs.
    if 'items' not in filings:
        return [], ['SEC submissions lacks 8-K item metadata']
    dates = pd.to_datetime(filings['filingDate'], errors='coerce')
    mask = (filings['form'].eq('8-K') & filings['items'].astype(str).str.contains(r'\b2\.02\b', regex=True)
            & dates.between(pd.Timestamp(period), pd.Timestamp(filed) + pd.Timedelta(days=7)))
    results, errors = [], []
    for _, row in filings.loc[mask].sort_values('filingDate', ascending=False).head(8).iterrows():
        try:
            base, _, index = _filing_url(cik, row)
            root = _root(_get(index))
            for tr in root.xpath('//tr'):
                cells = tr.xpath('./td')
                if not any(re.fullmatch(r'EX-99\.1', _text(cell), re.I) for cell in cells):
                    continue
                anchors = tr.xpath('.//a[@href]')
                if len(anchors) != 1:
                    continue
                url = urljoin(index, anchors[0].get('href'))
                p = urlparse(url)
                if not url.startswith(base) or p.hostname != 'www.sec.gov' or p.query or p.fragment or not re.fullmatch(r'[A-Za-z0-9_.-]+\.html?', p.path.rsplit('/',1)[-1], re.I):
                    continue
                results.append((url, row['filingDate'], _get(url)))
        except Exception as exc:
            errors.append(f'{type(exc).__name__}: {exc}')
    return results, errors


def refresh_bdc_filings(*, force_refresh=False, allow_live=False, path=None):
    target = Path(path or HISTORY_PATH)
    report = {"source_mode": "retained", "errors": {}, "updated_tickers": [], "updated_periods": []}
    if not (force_refresh and allow_live and repository_writes_enabled()):
        return report
    retained = pd.read_csv(target) if target.exists() else pd.DataFrame()
    history = retained.copy()
    try:
        cik_map = load_ticker_cik_map()
    except Exception as exc:
        report.update(source_mode="retained_fallback", errors={"discovery": f'{type(exc).__name__}: {exc}'})
        return report
    for ticker in TICKERS:
        try:
            cik = int(cik_map[ticker])
            time.sleep(0.15)
            response = requests.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=sec_headers(), timeout=20)
            response.raise_for_status()
            filings = pd.DataFrame(response.json()["filings"]["recent"])
            periodic = filings[filings["form"].isin(["10-Q", "10-K"])].sort_values(["reportDate", "filingDate"], ascending=False).drop_duplicates('reportDate')
            if periodic.empty:
                raise ValueError("No recent 10-Q/10-K found")
            existing = history[history["Ticker"].eq(ticker)] if not history.empty else pd.DataFrame()
            dates = set(pd.to_datetime(existing['Date']).dt.strftime('%Y-%m-%d')) if not existing.empty else set()
            # Fill any omitted periods since the first retained observation;
            # never overwrite an already retained reporting period.
            pending = periodic[periodic['reportDate'].gt(min(dates)) & ~periodic['reportDate'].isin(dates)] if dates else periodic.head(1)
            for _, row in pending.sort_values('reportDate').iterrows():
                period, filed = str(row['reportDate']), str(row['filingDate'])
                try:
                    _, url, _ = _filing_url(cik, row)
                    content = _get(url)
                    try:
                        parsed = parse_bdc_filing(content, period=period, ticker=ticker, source_url=url, filed=filed)
                    except ValueError as primary_error:
                        exhibits, errors = _earnings_exhibits(filings, cik, period, filed)
                        try:
                            parsed = parse_bdc_filing(content, period=period, ticker=ticker, source_url=url, filed=filed, supplemental=exhibits)
                        except ValueError as exc:
                            raise ValueError(f'{ticker} {period} {url}: {exc}; periodic filing: {primary_error}; earnings exhibit errors: {errors[:3]}') from exc
                    history = pd.concat([history, pd.DataFrame([parsed])], ignore_index=True)
                    if ticker not in report['updated_tickers']:
                        report['updated_tickers'].append(ticker)
                    report['updated_periods'].append(f'{ticker}:{period}')
                except Exception as exc:
                    report['errors'][f'{ticker}:{period}'] = f'{type(exc).__name__}: {exc}'
        except Exception as exc:
            report["errors"][ticker] = f"{type(exc).__name__}: {exc}"
    if report["updated_tickers"]:
        history = history.sort_values(["Date", "Ticker"]).drop_duplicates(["Date", "Ticker"], keep="last")
        atomic_write_csv(history, target)
    report["source_mode"] = "partial_refresh" if report["errors"] and report['updated_tickers'] else "retained_fallback" if report['errors'] else "live"
    return report
