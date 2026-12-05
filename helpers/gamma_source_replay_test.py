"""Replay the user's original Gamma capture against the production loaders.

Usage: python helpers/gamma_source_replay_test.py /path/to/AI_Macro_gamma_capture_*.zip
No network, production data mutations, or model calls. Modified inputs in
negative/format-variation tests are derived from captured documents only.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import date
from io import BytesIO
from pathlib import Path
import hashlib
import json
import shutil
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from zipfile import ZipFile

import openpyxl
import pandas as pd
from bs4 import BeautifulSoup
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from analytics import private_capital as analytics
from loaders import pe_industry_pipeline as industry
from loaders import private_capital_loader as pension
from loaders import current_context_discovery as context
from rendering.charts_finance import private_capital_ledger_chart, private_capital_realization_map

CAPTURE = None


class Capture:
    def __init__(self, path):
        self.archive = ZipFile(path)
        self.index = json.loads(self.archive.read("capture_index.json"))
        self.records = self.index["records"]
        self.by_url = {}
        for row in self.records:
            if row.get("ok"):
                self.by_url.setdefault(row["url"], row)
        self.calls = []

    def read(self, path):
        return self.archive.read(path)

    def body(self, url):
        return self.read(self.by_url[url]["path"])

    def old(self, path):
        return self.read("local/" + path)

    def response(self, request, **kwargs):
        url = request.full_url
        self.calls.append(url)
        if url not in self.by_url:
            failures = [row for row in self.records if row["url"] == url and not row.get("ok")]
            if failures and failures[0].get("status"):
                raise HTTPError(url, failures[0]["status"], "recorded HTTP failure", {}, None)
            if failures and "CERTIFICATE_VERIFY_FAILED" in failures[0].get("error", ""):
                raise URLError(ssl.SSLCertVerificationError("recorded certificate failure"))
            raise URLError(f"response not in source capture: {url}")
        row = self.by_url[url]
        body = self.read(row["path"])
        return ReplayResponse(body, row.get("final_url", url))


class ReplayResponse(BytesIO):
    def __init__(self, body, url):
        super().__init__(body)
        self.url = url

    def geturl(self):
        return self.url


class GammaReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cap = CAPTURE
        cls.sec_old_url = next(r["url"] for r in cls.cap.records if r["group"] == "sec" and "2025-q4-supporting" in r["url"])
        cls.sec_new_url = next(r["url"] for r in cls.cap.records if r["group"] == "sec" and "2026-q1-supporting" in r["url"])
        cls.wsib = [(date(2025,12,31), "ir123125.pdf"), (date(2026,3,31), "ir033126.pdf"), (date(2026,6,30), "ir063026.pdf")]
        cls.wsib_urls = {d: next(r["url"] for r in cls.cap.records if r["url"].endswith(name)) for d,name in cls.wsib}
        cls.wsib_frames = {d: pension.parse_report(cls.cap.body(url), as_of=d) for d,url in cls.wsib_urls.items()}
        cls.calpers_html = cls.cap.body(pension.CALPERS_PRINT_URL).decode("utf-8")
        cls.calpers_date, cls.calpers_frame = pension.parse_calpers(cls.calpers_html)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.cap.calls.clear()

    def test_01_capture_integrity(self):
        for row in self.cap.records:
            if row.get("path"):
                body = self.cap.read(row["path"])
                self.assertEqual(len(body), row["bytes"])
                self.assertEqual(hashlib.sha256(body).hexdigest(), row["sha256"])
        for row in self.cap.index["local"]:
            body = self.cap.old(row["path"])
            self.assertEqual(hashlib.sha256(body).hexdigest(), row["sha256"])

    def _industry_path(self, source):
        p = self.tmp / f"pe_industry_{source}.csv"
        p.write_bytes(self.cap.old(f"data/private_capital/{p.name}"))
        return p

    def _sec_new(self):
        rows, warnings = industry.source_candidate("sec")
        self.assertFalse(warnings)
        return industry.validate_observations(rows, "sec")

    def _sec_change(self, path):
        with patch.object(industry, "urlopen", side_effect=self.cap.response):
            new = self._sec_new()
            result = industry.persist_source("sec", new, path)
        return new, result

    def test_02_sec_original_workbooks_and_revisions(self):
        path = self._industry_path("sec")
        retained = pd.read_csv(path, keep_default_na=False)
        with patch.object(industry, "urlopen", side_effect=self.cap.response):
            old, old_hash = industry._verified_sec_workbook(self.sec_old_url, require_revision_note=False)
        pd.testing.assert_frame_equal(industry.validate_observations(retained.to_dict("records"), "sec"), old)
        new, result = self._sec_change(path)
        self.assertEqual(result["verified_revised_periods"], ["2023-12-31", "2024-12-31", "2025-12-31"])
        self.assertFalse(result["conflicting_periods"])
        updated = pd.read_csv(path, keep_default_na=False)
        self.assertEqual(len(updated), len(retained))
        self.assertEqual(int((updated.value != retained.value).sum()), 9)
        self.assertEqual(list(updated.value), list(new.value))
        ledger_path = path.with_suffix(".revisions.json")
        ledger = json.loads(ledger_path.read_text())
        self.assertEqual(len(ledger["revisions"]), 3)
        self.assertEqual(ledger["workbooks"][self.sec_old_url]["sha256"], old_hash)
        self.assertEqual(ledger["workbooks"][self.sec_new_url]["sha256"], hashlib.sha256(self.cap.body(self.sec_new_url)).hexdigest())
        before = path.read_bytes(), ledger_path.read_bytes()
        with patch.object(industry, "urlopen", side_effect=AssertionError("already verified vintage should not refetch")):
            repeat = industry.persist_source("sec", new, path)
        self.assertEqual(repeat["status"], "unchanged")
        self.assertEqual(before, (path.read_bytes(), ledger_path.read_bytes()))
        print("SEC: 39 observations, 9 revisions, 3 annual periods, both original workbooks verified")

    def test_03_sec_discovery_accepts_duplicate_and_archived_links(self):
        html = self.cap.body(industry.SEC_INDEX).decode("utf-8")
        add = f'<a href="{self.sec_old_url}">Private Fund Statistics Supporting Data (XLSX)</a><a href="{self.sec_new_url}">Private Fund Statistics Supporting Data (XLSX)</a>'
        self.assertEqual(industry.discover_sec((html + add).encode()), self.sec_new_url)

    def test_04_sec_tampered_observation_is_held(self):
        path = self._industry_path("sec")
        before = path.read_bytes()
        with patch.object(industry, "urlopen", side_effect=self.cap.response):
            new = self._sec_new()
            new.loc[new.index[-1], "value"] += 1
            result = industry.persist_source("sec", new, path)
        self.assertTrue(result["conflicting_periods"])
        self.assertIn("do not reconcile", result["revision_issue"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(path.with_suffix(".revisions.json").exists())

    def _mutate_workbook(self, mutate):
        book = openpyxl.load_workbook(BytesIO(self.cap.body(self.sec_new_url)))
        try:
            mutate(book)
            output = BytesIO()
            book.save(output)
            return output.getvalue()
        finally:
            book.close()

    def test_05_sec_rejects_units_and_wrong_release(self):
        wrong_units = self._mutate_workbook(lambda w: setattr(w["Notes"]["B6"], "value", str(w["Notes"]["B6"].value).replace("Billions", "Millions")))
        with patch.object(industry, "fetch", return_value=wrong_units):
            with self.assertRaises(industry.SourceFormatError):
                industry._verified_sec_workbook(self.sec_new_url, require_revision_note=True)
        with patch.object(industry, "fetch", return_value=self.cap.body(self.sec_old_url)):
            with self.assertRaises(industry.SourceFormatError):
                industry._verified_sec_workbook(self.sec_new_url, require_revision_note=True)

    def test_06_sec_retained_revision_evidence_survives_removed_archive(self):
        path = self._industry_path("sec")
        self._sec_change(path)
        # A future-release simulation derived from the real workbook, not a
        # claim that this is a real SEC 2026Q2 observation.
        new_url = self.sec_new_url.replace("2026-q1", "2026-q2")
        def next_release(book):
            for name in ("Tab.1.1", "Tab.2.1", "Tab.2.3"):
                ws = book[name]
                last = next(cell.column for cell in ws[1] if cell.value == "2026Q1")
                ws.cell(1, last + 1, "2026Q2")
                for row in range(2, 10):
                    ws.cell(row, last + 1, ws.cell(row, last).value)
                if name == "Tab.1.1":
                    col = next(cell.column for cell in ws[1] if cell.value == "2025Q4")
                    row = next(i for i in range(2,10) if ws.cell(i,1).value == "Private Equity Fund")
                    ws.cell(row, col, ws.cell(row, col).value + 1)
        body = self._mutate_workbook(next_release)
        calls = []
        def fetch(url, source):
            calls.append(url)
            if url != new_url:
                raise AssertionError("archived workbook must not be required after its evidence was retained")
            return body
        with patch.object(industry, "fetch", side_effect=fetch):
            candidate, _ = industry._verified_sec_workbook(new_url, require_revision_note=True)
            result = industry.persist_source("sec", candidate, path)
        self.assertEqual(result["verified_revised_periods"], ["2025-12-31"])
        self.assertEqual(set(calls), {new_url})
        self.assertEqual(len(json.loads(path.with_suffix(".revisions.json").read_text())["revisions"]), 4)

    def test_07_other_industry_sources_replay(self):
        for source in ("acg", "kpmg"):
            path = self._industry_path(source)
            with patch.object(industry, "urlopen", side_effect=self.cap.response):
                rows, warnings = industry.source_candidate(source)
                result = industry.persist_source(source, industry.validate_observations(rows, source), path)
            self.assertIn(result["status"], {"updated", "unchanged"})
            self.assertFalse(result["conflicting_periods"])
            print(source, "rows", result["rows"], "diagnostics", warnings)

    def test_08_wsib_original_pdf_vintages(self):
        expected = {date(2025,12,31):(205,471), date(2026,3,31):(209,476), date(2026,6,30):(215,481)}
        for d, frame in self.wsib_frames.items():
            self.assertEqual((len(frame), frame.attrs["reported_holding_rows"]), expected[d])
            self.assertTrue(all(abs(diff) <= (frame.attrs["reported_holding_rows"] + 1)/2 for diff in frame.attrs["portfolio_control_differences"].values()))
            print("WSIB", d, len(frame), "of", frame.attrs["reported_holding_rows"], "ledger rows")
        old = pd.read_csv(BytesIO(self.cap.old("data/private_capital/wsib_fund_performance.csv")))
        pd.testing.assert_frame_equal(old, self.wsib_frames[date(2026,3,31)], check_dtype=False)
        latest = self.wsib_frames[date(2026,6,30)]
        self.assertEqual(int(latest.NAV.lt(0).sum()), 2)
        self.assertEqual(float(latest.loc[latest.Fund.eq("TowerBrook Investors VII, L.P."), "NAV"].iloc[0]), -446735)
        self.assertEqual(self.wsib_frames[date(2025,12,31)].attrs["censored_irr"], {"TPG Partners X, L.P.": "> 100%"})

    def _wsib_pages(self, as_of):
        return [p.extract_text(extraction_mode="layout", layout_mode_space_vertically=False) for p in PdfReader(BytesIO(self.cap.body(self.wsib_urls[as_of]))).pages[1:]]

    def test_09_wsib_layout_variation_and_independent_fallback(self):
        d = date(2026,6,30)
        pages = self._wsib_pages(d)
        # Alter whitespace only, not the numbers or financial definitions.
        changed = ["\n".join(" ".join(x.split()) for x in p.splitlines()) for p in pages]
        pd.testing.assert_frame_equal(pension._wsib_table_pages(changed, as_of=d), self.wsib_frames[d])
        alternate = [p.extract_text() for p in PdfReader(BytesIO(self.cap.body(self.wsib_urls[d]))).pages[1:]]
        pd.testing.assert_frame_equal(pension._wsib_table_pages(alternate, as_of=d), self.wsib_frames[d])

    def test_10_wsib_missing_holding_and_wrong_date_rejected(self):
        d = date(2026,6,30)
        pages = self._wsib_pages(d)
        damaged = list(pages)
        damaged[0] = "\n".join(x for x in damaged[0].splitlines() if "Advent International GPE VII-B, L.P." not in x)
        with self.assertRaisesRegex(ValueError, "portfolio controls"):
            pension._wsib_table_pages(damaged, as_of=d)
        with self.assertRaises(ValueError):
            pension._wsib_table_pages(pages, as_of=date(2026,3,31))

    def test_11_calpers_original_and_semantic_column_order(self):
        self.assertEqual(self.calpers_date, date(2026,3,31))
        self.assertEqual(len(self.calpers_frame), 414)
        soup = BeautifulSoup(self.calpers_html, "html.parser")
        table = soup.find("table")
        # Move a source column and use an equivalent published financial label.
        for row in table.find_all("tr"):
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) == 8:
                cash = cells[3].extract()
                row.append(cash)
                if cash.get_text(" ", strip=True) == "Cash In":
                    cash.string = "Paid-in capital"
        d, frame = pension.parse_calpers(str(soup))
        self.assertEqual(d, self.calpers_date)
        pd.testing.assert_frame_equal(frame, self.calpers_frame)

    def test_12_pension_full_refresh_and_retained_fallback(self):
        for name, filename in {"CSV_PATH":"wsib_fund_performance.csv", "METADATA_PATH":"wsib_metadata.json", "CALPERS_CSV_PATH":"calpers_fund_performance.csv", "CALPERS_METADATA_PATH":"calpers_metadata.json"}.items():
            file = self.tmp / filename
            file.write_bytes(self.cap.old("data/private_capital/"+filename))
            self.stack.enter_context(patch.object(pension, name, file))
        for name, filename in {"WSIB_DATA_PATH":"wsib_fund_performance.csv", "WSIB_METADATA_PATH":"wsib_metadata.json", "CALPERS_DATA_PATH":"calpers_fund_performance.csv", "CALPERS_METADATA_PATH":"calpers_metadata.json", "DATA_PATH":"fund_performance.csv", "METADATA_PATH":"metadata.json"}.items():
            file = self.tmp / filename
            if not file.exists():
                file.write_bytes(self.cap.old("data/private_capital/"+filename))
            self.stack.enter_context(patch.object(analytics, name, file))
        with patch.object(pension, "repository_writes_enabled", return_value=True), patch.object(pension, "urlopen", side_effect=self.cap.response):
            report = pension.refresh_private_capital(force_refresh=True, allow_live=True)
            self.assertEqual(report["providers"]["WSIB"]["rows"], 215)
            self.assertEqual(report["providers"]["CalPERS"]["rows"], 414)
            self.assertEqual(report["source"], "WSIB")
            self.assertEqual(report["source_mode"], "live_refresh")
            self.assertFalse(report["provider_warnings"])
            repeat = pension.refresh_private_capital(force_refresh=True, allow_live=True)
            self.assertEqual(repeat["source_mode"], "checked_current")
        before = {p:p.read_bytes() for p in self.tmp.glob("*.csv")}
        with patch.object(pension, "repository_writes_enabled", return_value=True), patch.object(pension, "urlopen", side_effect=URLError("simulated provider outage")):
            failed = pension.refresh_private_capital(force_refresh=True, allow_live=True)
        self.assertEqual(failed["source_mode"], "retained_fallback")
        self.assertEqual(before, {p:p.read_bytes() for p in before})
        funds = analytics.load_private_capital_funds()
        chart = private_capital_realization_map(funds)
        self.assertLess(chart.layout.yaxis.range[0], float(funds.TVPI.min()))
        ledger = private_capital_ledger_chart({"dpi":1.2,"rvpi":-0.3})
        self.assertLess(ledger.layout.xaxis.range[0], -0.3)
        print("Pensions: both official source acquisitions and atomic persistence passed; negative value charts retained")

    def test_13_calpers_tls_failure_uses_verified_official_alternative(self):
        self.stack.enter_context(patch.object(pension, "CSV_PATH", self.tmp/"wsib.csv"))
        self.stack.enter_context(patch.object(pension, "CALPERS_CSV_PATH", self.tmp/"calpers.csv"))
        self.stack.enter_context(patch.object(pension, "CALPERS_METADATA_PATH", self.tmp/"calpers.json"))
        # Both trust stores failed on the normal endpoint in the actual capture.
        with patch.object(pension, "urlopen", side_effect=self.cap.response):
            with self.assertRaises(URLError):
                pension._fetch(pension.CALPERS_URL)
            self.assertEqual(pension._refresh_calpers()["rows"], 414)
        metadata = json.loads((self.tmp/"calpers.json").read_text())
        self.assertEqual(metadata["source_url"], pension.CALPERS_PRINT_URL)
        self.assertEqual(metadata["source_html_sha256"], hashlib.sha256(self.cap.body(pension.CALPERS_PRINT_URL)).hexdigest())

    def test_14_context_actual_feeds(self):
        records = [row for row in self.cap.records if row["group"] == "context"]
        count = 0
        for row in records:
            url = row["url"]
            with patch.object(context, "urlopen", side_effect=self.cap.response):
                if "news.google.com" in url:
                    with patch.object(context, "_feed_url", return_value=url):
                        items, error = context.fetch_google_news("data center financing", days=10)
                elif any(host in url for host in ("federalreserve.gov", "sec.gov")):
                    items, error = context.fetch_primary_feed(url, url)
                else:
                    items, error = context.fetch_tier2_outbound(url, url)
                    self.assertTrue(all(context.assess_source(x["source_name"], x["source_url"], x["link"]).auto_eligible for x in items))
            self.assertFalse(error, url)
            self.assertTrue(items, url)
            count += 1
            print("Context", url, "items", len(items))
        self.assertEqual(count, 6)

    def test_15_context_403_isolated_and_later_recovers(self):
        feed = "https://datacenterrichness.substack.com/feed"
        google = next(r["url"] for r in self.cap.records if r["group"]=="context" and "news.google.com" in r["url"])
        def blocked(request, **kwargs):
            if request.full_url == feed:
                raise HTTPError(feed,403,"Forbidden",{},None)
            return self.cap.response(request, **kwargs)
        # Replay the captured historical feed configuration. The production
        # discovery routes have since changed; the isolation contract remains.
        with patch.object(context, "urlopen", side_effect=blocked), patch.object(context, "domain_news_queries", return_value=("data center financing",)), patch.object(context, "_feed_url", return_value=google), patch.object(context, "DIRECT_PUBLISHER_FEEDS", {}), patch.dict(context.TIER2_DISCOVERY_FEEDS, {"finance": (("Data Center Richness", feed),)}):
            _, audit, statuses = context.discover_domain("finance", as_of="2026-12-04", ground_candidates=False)
        self.assertTrue(audit)
        self.assertEqual(len([x for x in statuses if x.query == feed and x.status == "error" and "403" in x.error]), 1)
        self.assertTrue(any(x.provider == "google_news_rss" and x.status == "ok" for x in statuses))
        self.assertTrue(any(x.provider == "primary_feed" and x.status == "ok" for x in statuses))
        with patch.object(context, "urlopen", side_effect=self.cap.response):
            items, error = context.fetch_tier2_outbound("Data Center Richness", feed)
        self.assertFalse(error)
        self.assertTrue(items)

    def test_16_context_bad_body_is_not_empty_success(self):
        feed = "https://datacenterrichness.substack.com/feed"
        for body in (b"<html><body>Access denied</body></html>", b"<rss", b"", b"<rss><channel><item><title>Broken item</title></item></channel></rss>"):
            with patch.object(context, "urlopen", return_value=ReplayResponse(body,feed)):
                items, error = context.fetch_tier2_outbound("Data Center Richness", feed)
            self.assertFalse(items)
            self.assertTrue(error)
        with patch.object(context,"urlopen",return_value=ReplayResponse(b"<rss><channel></channel></rss>",feed)):
            self.assertEqual(context.fetch_tier2_outbound("Data Center Richness",feed),([],""))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    CAPTURE = Capture(Path(sys.argv[1]))
    unittest.main(argv=[sys.argv[0]], verbosity=2)
