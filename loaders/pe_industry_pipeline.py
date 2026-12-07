"""Fail-closed PE industry-source refresh, separate from Streamlit displays.

The default destination is a staging folder. Only an explicitly authorized
automation invocation should publish validated CSVs to data/private_capital/.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urljoin, urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup
import pandas as pd
import openpyxl

from loaders.pe_industry_parsers import (SourceFormatError, parse_acg_quarter,
                                         parse_kpmg_h1, parse_sec_tables,
                                         parse_mercer_gf_q4_2025, MERCER_Q4_2025,
                                         _acg_coverage, visible_text, SEC_SHEETS, _qtr)
from helpers.atomic_io import atomic_write_bundle
from config.deployment import repository_writes_enabled

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "pe_probe_output" / "industry"
PRODUCTION = ROOT / "data" / "private_capital"
SEC_INDEX = "https://www.sec.gov/data-research/investment-management-data"
KPMG_INDEX = "https://kpmg.com/xx/en/media/press-releases.html"
ACG_INDEX = "https://www.acg.org/news-media-brands/press-releases-acg-news"
KPMG_SEEDS = (
    "https://kpmg.com/xx/en/media/press-releases/2026/07/global-pe-market-shows-resilience-with-over-1-trillion-in-pe-investment-in-first-half-of-2026.html",
    "https://kpmg.com/xx/en/media/press-releases/2025/07/global-pe-investment-slows-sharply-amid-rising-geopolitical-and-trade-uncertainty.html",
)
ACG_SEEDS = (
    "https://www.acg.org/news-trends/news/gf-data-reports-show-steady-middle-market-deal-flow-amid-more-selective",
    "https://www.acg.org/news-trends/news/gf-data-reports-show-stronger-financing-markets-fueled-ma-gains-q1",
    "https://www.acg.org/news-trends/news/gf-data-releases-q4-2025-ma-and-leverage-reports",
    "https://www.acg.org/news-trends/news/gf-data-releases-q3-2025-ma-and-leverage-reports",
    "https://www.acg.org/news-trends/news/gf-data-releases-q2-2025-ma-and-leverage-reports",
)
COLUMNS = ("source", "metric", "period", "period_end", "geography", "value", "unit",
           "population", "sample_count", "precision", "source_url", "published_on", "definition")
HOSTS = {
    "sec": {"www.sec.gov", "sec.gov"},
    "kpmg": {"kpmg.com"},
    "acg": {"www.acg.org", "acg.org"},
    "mercer": {"mercercapital.com"},
}
SOURCES = ("sec", "kpmg", "acg")


def _safe_source_url(url: str, source: str) -> bool:
    p = urlparse(url)
    return p.scheme == "https" and p.hostname in HOSTS[source] and not p.username and not p.password


def fetch(url: str, source: str, *, limit=8_000_000) -> bytes:
    if not _safe_source_url(url, source):
        raise SourceFormatError(f"Disallowed {source} URL: {url}")
    user_agent = (os.environ.get("SEC_USER_AGENT") or "").strip() if source == "sec" else ""
    user_agent = user_agent or "AI Macro PE research (public disclosure retrieval)"
    req = Request(url, headers={"User-Agent": user_agent, "Accept": "text/html,application/pdf,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*"})
    try:
        response = urlopen(req, timeout=30)
    except HTTPError as exc:
        exc.close()
        if source == "sec" and exc.code in (403, 429):
            identity = "SEC_USER_AGENT is not set locally" if not os.environ.get("SEC_USER_AGENT", "").strip() else "SEC_USER_AGENT is set"
            raise SourceFormatError(f"SEC HTTP {exc.code}: request denied ({identity}); retain prior observations and verify on GitHub Actions") from exc
        raise
    with response:
        if not _safe_source_url(response.geturl(), source):
            raise SourceFormatError(f"Unexpected {source} redirect: {response.geturl()}")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise SourceFormatError(f"Oversized {source} download")
        if len(data) < 200:
            raise SourceFormatError(f"Empty or truncated {source} response")
        return data


def links(body: bytes, index: str, source: str):
    soup = BeautifulSoup(body.decode("utf-8", errors="replace"), "html.parser")
    for tag in soup.select("a[href]"):
        url = urljoin(index, tag["href"])
        if _safe_source_url(url, source):
            yield " ".join(tag.get_text(" ", strip=True).split()), url


def _sec_vintage(url: str) -> str:
    parsed = urlparse(url)
    match = re.fullmatch(r"/files/investment/private-funds-statistics-(20\d{2})-q([1-4])-supporting-data\.xlsx", parsed.path)
    if not _safe_source_url(url, "sec") or not match or parsed.query or parsed.fragment:
        raise SourceFormatError(f"Unrecognized SEC supporting-workbook URL: {url}")
    return f"{match.group(1)}Q{match.group(2)}"


def discover_sec(body: bytes) -> str:
    # Discover a versioned machine-readable artifact by its publisher file ID,
    # not mutable link text or the position/number of links on the index page.
    choices = {}
    now = datetime.now(timezone.utc)
    latest = f"{now.year}Q{(now.month - 1) // 3 + 1}"
    for _, url in links(body, SEC_INDEX, "sec"):
        try:
            vintage = _sec_vintage(url)
        except SourceFormatError:
            continue
        if vintage <= latest:
            choices.setdefault(vintage, set()).add(url)
    if not choices:
        raise SourceFormatError("SEC index has no dated supporting workbook")
    urls = choices[max(choices)]
    if len({urlparse(url).path for url in urls}) != 1:
        raise SourceFormatError("Ambiguous newest SEC supporting workbook")
    return sorted(urls, key=lambda url: (urlparse(url).hostname != "www.sec.gov", url))[0]


def discover_press(body: bytes, source: str) -> list[str]:
    index = KPMG_INDEX if source == "kpmg" else ACG_INDEX
    output = []
    for label, url in links(body, index, source):
        joined = (label + " " + url).casefold()
        if source == "kpmg":
            valid = "/media/press-releases/20" in url and bool(re.search(r"private.equity|(?:\bpe\b.{0,20}market)", joined))
        else:
            valid = "gf data" in joined or "gf-data" in joined
            valid &= "/news-trends/news/" in url
        if valid:
            output.append(url)
    return list(dict.fromkeys(output))[:12]


def validate_observations(rows: list[dict], source: str) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=COLUMNS)
    if frame.empty or frame.isna().any().any():
        raise SourceFormatError("Missing required source observations")
    if frame.duplicated(["metric", "period_end"]).any():
        raise SourceFormatError("Duplicate source metric-period keys")
    expected_metrics = {
        "sec": {"fund_count", "gross_assets_usd_bn", "net_assets_usd_bn"},
        "kpmg": {"deal_value", "exit_value", "fundraising"},
        "acg": {"entry_ev_ebitda_ttm_adjusted"},
    }[source]
    if set(frame.metric) != expected_metrics:
        raise SourceFormatError("Unexpected metric set")
    now = pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()
    periods = pd.to_datetime(frame.period_end, errors="coerce")
    published = pd.to_datetime(frame.published_on.replace("", None), errors="coerce")
    if periods.isna().any() or (source != "sec" and published.isna().any()) or (periods > now).any() or (published > now).any():
        raise SourceFormatError("Invalid or future observation date")
    if (published < periods).any():
        raise SourceFormatError("Source publication precedes measured period")
    numeric = pd.to_numeric(frame.value, errors="coerce")
    if numeric.isna().any() or numeric.le(0).any() or numeric.gt(1e8).any():
        raise SourceFormatError("Invalid financial observation")
    for item in frame.itertuples(index=False):
        if source == "acg" and item.source == "GF Data via Mercer Capital":
            if (item.source_url != MERCER_Q4_2025 or item.period != "2025Q4" or
                    item.period_end != "2025-12-31" or item.precision != "mean / secondary report"):
                raise SourceFormatError("Unverified secondary GF Data attribution")
        elif not _safe_source_url(item.source_url, source):
            raise SourceFormatError("Invalid source URL")
    if source == "sec":
        for period, group in frame.groupby("period_end"):
            if set(group.metric) != expected_metrics:
                raise SourceFormatError(f"Incomplete SEC {period}")
            if (group.period.nunique() != 1 or not group.period.iloc[0].endswith("Q4")
                    or group.geography.ne("SEC Form PF reporting population").any()):
                raise SourceFormatError("SEC annual period or reporting population mismatch")
        if len(frame.period_end.unique()) < 4:
            raise SourceFormatError("SEC annual history too short")
    if source == "kpmg":
        for period, group in frame.groupby("period_end"):
            year = int(str(period)[:4])
            present = set(group.metric)
            # The Q2 2025 public press release has a direct fundraising
            # observation and a recoverable Q1+Q2 deal pair, but does not
            # disclose a global H1 exit value/count pair. Keep the gap visible.
            required = expected_metrics if year >= 2026 else {"deal_value", "fundraising"}
            if (not required <= present or group.period.nunique() != 1 or
                    group.period.iloc[0] != f"H1 {year}" or group.geography.ne("Global").any()):
                raise SourceFormatError(f"Incomplete or mismatched global H1 observations for {period}")
    if source == "acg":
        if frame.geography.ne("Not specified").any():
            raise SourceFormatError("ACG sample geography mismatch")
        if not frame.population.isin({
                "GF Data contributing PE-sponsored transactions ($1m-$500m EV)",
                "GF Data contributing PE-sponsored transactions ($10m-$500m EV)"}).all():
            raise SourceFormatError("Unverified GF Data deal-size population")
    frame["value"] = numeric.astype(float)
    return frame.sort_values(["period_end", "metric"], kind="stable").reset_index(drop=True)


def source_candidate(source: str) -> tuple[list[dict], list[str]]:
    problems = []
    if source == "sec":
        url = discover_sec(fetch(SEC_INDEX, source))
        return _parse_sec_release(url, fetch(url, source)).frame.to_dict("records"), problems
    index = KPMG_INDEX if source == "kpmg" else ACG_INDEX
    seeds = KPMG_SEEDS if source == "kpmg" else ACG_SEEDS
    try:
        discovered = discover_press(fetch(index, source), source)
        if not discovered:
            problems.append(f"{source} index accessible but no relevant releases discovered")
    except Exception as exc:
        discovered = []
        problems.append(f"{source} index: {type(exc).__name__}: {exc}")
    candidates = list(dict.fromkeys((*seeds, *discovered)))[:12]
    obs = {}
    verified_q4_range = None
    for url in candidates:
        try:
            body = fetch(url, source)
            if source == "acg" and "gf-data-releases-q4-2025-ma-and-leverage-reports" in url:
                # The original GF Data release establishes the transaction-size
                # population but its headline annual figures cannot stand in for Q4.
                verified_q4_range = _acg_coverage(visible_text(body))
            parsed = parse_kpmg_h1(body, source_url=url) if source == "kpmg" else parse_acg_quarter(body, source_url=url)
            for row in parsed:
                key = (row["metric"], row["period_end"])
                if key in obs and (obs[key]["value"] != row["value"] or obs[key]["sample_count"] != row["sample_count"]):
                    raise SourceFormatError(f"Conflicting {source} records for {key}")
                obs[key] = row
        except Exception as exc:
            problems.append(f"{url}: {type(exc).__name__}: {exc}")
    if source == "acg" and ("entry_ev_ebitda_ttm_adjusted", "2025-12-31") not in obs:
        # Secondary report used only when the primary Q4 announcement provides
        # no quarterly number; provenance remains on the observation itself.
        if verified_q4_range:
            try:
                for row in parse_mercer_gf_q4_2025(fetch(MERCER_Q4_2025, "mercer"),
                                                     source_url=MERCER_Q4_2025,
                                                     verified_range=verified_q4_range):
                    obs[row["metric"], row["period_end"]] = row
            except Exception as exc:
                problems.append(f"Mercer Q4 reference: {type(exc).__name__}: {exc}")
        else:
            problems.append("ACG Q4 population not verified; secondary Q4 evidence withheld")
    if not obs:
        raise SourceFormatError("No complete supported reports parsed: " + "; ".join(problems[:4]))
    return list(obs.values()), problems


# The publisher's Notes sheet is structured data keyed by table identifier.
# The three definitions are identical in the captured Q4 2025 and Q1 2026
# releases. No general-note wording or publisher revision announcement is a
# prerequisite: newer validated vintages of the same statistical series may
# legitimately revise earlier cells. Changes to the economic schema fail closed.
_SEC_TABLE_DEFINITIONS = {
    "Tab.1.1": "Number of Funds",
    "Tab.2.1": "Aggregate Private Fund Gross Asset Value (GAV) ($ Billions) As reported on Form PF, Question 8.",
    "Tab.2.3": "Aggregate Private Fund Net Asset Value (NAV) ($ Billions) As reported on Form PF, Question 9.",
}


def _definition_key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9$]+", text.casefold()))


@dataclass(frozen=True)
class _SecRelease:
    url: str
    vintage: str
    body: bytes
    sha256: str
    frame: pd.DataFrame


def _parse_sec_release(url: str, body: bytes) -> _SecRelease:
    vintage = _sec_vintage(url)
    if not body.startswith(b"PK\x03\x04") or len(body) > 8_000_000:
        raise SourceFormatError("SEC supporting workbook is not a plausible XLSX")
    book = openpyxl.load_workbook(BytesIO(body), read_only=True, data_only=True)
    try:
        if "Notes" not in book.sheetnames:
            raise SourceFormatError("SEC workbook lacks its table definition contract")
        definitions = {}
        required = {name.casefold(): name for name in _SEC_TABLE_DEFINITIONS}
        for row in book["Notes"].iter_rows(values_only=True):
            key = str(row[0] or "").strip().casefold()
            if key not in required:
                continue
            if key in definitions:
                raise SourceFormatError(f"Duplicate SEC table definition {key}")
            definitions[key] = _definition_key(" ".join(str(cell or "") for cell in row[1:]))
        for name, expected in _SEC_TABLE_DEFINITIONS.items():
            if definitions.get(name.casefold()) != _definition_key(expected):
                raise SourceFormatError(f"SEC statistical definition or unit changed: {name}")
            if name not in book.sheetnames:
                raise SourceFormatError(f"SEC workbook missing {name}")
            # The release identifier must agree with the actual quarter grid.
            periods = {_qtr(cell) for row in book[name].iter_rows(max_row=100, values_only=True) for cell in row}
            periods.discard(None)
            if not periods or max(periods) != vintage:
                raise SourceFormatError(f"SEC workbook/table vintage mismatch: {name}")
    finally:
        book.close()
    frame = validate_observations(parse_sec_tables(body, source_url=url, published_on=""), "sec")
    return _SecRelease(url, vintage, body, hashlib.sha256(body).hexdigest(), frame)


def _persist_sec_release(release: _SecRelease, path: Path) -> dict:
    """Publish a complete same-definition release with original-vintage evidence.

    Archive the original workbook bytes once per vintage; after bootstrap the
    prior release never needs to be downloaded again. The audit and CSV commit
    together with the original artifacts via the existing atomic publisher.
    No report-body text, revision-note phrase, or numeric exception is used.
    """
    ledger_path = path.with_suffix(".revisions.json")
    archive = path.parent / "sec_form_pf_releases"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {
        "schema_version": 1, "source": "SEC Form PF", "releases": {}, "revisions": [], "latest_vintage": ""}
    if (not isinstance(ledger, dict) or ledger.get("schema_version") != 1 or ledger.get("source") != "SEC Form PF" or
            not isinstance(ledger.get("releases"), dict) or not isinstance(ledger.get("revisions"), list)):
        raise SourceFormatError("Unrecognized SEC release ledger")
    entries = ledger["releases"]
    payloads = {}
    releases = {}
    def archive_release(item):
        known = entries.get(item.vintage)
        target = archive / f"{item.vintage}.xlsx"
        if known is not None:
            if not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != known.get("sha256"):
                raise SourceFormatError(f"Missing or damaged SEC archived release: {item.vintage}")
            if item.sha256 == known.get("sha256") and item.url == known.get("url"):
                return item
            prior = releases.get(item.vintage) or _parse_sec_release(known["url"], target.read_bytes())
            if prior.vintage != item.vintage or not _same_sec_values(prior.frame, item.frame):
                raise SourceFormatError(f"SEC same-vintage observation changed: {item.vintage}")
            return prior
        if target.exists():
            raise SourceFormatError(f"Untracked SEC archived release: {item.vintage}")
        entries[item.vintage] = {"url": item.url, "sha256": item.sha256,
                                 "verified_at_utc": datetime.now(timezone.utc).isoformat()}
        payloads[target] = item.body
        return item

    old = validate_observations(pd.read_csv(path, keep_default_na=False).to_dict("records"), "sec") if path.exists() else None
    if old is not None:
        # Verify every retained observation against its originally cited file,
        # not merely the disputed cells. Unavailable bootstrap evidence blocks
        # replacement rather than inventing provenance or accepting a proxy.
        for url, group in old.groupby("source_url"):
            vintage = _sec_vintage(url)
            if vintage not in releases:
                known = entries.get(vintage)
                if known:
                    target = archive / f"{vintage}.xlsx"
                    body = target.read_bytes()
                    if hashlib.sha256(body).hexdigest() != known.get("sha256"):
                        raise SourceFormatError(f"Damaged SEC archived release: {vintage}")
                    original = release if release.sha256 == known.get("sha256") and release.url == known.get("url") else _parse_sec_release(known["url"], body)
                    if original.vintage != vintage:
                        raise SourceFormatError("SEC archive release identity mismatch")
                else:
                    original = release if url == release.url else _parse_sec_release(url, fetch(url, "sec"))
                    archive_release(original)
                releases[vintage] = original
            original = releases[vintage].frame
            matched = original.merge(group[["metric", "period_end"]], on=["metric", "period_end"], how="inner")
            if not _same_sec_values(matched, group):
                raise SourceFormatError(f"Retained SEC observations do not reconcile to {url}")
    newest = max([*entries, str(ledger.get("latest_vintage") or "")])
    if release.vintage < newest:
        raise SourceFormatError(f"Regressed SEC release {release.vintage}; retained {newest}")
    current = archive_release(release)
    candidate = current.frame
    revisions = []
    if old is not None:
        prior = old.set_index(["metric", "period_end"])
        incoming = candidate.set_index(["metric", "period_end"])
        if not prior.index.isin(incoming.index).all():
            raise SourceFormatError("SEC release omitted retained annual observations")
        changed_periods = sorted({key[1] for key in prior.index if prior.loc[key, "value"] != incoming.loc[key, "value"]})
        for period in changed_periods:
            before = old.loc[old.period_end.eq(period)]
            after = candidate.loc[candidate.period_end.eq(period)]
            if len(before) != 3 or len(after) != 3 or before.source_url.nunique() != 1:
                raise SourceFormatError(f"SEC annual cohort provenance is ambiguous: {period}")
            before_url = before.source_url.iloc[0]
            prior_vintage = _sec_vintage(before_url)
            if prior_vintage >= current.vintage:
                raise SourceFormatError(f"SEC revision is not from a later vintage: {period}")
            revisions.append({"period_end": period, "previous_vintage": prior_vintage,
                              "revised_vintage": current.vintage,
                              "previous_workbook_sha256": entries[prior_vintage]["sha256"],
                              "revised_workbook_sha256": entries[current.vintage]["sha256"],
                              "previous": before.to_dict("records"), "revised": after.to_dict("records"),
                              "verified_at_utc": datetime.now(timezone.utc).isoformat()})
        retained = old.loc[~old.period_end.isin(changed_periods)]
        candidate = validate_observations(pd.concat([retained, candidate], ignore_index=True)
            .drop_duplicates(["metric", "period_end"], keep="first").to_dict("records"), "sec")
    changed = old is None or not old.equals(candidate)
    if changed:
        payloads[path] = candidate.to_csv(index=False).encode("utf-8")
    if payloads or ledger["latest_vintage"] != current.vintage:
        ledger["latest_vintage"] = current.vintage
        ledger["revisions"].extend(revisions)
        payloads[ledger_path] = (json.dumps(ledger, indent=2, sort_keys=True) + "\n").encode("utf-8")
        atomic_write_bundle(payloads, transaction_key=path)
    return {"source": "sec", "status": "updated" if changed else "unchanged", "rows": len(candidate),
            "latest_period": str(candidate.period_end.max()), "file": str(path),
            "conflicting_periods": [], "release_vintage": current.vintage,
            "verified_revised_periods": [row["period_end"] for row in revisions],
            "revision_ledger": str(ledger_path)}


def _same_sec_values(a: pd.DataFrame, b: pd.DataFrame) -> bool:
    # SEC aliases may use www/non-www; the release identifier and file hash
    # carry identity. All economic dimensions and values must agree.
    columns = [column for column in COLUMNS if column != "source_url"]
    return a.sort_values(["period_end", "metric"])[columns].reset_index(drop=True).equals(
        b.sort_values(["period_end", "metric"])[columns].reset_index(drop=True))


def persist_source(source: str, new: pd.DataFrame, path: Path) -> dict:
    if source == "sec":
        urls = new.source_url.unique().tolist()
        if len(urls) != 1:
            raise SourceFormatError("SEC candidate combines release vintages")
        release = _parse_sec_release(urls[0], fetch(urls[0], "sec"))
        if not _same_sec_values(new, release.frame):
            raise SourceFormatError("Incoming SEC observations do not reconcile to the official workbook")
        return _persist_sec_release(release, path)
    conflicts = []
    if path.exists():
        old = validate_observations(pd.read_csv(path, keep_default_na=False).to_dict("records"), source)
        prior = old.set_index(["metric", "period_end"])
        incoming = new.set_index(["metric", "period_end"])
        for key in prior.index.intersection(incoming.index):
            previous, current = prior.loc[key], incoming.loc[key]
            if (previous["value"] != current["value"] or previous["sample_count"] != current["sample_count"]
                    or previous["population"] != current["population"]):
                # Existing published history is immutable without review. A
                # restated earlier period must not prevent publishing a newer
                # independently validated period from the same publisher.
                conflicts.append({"metric": key[0], "period_end": key[1],
                                  "retained_value": float(previous["value"]),
                                  "incoming_value": float(current["value"])})
        both = pd.concat([old, new], ignore_index=True)
        both = both.drop_duplicates(["metric", "period_end"], keep="first")
        validated = validate_observations(both.to_dict("records"), source)
        changed = validated.to_csv(index=False) != old.to_csv(index=False)
    else:
        validated = new
        changed = True
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bundle({path: validated.to_csv(index=False).encode("utf-8")}, transaction_key=path)
    return {"source": source, "status": "updated" if changed else "unchanged", "rows": len(validated),
            "latest_period": str(validated.period_end.max()), "file": str(path),
            "conflicting_periods": conflicts}


def refresh_source(source: str, path: Path) -> dict:
    """One acquisition and publication path for both owner and automation."""
    if path.parent.resolve() == PRODUCTION.resolve() and not repository_writes_enabled():
        raise PermissionError("Publishing PE industry data requires an authorized runtime")
    if source == "sec":
        url = discover_sec(fetch(SEC_INDEX, "sec"))
        result = _persist_sec_release(_parse_sec_release(url, fetch(url, "sec")), path)
        warnings = []
    else:
        rows, warnings = source_candidate(source)
        result = persist_source(source, validate_observations(rows, source), path)
    result["unparsed_releases"] = len(warnings)
    result["sample_issues"] = warnings[:3]
    return result


def run(*, out_dir: Path, selected=SOURCES) -> list[dict]:
    if out_dir.resolve() == PRODUCTION.resolve() and os.environ.get("AI_MACRO_MODE") != "automation":
        raise PermissionError("Publishing PE industry history requires authorized automation mode")
    results = []
    for source in selected:
        path = out_dir / f"pe_industry_{source}.csv"
        try:
            result = refresh_source(source, path)
        except Exception as exc:
            result = {"source": source, "status": "retained_on_failure" if path.exists() else "unavailable",
                      "error": f"{type(exc).__name__}: {exc}", "file": str(path)}
        results.append(result)
    return results


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out-dir", type=Path, default=STAGING)
    p.add_argument("--only", default=",".join(SOURCES))
    args = p.parse_args(argv)
    selected = tuple(x.strip().lower() for x in args.only.split(",") if x.strip())
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= set(SOURCES):
        p.error(f"--only must contain unique sources from {SOURCES}")
    if args.out_dir.resolve() == PRODUCTION.resolve():
        p.error("Production publication requires the established authorized automation pipeline; staging only")
    results = run(out_dir=args.out_dir, selected=selected)
    for result in results:
        print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if any(x["status"] in {"updated", "unchanged"} for x in results) else 1


if __name__ == "__main__":
    sys.exit(main())
