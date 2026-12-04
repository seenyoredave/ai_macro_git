"""Discover BDC quarterly filings and retain validated consolidated cost facts.

Cost-based nonaccrual ratios are not interchangeable with fair-value ratios.
The issuer-specific narrative/table fallbacks supplement inline XBRL when a
registrant does not tag the consolidated ratio in its 10-Q or 10-K.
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
    candidates = {"cost": [], "nonaccrual": [], "cost_facts": []}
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
        if concept in COST_CONCEPTS and "usd" in unit:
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
            candidates["cost_facts"].append((node.get("name", "").casefold(),
                                             node.get("contextref"), node.get("unitref"),
                                             exact, radius))
        if ("nonaccrual" in concept and ("percentage" in concept or "percent" in concept)
                and ("amortizedcost" in concept or "atcost" in concept)
                and "fairvalue" not in concept and "debt" not in concept and "loan" not in concept
                and "pure" in unit):
            candidates["nonaccrual"].append(100 * value)
    return candidates


def _unique(values, field):
    unique = {round(float(v), 8) for v in values if np.isfinite(v)}
    if not unique:
        return None
    if len(unique) != 1:
        raise ValueError(f"Conflicting consolidated {field} facts")
    return unique.pop()


def _consolidated_inline_cost(candidates, visible_cost):
    """Resolve only documented rounding differences in the same XBRL fact.

    For different amounts, all tags must identify the same concept, context
    and unit; their declared accuracy intervals must overlap. The rounded
    balance-sheet total must independently match one of those reported facts.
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
    if visible_cost is None or not any(abs(visible_cost-v) < 1e-8 for v in values):
        reject('no independently matching consolidated balance-sheet total')
    best_radius = min(r for _, _, _, _, r in facts)
    most_precise = {v for _, _, _, v, r in facts if r == best_radius}
    if len(most_precise) != 1:
        reject('most precise values disagree')
    # Keep the balance-sheet precision already used in the retained series;
    # the higher-precision disclosure establishes that rounding is legitimate.
    return visible_cost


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


def _balance_cost(root, period, ticker):
    # Exact consolidated total line, not a loan subtotal or subsidiary holding.
    label = rf'^Total\s+investments\s*,?\s*at\s+fair\s+value\s*\(\s*amortized\s+cost\s*(?:of\s*|[—–-]\s*)?\$\s*({NUM})\s+and\s+\$\s*{NUM}\s*,?\s*respectively\s*\)'
    values = []
    for table in root.xpath('//table'):
        rows = _table_rows(table)
        for idx, row in enumerate(rows):
            match = re.match(label, row, re.I)
            if not match:
                # GBDC's earnings exhibit labels the consolidated total simply
                # Investments, at fair value (cost of ...), with no subtotals.
                if ticker != 'GBDC':
                    continue
                match = re.match(rf'^Investments\s*,?\s*at\s+fair\s+value\s*\(\s*cost\s+of\s+\$\s*({NUM})\s+and\s+\$\s*{NUM}\s*,?\s*respectively\s*\)', row, re.I)
                if not match:
                    continue
            if not _period_is_first(' '.join(rows[:idx]), period):
                continue
            # The consolidated balance sheet has assets and liabilities, unlike
            # a schedule of investments or portfolio company balance sheet.
            table_text = ' '.join(rows)
            if not re.search(r'\bTotal\s+assets\b', table_text, re.I) or not re.search(r'\bTotal\s+liabilities\b', table_text, re.I):
                continue
            unit = _table_unit(table)
            if unit is not None:
                values.append(_number(match[1]) * unit)
    return _unique(values, 'balance sheet cost')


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
    visible_cost = _balance_cost(root, period, ticker)
    visible_ratio = _narrative_ratio(root, period, ticker)
    if ticker == 'OBDC':
        table_cost, table_ratio = _obdc_table(root, period)
        visible_cost = _reconcile(visible_cost, table_cost, 'OBDC cost', .001)
        visible_ratio = _reconcile(visible_ratio, table_ratio, 'OBDC nonaccrual', .06)
    cost = _consolidated_inline_cost(candidates, visible_cost)
    return (_reconcile(cost, visible_cost, 'consolidated cost', .5),
            _reconcile(ratio, visible_ratio, 'cost-based nonaccrual', .06))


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
