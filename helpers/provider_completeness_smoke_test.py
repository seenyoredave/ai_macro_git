"""Offline regressions for source completeness and retained-state protection."""
from datetime import date, datetime
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
from loaders import debt_markets_loader as cmdi
from loaders import data_center_registry as registry
from loaders import current_context_discovery as context
from loaders.current_context_grounding import GroundingResult


def history(dates, rows):
    return pd.DataFrame(rows, columns=list(cmdi.DEBT_MARKET_SERIES)).assign(Date=pd.to_datetime(dates))


def feature(i):
    return {"attributes": {"OBJECTID": i, "name": f"Facility {i}", "state": "WA", "status": "operating"},
            "geometry": {"x": -122.0, "y": 47.0}}


def response(payload):
    r = Mock()
    r.json.return_value = payload
    return r


def manifest(*ids):
    return response({"objectIdFieldName": "OBJECTID", "objectIds": list(ids)})


def page(*ids, limited=False):
    return response({"features": [feature(i) for i in ids], "exceededTransferLimit": limited})


class ProviderCompletenessTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(cmdi, "eastern_now", return_value=datetime(2026, 12, 4, 12))
        clock.start()
        self.addCleanup(clock.stop)
        self.retained = history(["2026-10-23", "2026-10-30"], [[.2, .2, .1], [.3, .2, .2]])
        self.release = date(2026, 11, 25)

    def test_stale_workbook_cannot_advance_release(self):
        with self.assertRaisesRegex(ValueError, "expected at least 2026-11-20"):
            cmdi._reconcile_live_history(self.retained, self.retained, release_date=self.release)

    def test_stale_workbook_returns_retained_release_and_does_not_write(self):
        metadata = {"release_date": "2026-10-28", "retrieved_at_utc": "2026-10-28T15:00:00Z"}
        with patch.object(cmdi, "completed_debt_market_release", return_value=self.release), \
             patch.object(cmdi, "_load_local_history", return_value=self.retained), \
             patch.object(cmdi, "_load_metadata", return_value=metadata), \
             patch.object(cmdi, "_fetch_history", return_value=self.retained), \
             patch.object(cmdi, "_persist_local_history") as persist:
            result = cmdi._load_debt_markets_cached("token", True, 1, True)
        persist.assert_not_called()
        self.assertEqual(result["source_mode"], "archive_fallback")
        self.assertEqual(result["release_date"], "2026-10-28")
        self.assertEqual(result["snapshot_date"], "2026-10-30")

    def test_valid_release_preserves_prior_cells_and_revisions(self):
        live = history(["2026-10-30", "2026-11-06", "2026-11-13", "2026-11-20"], [[.4, None, .3], [.3, .2, .2], [.3, .2, .2], [.2, .2, .1]])
        result = cmdi._reconcile_live_history(self.retained, live, release_date=self.release)
        self.assertEqual(len(result), 5)
        self.assertEqual(result.iloc[1][list(cmdi.DEBT_MARKET_SERIES)].tolist(), [.4, .2, .3])
        self.assertEqual(result.Date.max(), pd.Timestamp("2026-11-20"))

    def test_incomplete_new_observations_rejected(self):
        live = history(["2026-11-06", "2026-11-13", "2026-11-20"], [[.2, .2, .1], [.2, None, .1], [.2, .2, .1]])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            cmdi._reconcile_live_history(self.retained, live, release_date=self.release)
        live.loc[2, list(cmdi.DEBT_MARKET_SERIES)[0]] = None
        with self.assertRaisesRegex(ValueError, "latest weekly observation"):
            cmdi._reconcile_live_history(self.retained, live, release_date=self.release)

    def test_missing_new_week_rejected(self):
        live = history(["2026-11-06", "2026-11-20"], [[.2, .2, .1], [.2, .2, .1]])
        with self.assertRaisesRegex(ValueError, "discontinuous"):
            cmdi._reconcile_live_history(self.retained, live, release_date=self.release)

    def test_future_observations_rejected(self):
        live = history(["2026-12-11"], [[.2, .2, .1]])
        with self.assertRaisesRegex(ValueError, "future observation"):
            cmdi._reconcile_live_history(self.retained, live, release_date=self.release)

    def test_complete_arcgis_inventory_two_requests(self):
        with patch.object(registry.requests, "get", side_effect=[manifest(1, 2), page(1, 2)]) as get:
            raw = registry._fractracker_raw_frame(force_refresh=True)
        self.assertEqual(raw.OBJECTID.tolist(), [1, 2])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["params"]["returnIdsOnly"], "true")
        self.assertEqual(get.call_args_list[1].kwargs["params"]["orderByFields"], "OBJECTID ASC")

    def test_truncated_page_completed_with_second_page(self):
        with patch.object(registry.requests, "get", side_effect=[manifest(1, 2, 3), page(1, 2, limited=True), page(3)]) as get:
            raw = registry._fractracker_raw_frame(force_refresh=True)
        self.assertEqual(raw.OBJECTID.tolist(), [1, 2, 3])
        self.assertEqual(get.call_args_list[2].kwargs["params"]["resultOffset"], 2)

    def test_missing_or_duplicate_id_rejects_refresh(self):
        for responses in ([manifest(1, 2), page(1)], [manifest(1, 2), page(1, limited=True), page(1)], [manifest(1, 2), page(1, 3)], [manifest(1, 1)]):
            with self.subTest(responses=responses), patch.object(registry.requests, "get", side_effect=responses):
                with self.assertRaises(ValueError):
                    registry._fractracker_raw_frame(force_refresh=True)

    def test_rejected_refresh_keeps_retained_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "retained.csv"
            pd.DataFrame([{"OBJECTID": 7, "name": "Retained facility", "state": "WA", "status": "operating", "lat": 47., "long": -122.}]).to_csv(path, index=False)
            before = path.read_bytes()
            with patch.object(registry, "FRACTRACKER_PATH", path), \
                 patch.object(registry, "repository_writes_enabled", return_value=True), \
                 patch.object(registry.requests, "get", side_effect=[manifest(1, 2), page(1)]), \
                 patch.object(registry, "atomic_write_csv") as write:
                frame, report = registry.load_fractracker_data_center_observations(force_refresh=True, allow_live=True, return_report=True)
            self.assertEqual(frame.Name.tolist(), ["Retained facility"])
            self.assertEqual(report["source_mode"], "retained_fallback")
            self.assertEqual(path.read_bytes(), before)
            write.assert_not_called()

    def test_successful_refresh_writes_after_normalization(self):
        with patch.object(registry, "repository_writes_enabled", return_value=True), \
             patch.object(registry.requests, "get", side_effect=[manifest(1, 2), page(1, 2)]), \
             patch.object(registry, "atomic_write_csv") as write:
            frame, report = registry.load_fractracker_data_center_observations(force_refresh=True, allow_live=True, return_report=True)
        self.assertEqual(report["source_mode"], "live_refresh")
        self.assertEqual(len(frame), 2)
        write.assert_called_once()
        self.assertEqual(write.call_args.args[0].OBJECTID.tolist(), [1, 2])

    def test_reader_without_retained_file_never_calls_provider(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(registry, "FRACTRACKER_PATH", Path(folder) / "missing.csv"), \
             patch.object(registry.requests, "get") as get:
            frame, report = registry.load_fractracker_data_center_observations(force_refresh=True, allow_live=False, return_report=True)
        self.assertTrue(frame.empty)
        self.assertEqual(report["source_mode"], "unavailable")
        get.assert_not_called()


    def test_existing_eligible_evidence_avoids_new_search(self):
        seed = {"event_id": "event-a", "source_url": "https://example.com/lead", "requires_approved_evidence": True}
        alt = {"event_id": "event-b", "source_url": "https://example.com/approved", "evidence_resolution_similarity": .9}
        search = Mock(side_effect=AssertionError("unnecessary external search"))
        ground = Mock(return_value=(dict(alt), GroundingResult(True, resolved_url=alt["source_url"])))
        with patch.object(context, "_known_event_evidence_alternatives", return_value=[alt]):
            rows = context._ground_domain_candidates([seed], [], domain="market", target_grounded=1, max_attempts=1,
                                                   grounder=ground, event_searcher=search)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_id"], "event-a")
        self.assertEqual(rows[0]["source_url"], alt["source_url"])
        self.assertEqual(rows[0]["evidence_resolution_mode"], "alternate_source")
        search.assert_not_called()
        ground.assert_called_once()

    def test_first_successful_search_avoids_remaining_queries(self):
        seed = {"event_id": "event-a", "source_url": "https://example.com/lead", "requires_approved_evidence": True,
                "lookback_days": 7}
        alt = {"source_url": "https://example.com/approved", "evidence_resolution_similarity": .9}
        search = Mock(return_value=([{"title": "evidence"}], ""))
        ground = Mock(return_value=(dict(alt), GroundingResult(True, resolved_url=alt["source_url"])))
        statuses = []
        with patch.object(context, "_known_event_evidence_alternatives", return_value=[]), \
             patch.object(context, "_event_resolution_queries", return_value=["first", "second"]), \
             patch.object(context, "_alternate_evidence_candidate", return_value=alt):
            rows = context._ground_domain_candidates([seed], [], domain="market", target_grounded=1, max_attempts=1,
                                                   grounder=ground, event_searcher=search, statuses=statuses)
        self.assertEqual(len(rows), 1)
        search.assert_called_once_with("first", days=7)
        self.assertEqual(len(statuses), 1)
        ground.assert_called_once()

    def test_failed_existing_evidence_still_allows_independent_search(self):
        seed = {"event_id": "event-a", "source_url": "https://example.com/lead", "requires_approved_evidence": True}
        known = {"source_url": "https://example.com/known", "evidence_resolution_similarity": .9}
        alt = {"source_url": "https://example.com/approved", "evidence_resolution_similarity": .8}
        search = Mock(return_value=([{"title": "evidence"}], ""))
        ground = Mock(side_effect=[(None, GroundingResult(False, reason="unavailable")),
                                  (dict(alt), GroundingResult(True, resolved_url=alt["source_url"]))])
        with patch.object(context, "_known_event_evidence_alternatives", return_value=[known]), \
             patch.object(context, "_event_resolution_queries", return_value=["first"]), \
             patch.object(context, "_alternate_evidence_candidate", return_value=alt):
            rows = context._ground_domain_candidates([seed], [], domain="market", target_grounded=1, max_attempts=1,
                                                   grounder=ground, event_searcher=search)
        self.assertEqual(len(rows), 1)
        self.assertEqual(ground.call_count, 2)
        search.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
