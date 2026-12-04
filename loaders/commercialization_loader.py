"""Primary-disclosure commercialization ledger with dated release discovery.

The retained ledger contains observation history. Existing consumers receive
one latest observation per metric; undisclosed metrics keep their original
value, source and observation date. Discovery does not infer a disclosure from
news headlines, search snippets, or another metric's definition.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit, urlunsplit

import numpy as np
import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup

from config.deployment import repository_writes_enabled
from helpers.atomic_io import atomic_write_csv
from config.debug_config import debug_print

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data" / "commercialization"
LEDGER_PATH = DATA_DIR / "commercialization_ledger.csv"
MANIFEST_PATH = DATA_DIR / "source_manifest.csv"
BACKLOG_DEFINITION_START = date(2026, 3, 31)
BACKLOG_XBRL_NOTE = ("Google Cloud remaining performance obligations; SEC inline XBRL "
                     "us-gaap:RevenueRemainingPerformanceObligation, "
                     "us-gaap:StatementBusinessSegmentsAxis=goog:GoogleCloudMember. "
                     "Reporting coverage expanded in Q1 2026 to include contracts of one year or less.")
KEY_COLUMNS = ["Provider","Product / Scope","Pillar","Metric"]
COLUMNS = ["Provider","Product / Scope","Pillar","Metric","Value","Unit","Observation Date","Metric Type","Comparability Group","Source URL","Notes","Evidence Grade","Source Label","Retrieved"]
PARSER_CONTRACTS = {
    "openai_scale": (("OpenAI","ChatGPT","Reach","Weekly active users"),
                     ("OpenAI","ChatGPT","Paid demand","Consumer subscribers"),
                     ("OpenAI","ChatGPT for Work","Paid demand","Paying business users")),
    "openai_economics": (("OpenAI","Company","Revenue realization","Annualized revenue run rate"),
                         ("OpenAI","Company","Compute economics","Available compute")),
    "microsoft_ai_arr": (("Microsoft","AI business","Revenue realization","Annual revenue run rate"),
                         ("Microsoft","AI business","Revenue realization","Annual revenue run-rate growth")),
    "microsoft_copilot_seats": (("Microsoft","Microsoft 365 Copilot","Paid demand","Paid seats"),),
    "alphabet_q2": (("Alphabet","Google Cloud","Revenue realization","Backlog"),
                    ("Alphabet","Google Cloud","Revenue realization","Revenue growth"),
                    ("Alphabet","Gemini Enterprise","Enterprise adoption","Fortune 100 using product")),
    "alphabet_q4": (("Alphabet","Gemini App","Reach","Monthly active users"),
                    ("Alphabet","Gemini Enterprise","Paid demand","Paid seats"),
                    ("Alphabet","Gemini","Compute economics","Serving unit-cost reduction"),
                    ("Alphabet","Company","Capital burden","2026 CapEx midpoint")),
}
DISCOVERY_INDEXES = {
    "OpenAI": ("https://openai.com/news/company-announcements/", "https://openai.com/news/", "https://openai.com/news/ai-adoption/", "https://openai.com/news/rss.xml"),
    "Alphabet": ("https://blog.google/alphabet/", "https://blog.google/company-news/inside-google/message-ceo/", "https://abc.xyz/investor/earnings/"),
    "Microsoft": ("https://www.microsoft.com/en-us/investor/earnings/",),
}
_HOSTS = {"OpenAI": {"openai.com", "www.openai.com"}, "Alphabet": {"abc.xyz", "www.abc.xyz", "blog.google", "www.sec.gov"}, "Microsoft": {"www.microsoft.com", "microsoft.com"}}
_NUM = r"([\d,]+(?:\.\d+)?)"
_QUAL = r"(?:more than\s+|over\s+|nearly\s+|approximately\s+|about\s+|~\s*)?"
_HEADERS = {"User-Agent": "ai-macro-commercialization/1.2", "Accept": "text/html,application/xhtml+xml,application/xml,application/rss+xml"}


def _load_csv(path: Path) -> pd.DataFrame:
    if not path.exists() or not path.stat().st_size:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except Exception as exc:
        debug_print(f"Commercialization retained load failed {path.name} -> {exc}")
        return pd.DataFrame()


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame(columns=COLUMNS)
    output = frame.copy()
    for column in COLUMNS:
        if column not in output.columns:
            output[column] = np.nan
    output["Value"] = pd.to_numeric(output["Value"], errors="coerce")
    output["Observation Date"] = pd.to_datetime(output["Observation Date"], errors="coerce", format="mixed").dt.date.astype("string")
    # Preserve dated observations and competing primary disclosures. The latter
    # are not silently substituted for an existing observation of that period.
    return (output[COLUMNS].dropna(subset=["Provider","Metric"])
            .drop_duplicates(KEY_COLUMNS + ["Observation Date","Source URL"], keep="last")
            .sort_values(KEY_COLUMNS + ["Observation Date","Source URL"], kind="stable", na_position="first").reset_index(drop=True))


def _is_structured_backlog(row: dict) -> bool:
    return (tuple(row.get(c) for c in KEY_COLUMNS) == PARSER_CONTRACTS["alphabet_q2"][0]
            and str(row.get("Notes", "")) == BACKLOG_XBRL_NOTE
            and urlsplit(str(row.get("Source URL", ""))).hostname == "www.sec.gov")


def _latest(history: pd.DataFrame) -> pd.DataFrame:
    # On the same date prefer the segment-tagged financial statement fact to
    # a rounded earnings disclosure, while retaining both original sources.
    ranked = history.assign(_structured=[_is_structured_backlog(r) for r in history.to_dict("records")])
    return (ranked.sort_values(["Observation Date", "_structured"], kind="stable", na_position="first")
            .drop(columns="_structured")
            .drop_duplicates(KEY_COLUMNS, keep="last")
            .sort_values(["Pillar","Provider","Product / Scope","Metric"], kind="stable").reset_index(drop=True))


def _canonical_url(provider: str, url: str) -> str:
    parsed = urlsplit(str(url))
    if parsed.scheme != "https" or parsed.hostname not in _HOSTS[provider] or parsed.username or parsed.password:
        return ""
    if provider == "Alphabet" and parsed.hostname == "www.sec.gov" and not re.fullmatch(
        r"/Archives/edgar/data/1652044/\d{18}/goog-\d{8}\.htm", parsed.path, re.I
    ):
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _page(provider: str, url: str):
    if not _canonical_url(provider, url):
        raise ValueError(f"Source not on {provider} primary domain")
    headers = _HEADERS
    if urlsplit(url).hostname == "www.sec.gov":
        from loaders.edgar_client import sec_ticker_headers
        headers = {**sec_ticker_headers(), "Accept": "text/html,application/xhtml+xml"}
    response = requests.get(url, timeout=30, headers=headers)
    response.raise_for_status()
    final_url = _canonical_url(provider, response.url)
    if not final_url:
        raise ValueError(f"{provider} source redirected outside primary domain")
    return BeautifulSoup(response.content, "xml" if urlsplit(final_url).path.endswith(".xml") else "html.parser"), final_url


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).translate(str.maketrans({"\u2011":"-", "\u2013":"-", "\u2014":"-", "\u2019":"'", "\u00a0":" "}))).strip()


def _text(soup, *, alphabet_blog: bool = False) -> str:
    for element in soup(["script", "style", "noscript", "nav", "footer"]):
        element.decompose()
    body = soup.find("article") or soup.find("main") or soup
    text = body.get_text(" ", strip=True)
    if alphabet_blog:
        # Only explicit app/MAU statements in publisher-provided alt text on
        # the validated earnings article. Never infer MAU from generic users.
        for image in body.find_all("img", alt=True):
            alt = _clean(image.get("alt", ""))
            if re.search(r"\bGemini App\b", alt, re.I) and re.search(r"monthly active users", alt, re.I):
                text += " " + alt
    return _clean(text)


def _number(text: str, pattern: str, *, scale: float = 1.0) -> float | None:
    # Repeated identical disclosures (prepared remarks + Q&A) are fine;
    # conflicting numbers are ambiguous and must not be silently selected.
    values = {float(match.group(1).replace(",", "")) * scale for match in re.finditer(pattern, text, re.I)}
    return next(iter(values)) if len(values) == 1 else None


def _first(text: str, *patterns: str, scale: float = 1.0) -> float | None:
    for pattern in patterns:
        value = _number(text, pattern, scale=scale)
        if value is not None:
            return value
    return None


def _million_values(text: str, prefix: str, suffix: str) -> set[float]:
    values = set()
    for match in re.finditer(prefix + _QUAL + r"(" + _NUM[1:-1] + r"|one)\s*(million|billion|[MB])\+?\s*" + suffix, text, re.I):
        number = 1.0 if match[1].casefold() == "one" else float(match[1].replace(",", ""))
        values.add(number * (1000 if match[2].casefold() in {"billion","b"} else 1))
    return values


def _million(text: str, prefix: str, suffix: str) -> float | None:
    values = _million_values(text, prefix, suffix)
    return next(iter(values)) if len(values) == 1 else None


def _parse_contract(key: str, text: str) -> dict[tuple[str,str,str,str], float | None]:
    """Metric-specific contracts: no cross-population or cross-unit substitution."""
    text = _clean(text)
    if key == "openai_scale":
        # Restrict WAU to ChatGPT, not Codex, another product, or all OpenAI products.
        weekly = _million(text, r"\bChatGPT\b[^.!?]{0,120}?(?:with|has|reaches|to|available to|serves)\s+", r"weekly active users\b")
        if weekly is None:
            weekly = _million(text, r"\bChatGPT\b[^.!?]{0,55}?\s", r"weekly active users\b")
        # 'Consumers/subscribers' and 'business users' are distinct from organizations.
        subscribers = _million(text, r"", r"consumer subscribers\b")
        if subscribers is None and weekly is not None:
            subscribers = _million(text, r"\band\s+", r"subscribers\b")
        return dict(zip(PARSER_CONTRACTS[key], (weekly, subscribers, _million(text, r"", r"paying business users\b"))))
    if key == "openai_economics":
        # Values are parsed by explicit reporting year in _annual_openai_facts.
        # Keep this legacy helper's dictionary shape for internal callers.
        observations = _annual_openai_facts(text)
        return {metric: next((value for k, value, _ in reversed(observations) if k == metric), None)
                for metric in PARSER_CONTRACTS[key]}
    if key == "microsoft_ai_arr":
        arr = _first(text, r"(?:our\s+)?AI business[^.!?]{0,90}?annual revenue run rate (?:of\s+)?\$\s*" + _NUM + r"\s+billion",
                     r"AI business[^.!?]{0,90}?\$\s*" + _NUM + r"\s+billion (?:in )?annual revenue run rate")
        growth = _number(text, r"AI business[^.!?]{0,130}?annual revenue run rate[^.!?]{0,100}?(?:growing|up)\s+" + _NUM + r"\s*%\s+year-over-year")
        return dict(zip(PARSER_CONTRACTS[key], (arr, growth)))
    if key == "microsoft_copilot_seats":
        # Both forms occur in Microsoft's FY26 Q4 primary releases. Do not
        # infer paid seats from commercial M365, E7, or GitHub user counts.
        values = _million_values(text, r"\bMicrosoft 365 Copilot\s+(?:has\s+|now\s+)*(?:reached|surpassed|has)\s+", r"paid seats\b")
        values |= _million_values(text, r"(?<![\w.])", r"paid Microsoft 365 Copilot seats\b")
        return {PARSER_CONTRACTS[key][0]: next(iter(values)) if len(values) == 1 else None}
    if key == "alphabet_q2":
        backlog = _first(text, r"(?:Google )?Cloud(?:'s)? backlog (?:grew to|was|reached|increased to)\s+\$" + _NUM + r"\s+billion",
                         r"(?:Google )?Cloud[^.!?]{0,90}?backlog grew[^.!?]{0,50}?to\s+\$" + _NUM + r"\s+billion",
                         r"\bCloud[^.!?]{0,130}?\.\s*Backlog grew[^.!?]{0,50}?to\s+\$" + _NUM + r"\s+billion")
        growth = _first(text, r"(?:Google )?Cloud revenues? (?:grew|were up|was up|up|increased)\s+" + _NUM + r"\s*%",
                        r"(?:Google )?Cloud[^.!?]{0,65}?revenues? growing\s+" + _NUM + r"\s*%")
        fortune = _first(text, _QUAL + _NUM + r"%\s+of the Fortune 100 (?:use|using) Gemini Enterprise",
                         r"\bGemini Enterprise\b[^.!?]{0,110}?\bwith\s+" + _QUAL + _NUM + r"%\s+of the Fortune 100 using it\b")
        return dict(zip(PARSER_CONTRACTS[key], (backlog, growth, fortune)))
    if key == "alphabet_q4":
        mau = _million(text, r"\bGemini app\b[^.!?]{0,65}?(?:has|with|reached|now has)\s+", r"monthly active users\b")
        if mau is None:
            mau = _million(text, r"\bGemini app\s*\(\s*", r"monthly active users\b")
        seats = _million(text, r"", r"paid seats of Gemini Enterprise\b")
        # The retained cost reduction is a 2025-specific metric and capex is
        # explicitly 2026 guidance. Do not mix other reference years.
        cost = _number(text, r"lower Gemini serving unit costs by\s+" + _NUM + r"%")
        capex = None
        match = re.search(r"(?:full[- ]year\s+)?2026 CapEx[^.!?]{0,90}?(?:range of|range|between|in the range of)\s+\$" + _NUM + r"\s*(?:billion\s*)?(?:to|and|-)\s*\$?" + _NUM + r"\s+billion", text, re.I)
        if match:
            low, high = [float(value.replace(",", "")) for value in match.groups()]
            if 0 < low <= high:
                capex = (low + high) / 2
        return dict(zip(PARSER_CONTRACTS[key], (mau, seats, cost, capex)))
    return {}


def _annual_openai_facts(text: str):
    """Only explicitly dated annual company ARR / available-compute disclosures."""
    text = _clean(text)
    arr_key, compute_key = PARSER_CONTRACTS["openai_economics"]
    facts = {}
    # The annual series must be introduced as company ARR/revenue run rate or
    # available compute, and must contain an explicit reference year. This is
    # deliberately narrower than extracting any monetary value from a blog.
    for key, anchor, pattern in (
        (arr_key, r"(?:\b(?:our|company(?:-wide)?|OpenAI(?:'s)?)\s+(?:ARR|annual(?:ized)? revenue run rate)\b|\brevenue followed the same curve\b)", r"\$" + _NUM + r"\s*(?:B|billion)\+?\s*(?:ARR\s+)?in\s+(20\d{2})\b"),
        (compute_key, r"\b(?:available compute|compute grew)\b", r"~?" + _NUM + r"\s+GW\s+in\s+(20\d{2})\b"),
    ):
        for match in re.finditer(anchor + r"[^.!?]{0,1000}", text, re.I):
            segment = match[0]
            for item in re.finditer(pattern, segment, re.I):
                y = int(item[2])
                when = date(y,12,31)
                if when > date.today():
                    continue
                facts.setdefault((key, when), set()).add(float(item[1].replace(",", "")))
        # Decimals introduce periods; a bounded fallback uses sentence-like
        # boundaries that do not split decimal numbers.
        for match in re.finditer(anchor + r"(?:(?![.!?]\s+[A-Z])[^!?]){0,1000}", text, re.I):
            for item in re.finditer(pattern, match[0], re.I):
                when = date(int(item[2]),12,31)
                if when <= date.today():
                    facts.setdefault((key, when), set()).add(float(item[1].replace(",", "")))
    return [(key, next(iter(values)), when) for (key, when), values in sorted(facts.items(), key=lambda item: item[0][1]) if len(values)==1]


def _publisher_date(soup) -> date | None:
    for attr, names in (("property", ("article:published_time",)), ("name", ("datePublished", "pubdate", "publish-date")), ("itemprop", ("datePublished",))):
        for name in names:
            for tag in soup.find_all(attrs={attr: name}):
                value = tag.get("content") or tag.get("datetime")
                parsed = pd.to_datetime(value, errors="coerce")
                if pd.notna(parsed) and parsed.date() <= date.today():
                    return parsed.date()
    import json
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            obj = json.loads(tag.string or tag.get_text())
        except (ValueError, TypeError):
            continue
        items = obj if isinstance(obj, list) else [obj]
        for item in items:
            if not isinstance(item, dict):
                continue
            for entry in [item, *(item.get("@graph") or [])]:
                if isinstance(entry, dict) and entry.get("datePublished"):
                    parsed = pd.to_datetime(entry["datePublished"], errors="coerce")
                    if pd.notna(parsed) and parsed.date() <= date.today():
                        return parsed.date()
    for tag in soup.find_all("time"):
        parsed = pd.to_datetime(tag.get("datetime") or tag.get_text(" ", strip=True), errors="coerce")
        if pd.notna(parsed) and parsed.date() <= date.today():
            return parsed.date()
    # Visible publication dates are often rendered without a <time> tag.
    head = _clean((soup.find("article") or soup.find("main") or soup).get_text(" ", strip=True))[:750]
    match = re.search(r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{1,2},\s+20\d{2}\b", head)
    if match:
        parsed = pd.to_datetime(match[0], errors="coerce")
        if pd.notna(parsed) and parsed.date() <= date.today():
            return parsed.date()
    return None


def _quarter_end(year: int, quarter: int) -> date:
    month = quarter * 3
    return date(year, month, monthrange(year, month)[1])


def _release_period(provider: str, url: str, text: str) -> date | None:
    if provider == "Alphabet":
        host = urlsplit(url).hostname
        if host == "www.sec.gov":
            match = re.search(r"/goog-(20\d{2})(\d{2})(\d{2})\.htm$", url, re.I)
            if not match:
                return None
            try:
                period = date(*map(int, match.groups()))
            except ValueError:
                return None
            if period.month not in (3, 6, 9, 12) or period != _quarter_end(period.year, period.month // 3):
                return None
            # The filing identity and the explicitly dated backlog statement
            # both must agree; the latter is checked by _sec_backlog.
            if not re.search(r"Alphabet\s+Inc\.?", text, re.I):
                return None
            return period
        if host == "blog.google":
            match = re.search(r"/alphabet-earnings-q([1-4])-(20\d{2})/?$", url, re.I)
            if not match:
                return None
            q, y = map(int, match.groups())
        else:
            match = re.search(r"/(20\d{2})-Q([1-4])-Earnings-Call(?:-|/)", url, re.I)
            if not match:
                return None
            y, q = map(int, match.groups())
        if not (re.search(rf"\b(?:{y}\s+Q{q}|Q{q}\s+{y})\s+Earnings Call\b", text, re.I)
                or re.search(rf"\b{('First','Second','Third','Fourth')[q-1]} Quarter {y} Earnings", text, re.I)):
            return None
        return _quarter_end(y, q)
    if provider == "Microsoft":
        match = re.search(r"(?:fy-|fy)(20\d{2})[-/]q([1-4])|earnings-fy-(20\d{2})-q([1-4])", url, re.I)
        if not match:
            return None
        y, q = (int(match[1] or match[3]), int(match[2] or match[4]))
        period = _quarter_end(y - 1, q + 2) if q <= 2 else _quarter_end(y, q - 2)
        # Confirm the fiscal period from the publisher's actual release content.
        if not (re.search(rf"\bFY\s*{str(y)[-2:]}\s*Q{q}\b", text, re.I)
                or re.search(rf"Fiscal Year {y} {('First','Second','Third','Fourth')[q-1]} Quarter", text, re.I)
                or re.search(rf"quarter ended {period.strftime('%B')}\s+{period.day},\s+{period.year}", text, re.I)):
            return None
        return period
    return None


def _microsoft_urls() -> list[str]:
    today = date.today()
    periods = sorted((_quarter_end(y, q) for y in range(today.year - 1, today.year + 1) for q in range(1,5) if _quarter_end(y,q) <= today), reverse=True)[:4]
    urls = []
    for period in periods:
        fiscal_year = period.year + int(period.month >= 7)
        fiscal_q = {9:1,12:2,3:3,6:4}[period.month]
        urls.extend([f"https://www.microsoft.com/en-us/investor/earnings/FY-{fiscal_year}-Q{fiscal_q}/press-release-webcast",
                     f"https://www.microsoft.com/en-us/investor/events/fy-{fiscal_year}/earnings-fy-{fiscal_year}-q{fiscal_q}"])
    return urls


def _alphabet_sec_urls() -> list[str]:
    """Discover the issuer's latest filed 10-Q/10-K from SEC submissions."""
    from loaders.edgar_client import sec_headers
    response = requests.get("https://data.sec.gov/submissions/CIK0001652044.json",
                            timeout=30, headers=sec_headers())
    response.raise_for_status()
    payload = response.json()
    if str(payload.get("cik", "")).lstrip("0") != "1652044":
        raise ValueError("SEC submissions issuer mismatch")
    recent = payload["filings"]["recent"]
    keys = ("form", "reportDate", "accessionNumber", "primaryDocument")
    if len({len(recent[key]) for key in keys}) != 1:
        raise ValueError("SEC submissions columns have different lengths")
    records = []
    for form, reported, accession, document in zip(*(recent[key] for key in keys)):
        if form not in {"10-Q", "10-K"} or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", reported):
            continue
        period = date.fromisoformat(reported)
        if period > date.today() or document != "goog-" + reported.replace("-", "") + ".htm":
            continue
        accession = accession.replace("-", "")
        if not re.fullmatch(r"\d{18}", accession):
            continue
        records.append((period, f"https://www.sec.gov/Archives/edgar/data/1652044/{accession}/{document}"))
    if not records:
        raise ValueError("No eligible Alphabet 10-Q/10-K discovered")
    return [url for _, url in sorted(records, reverse=True)[:4]]


