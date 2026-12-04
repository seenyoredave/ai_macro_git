"""Replay the original SEC Form PF releases in the owner-provided capture.

Usage: python helpers/sec_release_replay_test.py /path/to/AI_Macro_gamma_capture_*.zip
All writes use temporary directories. No network or model calls.
"""
from __future__ import annotations

import hashlib
import importlib.util
from datetime import datetime, timezone
import types
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import openpyxl
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import pe_industry_pipeline as pipeline
from tooling.repository_policy import is_automation_publication_path, is_owner_protected_path

CAPTURE = None


class SecReleaseReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with ZipFile(CAPTURE) as z:
            index = json.loads(z.read("capture_index.json"))
            cls.sources = {}
            for row in index["records"]:
                if row.get("ok") and (row["url"].startswith("https://www.sec.gov/") or "acg.org" in row["url"] or "mercercapital.com" in row["url"]):
                    content = z.read(row["path"])
                    if hashlib.sha256(content).hexdigest() != row["sha256"]:
                        raise ValueError("Captured SEC response hash mismatch")
                    cls.sources[row["url"]] = content
            cls.old_url = next(url for url in cls.sources if url.endswith("2025-q4-supporting-data.xlsx"))
            cls.new_url = next(url for url in cls.sources if url.endswith("2026-q1-supporting-data.xlsx"))
            cls.retained = z.read("local/data/private_capital/pe_industry_sec.csv")
            entry = next(row for row in index["local"] if row["path"].endswith("data/private_capital/pe_industry_sec.csv"))
            if hashlib.sha256(cls.retained).hexdigest() != entry["sha256"]:
                raise ValueError("Captured retained SEC CSV hash mismatch")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "pe_industry_sec.csv"
        self.path.write_bytes(self.retained)
        self.calls = []

    def fetch(self, url, source):
        self.assertEqual(source, "sec")
        self.calls.append(url)
        return self.sources[url]

    def publish(self):
        with patch.object(pipeline, "fetch", side_effect=self.fetch):
            return pipeline.refresh_source("sec", self.path)

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def mutate(self, url, fn):
        book = openpyxl.load_workbook(BytesIO(self.sources[url]))
        try:
            fn(book)
            out = BytesIO()
            book.save(out)
            return out.getvalue()
        finally:
            book.close()

    def test_01_original_workbooks_and_retained_revisions(self):
        result = self.publish()
        self.assertEqual(self.calls, [pipeline.SEC_INDEX, self.new_url, self.old_url])
        self.assertEqual(result["verified_revised_periods"], ["2023-12-31", "2024-12-31", "2025-12-31"])
        self.assertFalse(result["conflicting_periods"])
        old = pd.read_csv(BytesIO(self.retained), keep_default_na=False)
        new = pd.read_csv(self.path, keep_default_na=False)
        self.assertEqual(len(new), len(old))
        self.assertEqual(int((new.value != old.value).sum()), 9)
        ledger = json.loads(self.path.with_suffix(".revisions.json").read_text())
        self.assertEqual(len(ledger["revisions"]), 3)
        for vintage, url in [("2025Q4", self.old_url), ("2026Q1", self.new_url)]:
            body = (self.root / "sec_form_pf_releases" / f"{vintage}.xlsx").read_bytes()
            self.assertEqual(body, self.sources[url])
            self.assertEqual(ledger["releases"][vintage]["sha256"], hashlib.sha256(body).hexdigest())
        for a, b in zip(old.itertuples(), new.itertuples()):
            if a.value != b.value:
                print(f"{a.period} {a.metric}: {a.value} -> {b.value}")
        before = self.snapshot()
        self.calls.clear()
        self.assertEqual(self.publish()["status"], "unchanged")
        self.assertEqual(self.calls, [pipeline.SEC_INDEX, self.new_url])
        self.assertEqual(before, self.snapshot())

    def test_02_discovery_without_link_label(self):
        html = f'<a href="{self.new_url}">Download</a><a href="{self.old_url}">Archive</a><a href="{self.new_url}">Excel</a>'.encode()
        self.assertEqual(pipeline.discover_sec(html), self.new_url)

    def test_03_revision_note_not_required(self):
        # A test variation, not a new publisher observation. Remove only the
        # non-contract General note, preserving all numeric data and definitions.
        data = self.mutate(self.new_url, lambda w: setattr(w["Notes"]["B1"], "value", "Supporting tables"))
        with patch.object(pipeline, "fetch", side_effect=lambda url, source: data if url == self.new_url else self.fetch(url, source)):
            result = pipeline.refresh_source("sec", self.path)
        self.assertEqual(len(result["verified_revised_periods"]), 3)

    def test_04_wrong_units_fail_closed(self):
        body = self.mutate(self.new_url, lambda w: setattr(w["Notes"]["B6"], "value", str(w["Notes"]["B6"].value).replace("Billions", "Millions")))
        before = self.snapshot()
        with patch.object(pipeline, "fetch", side_effect=lambda url, source: body if url == self.new_url else self.fetch(url, source)):
            with self.assertRaisesRegex(pipeline.SourceFormatError, "definition or unit"):
                pipeline.refresh_source("sec", self.path)
        self.assertEqual(before, self.snapshot())

    def test_05_unavailable_old_release_preserves_state(self):
        before = self.snapshot()
        def fetch(url, source):
            if url == self.old_url:
                raise OSError("Archived publisher file unavailable")
            return self.fetch(url, source)
        with patch.object(pipeline, "fetch", side_effect=fetch):
            result = pipeline.run(out_dir=self.root, selected=("sec",))[0]
        self.assertEqual(result["status"], "retained_on_failure")
        self.assertEqual(before, self.snapshot())

    def test_06_tampered_retained_observation_rejected(self):
        old = pd.read_csv(self.path, keep_default_na=False)
        old.loc[0,"value"] += 1
        old.to_csv(self.path, index=False)
        before = self.snapshot()
        with self.assertRaisesRegex(pipeline.SourceFormatError, "do not reconcile"):
            self.publish()
        self.assertEqual(before, self.snapshot())

    def test_07_same_vintage_mutation_rejected(self):
        self.publish()
        before = self.snapshot()
        def change(book):
            ws = book["Tab.1.1"]
            col = next(c.column for c in ws[1] if c.value == "2025Q4")
            row = next(i for i in range(2,10) if ws.cell(i,1).value == "Private Equity Fund")
            ws.cell(row,col,ws.cell(row,col).value + 1)
        body = self.mutate(self.new_url, change)
        with patch.object(pipeline, "fetch", side_effect=lambda url, source: body if url == self.new_url else self.fetch(url, source)):
            with self.assertRaisesRegex(pipeline.SourceFormatError, "same-vintage"):
                pipeline.refresh_source("sec", self.path)
        self.assertEqual(before, self.snapshot())

    def test_08_later_release_without_old_remote_file(self):
        self.publish()
        next_url = self.new_url.replace("2026-q1", "2026-q2")
        def update(book):
            for name in ("Tab.1.1", "Tab.2.1", "Tab.2.3"):
                ws = book[name]
                last = next(cell.column for cell in ws[1] if cell.value == "2026Q1")
                ws.cell(1,last+1,"2026Q2")
                for row in range(2,10):
                    ws.cell(row,last+1,ws.cell(row,last).value)
                if name == "Tab.1.1":
                    col = next(cell.column for cell in ws[1] if cell.value == "2025Q4")
                    row = next(i for i in range(2,10) if ws.cell(i,1).value == "Private Equity Fund")
                    ws.cell(row,col,ws.cell(row,col).value + 1)
        # Simulated future revision of real capture; never published as data.
        data = self.mutate(self.new_url, update)
        calls = []
        def fetch(url, source):
            calls.append(url)
            if url == pipeline.SEC_INDEX:
                return f'<a href="{next_url}">Workbook</a>'.encode()
            if url == next_url:
                return data
            raise AssertionError("Previous releases should be obtained from local archive")
        with patch.object(pipeline, "fetch", side_effect=fetch):
            result = pipeline.refresh_source("sec", self.path)
        self.assertEqual(calls, [pipeline.SEC_INDEX, next_url])
        self.assertEqual(result["verified_revised_periods"], ["2025-12-31"])
        self.assertEqual(result["release_vintage"], "2026Q2")

    def test_09_older_release_cannot_regress(self):
        self.publish()
        before = self.snapshot()
        with patch.object(pipeline, "fetch", side_effect=lambda url, source: f'<a href="{self.old_url}">old</a>'.encode() if url == pipeline.SEC_INDEX else self.fetch(url, source)):
            with self.assertRaisesRegex(pipeline.SourceFormatError, "Regressed SEC release"):
                pipeline.refresh_source("sec", self.path)
        self.assertEqual(before, self.snapshot())

    def test_10_archive_publication_policy(self):
        for relative in ("data/private_capital/sec_form_pf_releases/2026Q1.xlsx", "data/private_capital/pe_industry_sec.revisions.json"):
            self.assertTrue(is_automation_publication_path(relative))
            self.assertTrue(is_owner_protected_path(relative))


    def test_11_automation_and_owner_share_release_path(self):
        from automation import refresh_graph as graph
        # Exercise actual production entry points. Unrelated liquidity and
        # Cambridge acquisition is isolated to keep this a SEC/ACG replay.
        other = {}
        for name in ("loaders.pe_us_liquidity_retained", "loaders.pe_us_returns_retained", "config.market_clock"):
            other[name] = types.ModuleType(name)
        other["loaders.pe_us_liquidity_retained"].PRODUCTION = self.root
        other["loaders.pe_us_liquidity_retained"].refresh = lambda **kw: []
        other["loaders.pe_us_returns_retained"].refresh = lambda **kw: {"source": "isolated_test", "status": "unchanged"}
        other["config.market_clock"].utc_now = lambda: datetime.now(timezone.utc)
        spec = importlib.util.spec_from_file_location("finance_release_replay", ROOT / "loaders/finance_domain_refresh.py")
        finance = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, other):
            spec.loader.exec_module(finance)
        def fetch(url, source):
            self.calls.append(url)
            return self.sources[url]
        with patch.object(pipeline, "PRODUCTION", self.root), patch.dict("os.environ", {"AI_MACRO_MODE": "automation"}), patch.object(pipeline, "fetch", side_effect=fetch):
            result = pipeline.run(out_dir=self.root, selected=("sec",))[0]
        self.assertEqual(result["status"], "updated")
        before = self.snapshot()
        self.calls.clear()
        with patch.object(finance, "refresh_private_capital", return_value={"source_mode": "checked_current", "providers": {}}), patch.object(pipeline, "PRODUCTION", self.root), patch.dict("os.environ", {"AI_MACRO_MODE": "developer"}), patch.object(pipeline, "fetch", side_effect=fetch), patch.object(finance, "load_refresh_graph_state", side_effect=lambda: graph.load_refresh_graph_state(self.root / "graph.json")), patch.object(finance, "save_refresh_graph_state", side_effect=lambda state: graph.save_refresh_graph_state(state, path=self.root / "graph.json")):
            result = finance.refresh_finance_pe_sources()
        self.assertEqual(result["industry"][0]["status"], "unchanged")
        self.assertEqual(result["industry"][1]["status"], "updated")
        self.assertEqual(self.calls.count(self.new_url), 1)
        self.assertNotIn(self.old_url, self.calls)
        self.assertFalse(result["errors"])
        for relative, body in before.items():
            self.assertEqual((self.root / relative).read_bytes(), body)
        self.assertIn("last_retrieval_at_utc", graph.load_refresh_graph_state(self.root / "graph.json")["nodes"]["pe_industry"])

    def test_12_public_mode_blocks_acquisition_before_network(self):
        with patch.object(pipeline, "PRODUCTION", self.root), patch.dict("os.environ", {"AI_MACRO_MODE": "public"}), patch.object(pipeline, "fetch", side_effect=AssertionError("Reader cannot acquire")):
            with self.assertRaises(PermissionError):
                pipeline.refresh_source("sec", self.path)

    def test_13_damaged_archive_does_not_publish(self):
        self.publish()
        (self.root / "sec_form_pf_releases/2025Q4.xlsx").write_bytes(b"damaged")
        before = self.snapshot()
        with self.assertRaisesRegex(pipeline.SourceFormatError, "Damaged SEC archived release"):
            self.publish()
        self.assertEqual(before, self.snapshot())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    CAPTURE = Path(sys.argv.pop())
    unittest.main(verbosity=2)
