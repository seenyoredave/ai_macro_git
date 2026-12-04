"""Replay actual discovery feeds and offline fault-injection tests.

Run: python helpers/current_context_acquisition_replay_test.py /path/to/AI_Macro_gamma_capture_*.zip
All state changes are made to temporary directories. No network or model calls.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import current_context_discovery as discovery
from loaders import current_context_daily as daily
from loaders import current_context_loader as reader

CAPTURE = None


class Capture:
    def __init__(self, path):
        with ZipFile(path) as archive:
            index = json.loads(archive.read("capture_index.json"))
            self.responses = {}
            for row in index["records"]:
                if row["group"] != "context" or not row.get("ok"):
                    continue
                raw = archive.read(row["path"])
                if sha256(raw).hexdigest() != row["sha256"]:
                    raise ValueError("Capture checksum mismatch")
                self.responses[row["url"]] = raw
        self.calls = Counter()
        self.lock = Lock()

    def __call__(self, request, **kwargs):
        url = request.full_url
        with self.lock:
            self.calls[url] += 1
        return BytesIO(self.responses[url])


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.cap = Capture(CAPTURE)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = {"base": self.root, "registry": self.root / "registry.csv",
                      "audit": self.root / "audit.csv", "manifest": self.root / "manifest.json",
                      "daily_lock": self.root / ".daily_refresh"}
        self.google = next(url for url in self.cap.responses if "news.google.com" in url)
        self.sec = next(url for url in self.cap.responses if "sec.gov" in url)
        self.tier2 = "https://abnormalreturns.com/feed"
        self.prior = {"as_of": "2026-12-03", "retrieved_at": "2026-12-03T12:00:00Z", "snapshot_id": "prior-packet",
                      "discovery_version": discovery.DISCOVERY_VERSION, "fetch_status": [], "selected": {"market": [{"event_id": "prior"}]}}

    def refresh(self):
        return discovery.refresh_current_context(as_of="2026-12-04", audit_path=self.paths["audit"],
                manifest_path=self.paths["manifest"], registry_path=self.paths["registry"])

    def seed(self, manifest):
        self.paths["manifest"].write_text(json.dumps(manifest))
        return self.paths["manifest"].read_bytes()

    def test_01_six_captured_feeds(self):
        counts = {}
        with patch.object(discovery, "urlopen", side_effect=self.cap):
            for url in self.cap.responses:
                if url == self.google:
                    with patch.object(discovery, "_feed_url", return_value=url):
                        items, error = discovery.fetch_google_news("data center financing", days=10)
                elif "federalreserve.gov" in url or "sec.gov" in url:
                    items, error = discovery.fetch_primary_feed(url, url)
                else:
                    items, error = discovery.fetch_tier2_outbound(url, url)
                self.assertFalse(error, url)
                self.assertTrue(items, url)
                counts[url] = len(items)
        self.assertEqual(len(counts), 6)
        print("Captured feed counts:", counts)

    def test_02_duplicate_url_concurrent_replay_single_request(self):
        token = discovery._RUN_FEEDS.set(discovery._RunFeedCache())
        self.addCleanup(discovery._RUN_FEEDS.reset, token)
        start, release = Event(), Event()
        def response(request, **kwargs):
            start.set()
            self.assertTrue(release.wait(3))
            return self.cap(request, **kwargs)
        with patch.object(discovery, "urlopen", side_effect=response):
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(copy_context().run, discovery.fetch_primary_feed, str(i), self.sec) for i in range(4)]
                self.assertTrue(start.wait(3))
                release.set()
                results = [future.result(timeout=4) for future in futures]
        self.assertEqual(self.cap.calls[self.sec], 1)
        self.assertEqual(discovery._RUN_FEEDS.get().reuses, 3)
        for i, (items, error) in enumerate(results):
            self.assertFalse(error)
            self.assertTrue(items)
            self.assertTrue(all(item["source_name"] == str(i) for item in items))
        results[0][0][0]["title"] = "mutated"
        self.assertNotEqual(results[1][0][0]["title"], "mutated")

    def test_03_failed_fetch_not_repeated_but_next_run_recovers(self):
        cache = discovery._RunFeedCache()
        token = discovery._RUN_FEEDS.set(cache)
        try:
            with patch.object(discovery, "urlopen", side_effect=HTTPError(self.tier2,403,"Forbidden",{},None)) as fetch:
                for _ in range(2):
                    items, error = discovery.fetch_tier2_outbound("Abnormal Returns", self.tier2)
                    self.assertFalse(items)
                    self.assertIn("403", error)
                self.assertEqual(fetch.call_count, 1)
        finally:
            discovery._RUN_FEEDS.reset(token)
        with patch.object(discovery,"urlopen",side_effect=self.cap):
            items, error = discovery.fetch_tier2_outbound("Abnormal Returns",self.tier2)
        self.assertFalse(error)
        self.assertTrue(items)

    def test_04_bad_body_not_empty_success(self):
        for body in (b"<html><body>Access denied</body></html>",b"<rss",b"",b"<rss><channel><item><title>broken</title></item></channel></rss>"):
            with patch.object(discovery,"urlopen",return_value=BytesIO(body)):
                items,error = discovery.fetch_tier2_outbound("Abnormal Returns",self.tier2)
                self.assertFalse(items)
                self.assertTrue(error)
        with patch.object(discovery,"urlopen",return_value=BytesIO(b"<rss><channel></channel></rss>")):
            self.assertEqual(discovery.fetch_tier2_outbound("Abnormal Returns",self.tier2),([],""))

    def test_05_cross_domain_exceptions_isolated_and_logged(self):
        def domain(domain, **kwargs):
            return [], [], [discovery.FetchStatus(domain,"fixture","query",10,"ok",0)]
        with patch.object(discovery,"discover_domain",side_effect=domain), \
             patch.object(discovery,"discover_global",side_effect=RuntimeError("global fixture")), \
             patch.object(discovery,"discover_approved_sources",side_effect=ValueError("approved fixture")):
            report = self.refresh()
        errors = {r["domain"]: r["error"] for r in report["fetch_status"] if r["status"] == "error"}
        self.assertIn("global fixture",errors["global"])
        self.assertIn("approved fixture",errors["approved_sources"])
        self.assertEqual(report["publication_status"],"retained_no_new_qualified_events")

    def test_06_total_discovery_outage_preserves_all_files(self):
        expected = self.seed(self.prior)
        self.paths["audit"].write_bytes(b"previous audit")
        self.paths["registry"].write_bytes(b"previous registry")
        def domain(domain, **kwargs):
            return [],[],[discovery.FetchStatus(domain,"fixture","query",10,"error",0,"offline fixture")]
        with patch.object(discovery,"discover_domain",side_effect=domain), \
             patch.object(discovery,"discover_global",side_effect=RuntimeError("global fixture")), \
             patch.object(discovery,"discover_approved_sources",side_effect=ValueError("approved fixture")):
            with self.assertRaisesRegex(RuntimeError,"All .* discovery attempts failed"):
                self.refresh()
        self.assertEqual(self.paths["manifest"].read_bytes(),expected)
        self.assertEqual(self.paths["audit"].read_bytes(),b"previous audit")
        self.assertEqual(self.paths["registry"].read_bytes(),b"previous registry")
        self.assertIsNone(discovery._RUN_FEEDS.get())

    def test_07_daily_failure_preserves_snapshot_and_can_retry(self):
        expected = self.seed(self.prior)
        with patch.object(daily,"current_context_paths",return_value=self.paths), \
             patch.object(daily,"repository_writes_enabled",return_value=True), \
             patch.object(daily,"refresh_current_context",side_effect=OSError("write rejected")) as refresh:
            for _ in range(2):
                report = daily.refresh_current_context_once_daily(as_of="2026-12-04")
                self.assertEqual(report["source_mode"],"failed_retained_fallback")
                self.assertEqual(report["snapshot_id"],"prior-packet")
                self.assertEqual(report["as_of"],"2026-12-03")
                self.assertEqual(report["attempted_as_of"],"2026-12-04")
                self.assertIn("write rejected",report["error"])
                self.assertTrue(report["refresh_required"])
            self.assertEqual(refresh.call_count,2)
        self.assertEqual(self.paths["manifest"].read_bytes(),expected)

    def test_08_old_same_day_failure_and_partial_retry(self):
        for manifest in ({"as_of":"2026-12-04","refresh_status":"failed_retained_fallback"},
                         {**self.prior,"as_of":"2026-12-04","fetch_status":[{"status":"error","error":"403"}]},
                         {**self.prior,"as_of":"2026-12-04","discovery_version":"3.10"}):
            self.seed(manifest)
            with patch.object(daily,"current_context_paths",return_value=self.paths), \
                 patch.object(daily,"repository_writes_enabled",return_value=True), \
                 patch.object(daily,"refresh_current_context",return_value=self.prior) as refresh:
                daily.refresh_current_context_once_daily(as_of="2026-12-04")
                refresh.assert_called_once()

    def test_09_same_day_valid_snapshot_not_refetched(self):
        self.seed({**self.prior,"as_of":"2026-12-04"})
        with patch.object(daily,"current_context_paths",return_value=self.paths), \
             patch.object(daily,"repository_writes_enabled",return_value=True), \
             patch.object(daily,"refresh_current_context",side_effect=AssertionError("unnecessary refresh")) as refresh:
            report = daily.refresh_current_context_once_daily(as_of="2026-12-04")
            self.assertEqual(report["refresh_status"],"already_current")
            refresh.assert_not_called()

    def test_10_reader_never_fetches_even_if_forced(self):
        expected = self.seed(self.prior)
        with patch.object(daily,"current_context_paths",return_value=self.paths), \
             patch.object(daily,"repository_writes_enabled",return_value=False), \
             patch.object(daily,"refresh_current_context",side_effect=AssertionError("Reader network")) as refresh, \
             patch.object(discovery,"urlopen",side_effect=AssertionError("Reader network")):
            report = daily.refresh_current_context_once_daily(as_of="2026-12-04",force=True)
            payload = reader.load_current_context(as_of="2026-12-04",path=self.paths["registry"])
            self.assertEqual(report["refresh_status"],"retained_read_only")
            self.assertEqual(report["snapshot_id"],"prior-packet")
            self.assertEqual(set(payload["by_domain"]),set(discovery.DOMAIN_KEYS))
            refresh.assert_not_called()
        self.assertEqual(self.paths["manifest"].read_bytes(),expected)

    def test_11_actual_feeds_shared_across_refresh_workers(self):
        # Exercise the real source transport + parallel orchestration using
        # two lane nominations of the same captured SEC feed. No publisher
        # article body is available in the fixture, so do not simulate it.
        def domain(domain,**kwargs):
            items,error = discovery.fetch_primary_feed("SEC",self.sec)
            return [],[],[discovery.FetchStatus(domain,"primary_feed",self.sec,10,"error" if error else "ok",len(items),error)]
        def global_lane(**kwargs):
            items,error = discovery.fetch_primary_feed("SEC",self.sec)
            return {d:[] for d in discovery.DOMAIN_KEYS},[],[discovery.FetchStatus("global","primary_feed",self.sec,10,"ok",len(items),error)]
        with patch.object(discovery,"discover_domain",side_effect=domain), \
             patch.object(discovery,"discover_global",side_effect=global_lane), \
             patch.object(discovery,"discover_approved_sources",side_effect=global_lane), \
             patch.object(discovery,"urlopen",side_effect=self.cap):
            for run in range(2):
                report = self.refresh()
                self.assertEqual(report["feed_transport"]["requests"],1)
                self.assertEqual(report["feed_transport"]["reused"],len(discovery.DOMAIN_KEYS)+1)
                self.assertEqual(self.cap.calls[self.sec],run+1)
                self.assertIsNone(discovery._RUN_FEEDS.get())

    def test_12_no_retained_snapshot_and_failure_reported_fatal(self):
        with patch.object(daily,"current_context_paths",return_value=self.paths), \
             patch.object(daily,"repository_writes_enabled",return_value=True), \
             patch.object(daily,"refresh_current_context",side_effect=RuntimeError("offline")):
            report = daily.refresh_current_context_once_daily(as_of="2026-12-04")
        self.assertEqual(report["source_mode"],"failed")
        self.assertFalse(self.paths["manifest"].exists())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    CAPTURE = Path(sys.argv[1])
    unittest.main(argv=[sys.argv[0]],verbosity=2)