def _sec_filing_period(url: str) -> date | None:
    if not _canonical_url("Alphabet", url) or urlsplit(url).hostname != "www.sec.gov":
        return None
    match = re.search(r"/goog-(20\d{2})(\d{2})(\d{2})\.htm$", url, re.I)
    if not match:
        return None
    try:
        period = date(*map(int, match.groups()))
    except ValueError:
        return None
    if period.month not in (3, 6, 9, 12) or period != _quarter_end(period.year, period.month // 3):
        return None
    return period if period <= date.today() else None


def _sec_backlog(soup, period: date) -> float | None:
    """Read Alphabet's segment-qualified RPO fact from inline XBRL.

    SEC R41 financial detail reports for 2026 Q1/Q2/Q3 establish the exact
    concept, segment dimension and values (462.3, 513.9, 560.8 billion USD).
    Only the issuer's specified reporting instant and single Cloud dimension
    are eligible. Consolidated, related-party and prior-year facts cannot
    substitute for the segment. No filing narrative is parsed.
    """
    if period < BACKLOG_DEFINITION_START:
        return None
    def text(node):
        return node.get_text(strip=True) if node else ""
    contexts = {}
    for node in soup.find_all("xbrli:context"):
        identity = node.find("xbrli:identifier")
        if not node.get("id") or not identity or text(identity).lstrip("0") != "1652044":
            continue
        if str(identity.get("scheme", "")).rstrip("/").casefold() not in {"http://www.sec.gov/cik", "https://www.sec.gov/cik"}:
            continue
        if [text(t) for t in node.find_all("xbrli:instant")] != [period.isoformat()]:
            continue
        if node.find(["xbrli:startdate", "xbrli:enddate", "xbrldi:typedmember", "xbrli:scenario"]):
            continue
        dims = [(str(m.get("dimension", "")).casefold(), text(m).casefold())
                for m in node.find_all("xbrldi:explicitmember")]
        if dims == [("us-gaap:statementbusinesssegmentsaxis", "goog:googlecloudmember")]:
            contexts[node.get("id")] = "cloud"
        elif not dims and not node.find("xbrli:segment"):
            contexts[node.get("id")] = "total"
    units = {node.get("id") for node in soup.find_all("xbrli:unit")
             if node.get("id") and [text(m).casefold() for m in node.find_all("xbrli:measure")] == ["iso4217:usd"]
             and not node.find("xbrli:divide")}
    values = {"cloud": set(), "total": set()}
    for node in soup.find_all("ix:nonfraction"):
        if str(node.get("name", "")).casefold() != "us-gaap:revenueremainingperformanceobligation":
            continue
        scope = contexts.get(node.get("contextref"))
        if not scope or node.get("unitref") not in units or str(node.get("xsi:nil", "")).lower() in {"true", "1"}:
            continue
        # The SEC US-dollar inline facts use dot-decimal numeric formats.
        # Accept a plain numeric fact or the standard dot-decimal transform;
        # reject other transforms instead of guessing their decimal convention.
        fmt = str(node.get("format", "")).casefold()
        if fmt and fmt.split(":")[-1] not in {"num-dot-decimal", "numdotdecimal"}:
            raise ValueError("Unexpected Alphabet RPO numeric transform")
        raw = text(node).replace("\u00a0", "").replace(" ", "")
        if (not re.fullmatch(r"[+]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", raw)
                or node.get("sign") == "-"):
            raise ValueError("Invalid signed/numeric Alphabet RPO fact")
        try:
            scale = int(node.get("scale", "0"))
            if not -12 <= scale <= 12:
                raise ValueError("Invalid Alphabet RPO scale")
            value = Decimal(raw.replace(",", "")).scaleb(scale)
        except (InvalidOperation, ValueError, OverflowError) as exc:
            raise ValueError("Invalid Alphabet RPO amount") from exc
        values[scope].add(value)
    if not values["cloud"]:
        return None
    if len(values["cloud"]) != 1 or len(values["total"]) != 1:
        raise ValueError("Ambiguous or missing segment/consolidated Alphabet RPO facts")
    cloud, total = next(iter(values["cloud"])), next(iter(values["total"]))
    if not Decimal(0) < cloud <= total:
        raise ValueError("Alphabet Cloud RPO exceeds consolidated RPO or is nonpositive")
    return float(cloud / Decimal(1_000_000_000))


def _alphabet_sort_key(url: str) -> tuple[int, int]:
    path = urlsplit(url).path
    match = re.search(r"/(20\d{2})-Q([1-4])-", path, re.I)
    if match:
        return tuple(map(int, match.groups()))
    match = re.search(r"/alphabet-earnings-q([1-4])-(20\d{2})/?$", path, re.I)
    if match:
        return int(match[2]), int(match[1])
    match = re.search(r"/goog-(20\d{2})(\d{2})\d{2}\.htm$", path, re.I)
    return (int(match[1]), int(match[2]) // 3) if match else (0, 0)


def _discover(provider: str) -> tuple[list[str], list[str]]:
    urls = []
    errors = []
    for index in DISCOVERY_INDEXES[provider]:
        try:
            soup, base = _page(provider, index)
            candidates = [tag.get("href") for tag in soup.find_all("a", href=True)]
            candidates += [tag.get_text(strip=True) for tag in soup.find_all("link") if tag.get_text(strip=True).startswith("https://")]
            # Embedded links may live in a publisher's JSON rather than anchors.
            if provider == "Alphabet":
                html = str(soup).replace(r"\/", "/")
                candidates += re.findall(r"(?:https://abc\.xyz)?/investor/events/event-details/[^\s\"'<>\\]+?/(?:default\.aspx)?", html, re.I)
            for href in candidates:
                url = _canonical_url(provider, urljoin(base, str(href or "")))
                path = urlsplit(url).path if url else ""
                if provider == "OpenAI" and re.fullmatch(r"/index/[a-z0-9-]+/?", path, re.I):
                    urls.append(url)
                elif provider == "Alphabet" and (re.search(r"/20\d{2}-Q[1-4]-Earnings-Call-", path, re.I) or re.search(r"/alphabet-earnings-q[1-4]-20\d{2}/?$", path, re.I)):
                    urls.append(url)
                elif provider == "Microsoft" and re.search(r"/(?:press-release-webcast|earnings-fy-20\d{2}-q[1-4])/?$", path, re.I):
                    urls.append(url)
        except Exception as exc:
            errors.append(f"{index}: {type(exc).__name__}: {exc}")
    if provider == "Microsoft":
        urls = _microsoft_urls() + urls
    sec_urls = []
    if provider == "Alphabet":
        # The publisher uses a stable quarter/year slug. Probe the last four
        # completed quarters to recover releases displaced from its news index.
        # The actual article must confirm its quarter; a guessed URL is not evidence.
        periods = sorted((_quarter_end(y, q) for y in range(date.today().year - 1, date.today().year + 1)
                          for q in range(1, 5) if _quarter_end(y, q) <= date.today()), reverse=True)[:4]
        urls.extend(f"https://blog.google/company-news/inside-google/message-ceo/alphabet-earnings-q{d.month // 3}-{d.year}/"
                    for d in periods)
        try:
            sec_urls = [url for url in _alphabet_sec_urls()
                        if (period := _sec_filing_period(url)) and period >= BACKLOG_DEFINITION_START]
        except Exception as exc:
            errors.append(f"Alphabet SEC submissions: {type(exc).__name__}: {exc}")
    # Preserve source order, cap requests, and canonicalize equivalent variants.
    unique = list(dict.fromkeys(url.rstrip("/") for url in urls))
    if provider == "Alphabet":
        unique.sort(key=_alphabet_sort_key, reverse=True)
        # Preserve the total request budget; reserve capacity for all recent
        # eligible filed quarters before considering presentation pages.
        structured = list(dict.fromkeys(sec_urls))
        unique = structured + [url for url in unique if url not in structured]
    return unique[:24 if provider == "OpenAI" else 12], errors


def _summary(ledger: pd.DataFrame) -> dict:
    def value(provider: str, metric: str):
        rows = ledger.loc[ledger["Provider"].eq(provider) & ledger["Metric"].eq(metric), "Value"]
        return float(rows.iloc[-1]) if not rows.empty and pd.notna(rows.iloc[-1]) else np.nan
    return {
        "openai_weekly_users_m": value("OpenAI","Weekly active users"),
        "openai_subscribers_m": value("OpenAI","Consumer subscribers"),
        "openai_subscriber_share_pct": value("OpenAI","Implied subscriber share"),
        "openai_arr_b": value("OpenAI","Annualized revenue run rate"),
        "microsoft_ai_arr_b": value("Microsoft","Annual revenue run rate"),
        "microsoft_ai_arr_growth_pct": value("Microsoft","Annual revenue run-rate growth"),
        "alphabet_gemini_mau_m": value("Alphabet","Monthly active users"),
        "alphabet_cloud_backlog_b": value("Alphabet","Backlog"),
        "alphabet_serving_cost_reduction_pct": value("Alphabet","Serving unit-cost reduction"),
        "providers": int(ledger["Provider"].nunique()) if not ledger.empty else 0,
        "metrics": int(len(ledger)),
        "latest_date": str(ledger["Observation Date"].dropna().max()) if not ledger.empty and ledger["Observation Date"].notna().any() else None,
    }


def _retained_only_metrics(ledger: pd.DataFrame) -> list[str]:
    refreshable = {key for contract in PARSER_CONTRACTS.values() for key in contract}
    retained = set(tuple(row[column] for column in KEY_COLUMNS) for row in ledger.to_dict(orient="records")) if not ledger.empty else set()
    return [" / ".join(map(str, key)) for key in sorted(retained - refreshable)]


def _refresh_history(history: pd.DataFrame, manifest: pd.DataFrame):
    latest = _latest(history)
    templates = {tuple(row[c] for c in KEY_COLUMNS):row for row in latest.to_dict("records")}
    old_rows = history.to_dict("records")
    new_rows, errors, reports = [], {}, {}
    today = date.today().isoformat()
    for provider in DISCOVERY_INDEXES:
        candidate_urls, discovery_errors = _discover(provider)
        discovered = set(candidate_urls)
        # Existing ledger URLs include the correct original business-user
        # disclosure; don't try extracting it from an unrelated pinned release.
        known = {url for row in latest.to_dict("records") if row["Provider"] == provider and (url := _canonical_url(provider, str(row.get("Source URL", ""))))}
        known |= {url for row in manifest.to_dict("records") if row.get("Provider") == provider and (url := _canonical_url(provider, str(row.get("Source URL", ""))))}
        urls = list(dict.fromkeys(url.rstrip("/") for url in [*candidate_urls, *sorted(known)]))
        # SEC accession-specific documents are immutable; a different filing
        # accession is a different URL and remains eligible. A verified fact
        # already in the ledger is sufficient to avoid fetching it again.
        structured_receipts = {
            _canonical_url(provider, str(row.get("Source URL", ""))).rstrip("/"): row
            for row in old_rows if provider == "Alphabet" and _is_structured_backlog(row)
            and pd.notna(row.get("Value")) and np.isfinite(float(row["Value"])) and float(row["Value"]) > 0
        }
        reused_pages = set()
        contracts = [name for name, keys in PARSER_CONTRACTS.items() if keys[0][0] == provider]
        checked = set()
        validated_metrics = set()
        failed_pages = []
        verified_pages = set()
        observed = 0
        for url in urls:
            try:
                requested_period = _sec_filing_period(url) if provider == "Alphabet" else None
                if requested_period and requested_period < BACKLOG_DEFINITION_START:
                    continue
                receipt = structured_receipts.get(url)
                if receipt and requested_period and str(receipt["Observation Date"]) == requested_period.isoformat():
                    reused_pages.add(url)
                    validated_metrics.add(PARSER_CONTRACTS["alphabet_q2"][0])
                    continue
                if url in checked:
                    continue
                soup, final_url = _page(provider, url)
                canonical = final_url.rstrip("/")
                if canonical in checked:
                    continue
                checked.add(canonical)
                host = urlsplit(final_url).hostname
                sec_filing = provider == "Alphabet" and host == "www.sec.gov"
                if sec_filing:
                    period = _sec_filing_period(final_url)
                    if not period or period != requested_period:
                        raise ValueError("Alphabet SEC filing period could not be validated")
                    pubdate, body = None, ""
                    backlog = _sec_backlog(soup, period)
                    if backlog is None:
                        raise ValueError("Missing comparable tagged Google Cloud RPO fact")
                else:
                    pubdate = _publisher_date(soup)
                    title = _clean(soup.title.get_text(" ", strip=True)) if soup.title else ""
                    body = _text(soup, alphabet_blog=provider == "Alphabet" and host == "blog.google")
                    period = _release_period(provider, final_url, title + " " + body) if provider != "OpenAI" else pubdate
                    if not body or len(body) < 150:
                        raise ValueError("Primary disclosure has insufficient text")
                for contract in contracts:
                    if sec_filing:
                        if contract != "alphabet_q2":
                            continue
                        observations = [(PARSER_CONTRACTS[contract][0], backlog, period)]
                    else:
                        observations = _annual_openai_facts(body) if contract == "openai_economics" else [(key, value, None) for key, value in _parse_contract(contract, body).items()]
                    for key, value, annual_period in observations:
                        if value is None or key not in templates or not np.isfinite(value) or value < 0:
                            continue
                        metric = key[-1]
                        # The post-break Cloud backlog comes only from the
                        # exact SEC segment fact. Keep the earlier earnings
                        # disclosure series as historical evidence.
                        if (key == PARSER_CONTRACTS["alphabet_q2"][0] and not sec_filing
                                and period and period >= BACKLOG_DEFINITION_START):
                            continue
                        if ("growth" in metric or "share" in metric or metric == "Fortune 100 using product" or metric == "Serving unit-cost reduction") and metric not in {"Annual revenue run-rate growth","Revenue growth"} and value > 100:
                            continue
                        same_source = [row for row in old_rows if tuple(row[c] for c in KEY_COLUMNS)==key and _canonical_url(provider, str(row.get("Source URL", ""))).rstrip("/")==canonical]
                        # Dated historical measures cannot be treated as newly observed.
                        if annual_period is not None:
                            when = annual_period.isoformat()
                        elif metric == "Serving unit-cost reduction":
                            if same_source:
                                when = str(same_source[-1]["Observation Date"])
                            elif provider == "Alphabet" and period == date(2025, 12, 31) and pubdate and re.search(r"lower Gemini serving unit costs by\s+[\d,.]+%\s+(?:over|in|during)\s+2025", body, re.I):
                                when = pubdate.isoformat()
                            else:
                                continue
                        elif same_source:
                            when = str(same_source[-1]["Observation Date"])
                        elif metric == "2026 CapEx midpoint":
                            when = pubdate.isoformat() if pubdate else ""
                        else:
                            when = period.isoformat() if period else ""
                        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", when) or when > today:
                            continue
                        if key == PARSER_CONTRACTS["alphabet_q2"][0] and not sec_filing and when >= BACKLOG_DEFINITION_START.isoformat():
                            continue
                        old = [row for row in old_rows + new_rows if tuple(row[c] for c in KEY_COLUMNS)==key and str(row["Observation Date"])==when]
                        if old:
                            def agrees(row):
                                if pd.isna(row["Value"]):
                                    return False
                                prior = float(row["Value"])
                                return (np.isclose(prior, value, rtol=0, atol=1e-8) or
                                        (provider == "Alphabet" and metric == "Backlog"
                                         and (sec_filing or urlsplit(str(row["Source URL"])).hostname == "www.sec.gov")
                                         and abs(prior - value) <= 0.5
                                         and (prior.is_integer() or float(value).is_integer())
                                         and not (sec_filing and _is_structured_backlog(row))))
                            compatible = (all if sec_filing else any)(agrees(row) for row in old)
                            if not compatible:
                                errors[f"{provider}:{metric}:{when}"] = "Conflicting same-period disclosure held for review"
                                continue
                            validated_metrics.add(key)
                            verified_pages.add(canonical)
                            # Record independently sourced precision/provenance
                            # once, without changing any historical row.
                            if not sec_filing or any(_is_structured_backlog(row) and
                                _canonical_url(provider, str(row["Source URL"])).rstrip("/") == canonical for row in old):
                                continue
                        row = dict(templates[key])
                        # Do not copy a prior numerical claim or historical scope
                        # note into a new observation. Preserve exact unit/type.
                        row.update({"Value":float(value),"Observation Date":when,"Source URL":final_url,
                                    "Retrieved":today,"Source Label":f"{provider} primary disclosure",
                                    "Notes":"Publisher-disclosed observation; qualified counts retain the publisher's stated rounded value or threshold."})
                        if sec_filing:
                            row["Notes"] = BACKLOG_XBRL_NOTE
                        elif key == PARSER_CONTRACTS["microsoft_copilot_seats"][0]:
                            row["Notes"] = "Publisher-reported paid Microsoft 365 Copilot seats; qualified counts retained at disclosed threshold, not unique organizations or active users."
                        new_rows.append(row)
                        observed += 1
                        validated_metrics.add(key)
                        verified_pages.add(canonical)
            except Exception as exc:
                failed_pages.append(f"{url}: {type(exc).__name__}: {exc}")
        # Discovery coverage is explicitly tracked. No new comparable disclosure
        # is normal; a failed discovery index is not a fresh data acquisition.
        comparable_new = [row for row in new_rows if row["Provider"]==provider]
        reports[provider] = {"discovery_candidates":len(discovered), "pages_checked":len(checked),
                             "discovered_pages_checked":len({u.rstrip("/") for u in discovered} & checked),
                             "discovered_pages_verified":len({u.rstrip("/") for u in discovered} & verified_pages),
                             "discovered_pages_reused":len({u.rstrip("/") for u in discovered} & reused_pages),
                             "retained_verified_pages": sorted(reused_pages),
                             "new_observations":len(comparable_new), "verified_metrics":len(validated_metrics),
                             "not_disclosed_or_verified": [" / ".join(key) for contract in contracts for key in PARSER_CONTRACTS[contract] if key not in validated_metrics],
                             "discovery_errors":discovery_errors, "page_errors":failed_pages,
                             "verified_pages": sorted(verified_pages),
                             "status":"complete" if discovered and validated_metrics and not failed_pages else "partial" if (checked or reused_pages) else "failed"}
        if not discovered or not ({u.rstrip("/") for u in discovered} & (checked | reused_pages)):
            errors[f"{provider}:discovery"] = "No primary release candidates retrieved; retained source dates preserved"
        if not (checked | reused_pages) or not validated_metrics:
            errors[f"{provider}:validation"] = "No comparable primary disclosures verified"
        if provider == "Alphabet" and any(e.startswith("Alphabet SEC submissions:") for e in discovery_errors):
            errors["Alphabet:structured_discovery"] = "SEC submissions discovery failed; see parser reports"
            reports[provider]["status"] = "partial" if (checked or reused_pages) else "failed"
        if failed_pages:
            errors[f"{provider}:pages"] = f"{len(failed_pages)} source page(s) failed; see parser reports"
    # A floor-to-floor ratio is only derived from disclosures with the same
    # source and observation date; do not divide different observation vintages.
    ratio_key = ("OpenAI","ChatGPT","Paid demand","Implied subscriber share")
    weekly_key, paid_key = PARSER_CONTRACTS["openai_scale"][:2]
    for row in list(new_rows):
        if tuple(row[c] for c in KEY_COLUMNS) not in {weekly_key, paid_key}:
            continue
        when, url = row["Observation Date"], row["Source URL"]
        same = {tuple(item[c] for c in KEY_COLUMNS):item for item in old_rows + new_rows if item["Observation Date"]==when and item["Source URL"]==url}
        if ratio_key in templates and weekly_key in same and paid_key in same and same[weekly_key]["Value"] > 0:
            if ratio_key not in same:
                ratio = dict(templates[ratio_key])
                ratio.update({"Value":float(same[paid_key]["Value"])/float(same[weekly_key]["Value"])*100,
                              "Observation Date":when,"Source URL":url,"Retrieved":today,
                              "Notes":"Ratio of separately disclosed subscriber and weekly-user thresholds from the same release; not a cohort conversion measure."})
                new_rows.append(ratio)
    combined = _normalize(pd.concat([history, pd.DataFrame(new_rows)], ignore_index=True)) if new_rows else history
    return combined, errors, reports, len(new_rows)


@st.cache_data(ttl=86400)
def load_commercialization_data(*, force_refresh: bool = False, refresh_token: int = 0, allow_live: bool = False) -> dict:
    del refresh_token
    live_refresh = bool(force_refresh and allow_live)
    history = _normalize(_load_csv(LEDGER_PATH))
    manifest = _load_csv(MANIFEST_PATH)
    source_mode = "retained"
    errors, parser_reports = {}, {}
    updated = 0
    if live_refresh:
        if history.empty:
            errors["ledger"] = "Missing retained metric definitions; no observations published"
            source_mode = "unavailable"
        else:
            retained = history
            history, errors, parser_reports, updated = _refresh_history(history, manifest)
            verified = any(report.get("verified_metrics") for report in parser_reports.values())
            if repository_writes_enabled() and updated:
                try:
                    atomic_write_csv(history, LEDGER_PATH)
                except Exception as exc:
                    history, updated, verified = retained, 0, False
                    errors["persistence"] = f"{type(exc).__name__}: {exc}"
                    for report in parser_reports.values():
                        report["new_observations"] = 0
                        report["status"] = "retained_fallback"
            source_mode = "live_refresh" if verified and not errors else "partial_refresh" if verified else "retained_fallback"
    ledger = _latest(history)
    # Manifest URLs remain historical source contracts, rather than being
    # overwritten with a newly found page lacking the original metric.
    manifest = manifest.copy()
    if not manifest.empty:
        manifest["Refresh Contract"] = "dated_primary_release_discovery"
        manifest["Latest Discovery"] = "Bounded publisher discovery"
        manifest["Discovery Sources"] = manifest["Provider"].map(lambda p: " | ".join(DISCOVERY_INDEXES.get(p, ())))
    return {
        "source_mode": source_mode,
        "load_report": {
            "source_mode":source_mode,"requested":bool(force_refresh),"authorized":bool(allow_live),"executed":live_refresh,
            "refresh_contract":"dated_primary_release_discovery","latest_release_discovery":bool(live_refresh and parser_reports and all(report.get("discovered_pages_checked", 0) or report.get("discovered_pages_reused", 0) for report in parser_reports.values())),
            "updated_metrics":updated,"expected_refreshable_metrics":sum(len(contract) for contract in PARSER_CONTRACTS.values()),
            "retained_only_metrics":_retained_only_metrics(ledger),"parser_reports":parser_reports,"errors":errors,
        },
        "ledger":ledger,"history":history,"source_manifest":manifest,"summary":_summary(ledger),
        "boundary":"Commercialization metrics are selective primary company disclosures with non-standard definitions. Publisher release discovery is bounded; each metric retains its own observation date and source. Reach, paid demand, revenue, backlog, capex, and margins remain separate.",
    }
