"""Offline construction acquisition checks plus optional original-source replay.

Run from the repository root. Synthetic workbooks preserve the known published
sheet and header layout; retained numeric data is read from the repository.
Supply the infrastructure capture ZIP as the optional first argument to also
replay the original BTOS national and sector workbooks. No live requests or
production-state writes occur.
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main, mock
from zipfile import ZipFile

import numpy as np
import pandas as pd
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import census as c, infrastructure_loader as i, construction_loader as m

CAPTURE = None
PRIVATE = i.PRIVATE_SERIES
PUBLIC = i.PUBLIC_SERIES
COLUMNS = [*PRIVATE.values(), *PUBLIC.values()]
MACRO = ["Data Center Construction", "Private Nonresidential Construction"]


def workbook(frame, *, sheet, series):
    book = Workbook()
    ws = book.active
    ws.title = sheet
    ws.append(["Value of Construction Put in Place"])
    ws.append(["Seasonally adjusted annual rates"])
    ws.append(["Millions of dollars"])
    ws.append(["Date", *series])
    for row in frame.itertuples(index=False, name=None):
        by_column = dict(zip(frame.columns, row))
        day = pd.Timestamp(by_column["Observation Date"])
        vals = [by_column[name] for name in series.values()]
        ws.append([day.strftime("%b-%y") + "r", *[None if pd.isna(v) else float(v) for v in vals]])
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def fixture():
    days = pd.date_range("2026-07-01", "2026-10-01", freq="MS")
    frame = pd.DataFrame({"Observation Date": days})
    for j, col in enumerate(COLUMNS, 1):
        frame[col] = np.arange(4, dtype=float) + 100 * j
    return frame


class ConstructionTests(TestCase):
    def test_shared_parser_and_legacy_macro_agree(self):
        old = fixture()
        private = workbook(old, sheet="Private SA", series=PRIVATE)
        public = workbook(old, sheet="Public SA", series=PUBLIC)
        merged = i.parse_private_infrastructure_workbook(private).merge(i.parse_public_infrastructure_workbook(public), on="Observation Date", validate="one_to_one")
        pd.testing.assert_frame_equal(merged[old.columns], old, check_dtype=False)
        pd.testing.assert_frame_equal(m.parse_private_construction_workbook(private), old[["Observation Date", *MACRO]], check_dtype=False)

    def test_month_formats(self):
        for value in ("Oct-26p", "Oct-26 r", pd.Timestamp("2026-10-01")):
            self.assertEqual(c.parse_census_month(value), pd.Timestamp("2026-10-01"))

    def test_duplicate_month_rejected(self):
        data = fixture()
        data = pd.concat([data, data.tail(1)], ignore_index=True)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            i.parse_private_infrastructure_workbook(workbook(data, sheet="Private SA", series=PRIVATE))

    def test_incomplete_latest_row_rejected(self):
        data = fixture()
        data.loc[3, "Data Center Construction"] = np.nan
        with self.assertRaisesRegex(ValueError, "incomplete latest"):
            i.parse_private_infrastructure_workbook(workbook(data, sheet="Private SA", series=PRIVATE))

    def test_invalid_numeric_rejected(self):
        data = fixture()
        data.loc[2, "Data Center Construction"] = -1
        with self.assertRaisesRegex(ValueError, "invalid spending"):
            i.parse_private_infrastructure_workbook(workbook(data, sheet="Private SA", series=PRIVATE))

    def test_actual_retained_macro_history_preserved(self):
        history = pd.read_csv(ROOT / "data/data_center_construction_history.csv", parse_dates=["Observation Date"])
        history = history[["Observation Date", *MACRO]].sort_values("Observation Date").reset_index(drop=True)
        for fresh in (history, history.tail(2)):
            merged = c.merge_construction_history(history, fresh, columns=MACRO)
            pd.testing.assert_frame_equal(merged, history, check_dtype=False)
        revised = history.tail(2).copy()
        revised.loc[revised.index[-1], MACRO[0]] += 1  # synthetic publisher revision
        out = c.merge_construction_history(history, revised, columns=MACRO)
        self.assertEqual(len(out), len(history))
        self.assertEqual(out.iloc[-1][MACRO[0]], history.iloc[-1][MACRO[0]] + 1)
        pd.testing.assert_frame_equal(out.iloc[:-1], history.iloc[:-1], check_dtype=False)

    def test_retained_history_precedes_series_introduction(self):
        frame = fixture()
        frame.loc[0, PUBLIC["Public Highway and street"]] = np.nan
        frame.loc[0, MACRO[0]] = np.nan
        merged = c.merge_construction_history(pd.DataFrame(), frame, columns=COLUMNS)
        pd.testing.assert_frame_equal(merged, frame, check_dtype=False)

    def test_reject_stale_and_gapped_releases(self):
        old = fixture()
        with self.assertRaisesRegex(ValueError, "older than retained"):
            c.merge_construction_history(old, old.iloc[:-1], columns=COLUMNS)
        with self.assertRaisesRegex(ValueError, "missing months"):
            c.merge_construction_history(old, old.drop(index=1), columns=COLUMNS)
        bad = old.tail(1).copy()
        bad["Observation Date"] = pd.Timestamp("2026-12-01")
        with self.assertRaisesRegex(ValueError, "gap after retained"):
            c.merge_construction_history(old, bad, columns=COLUMNS)

    def test_reject_disappearing_observation_and_zero_denominator(self):
        old = fixture()
        bad = old.copy()
        bad.loc[0, MACRO[0]] = np.nan
        with self.assertRaisesRegex(ValueError, "removed observations"):
            c.merge_construction_history(old, bad, columns=COLUMNS)
        bad = old.copy()
        bad.loc[3, MACRO[1]] = 0
        with self.assertRaisesRegex(ValueError, "invalid latest"):
            c.merge_construction_history(old, bad, columns=COLUMNS)

    def test_private_public_release_alignment(self):
        old = fixture()
        private = mock.Mock(content=workbook(old, sheet="Private SA", series=PRIVATE))
        public = old.iloc[:-1][["Observation Date", *PUBLIC.values()]]
        with mock.patch.object(i.requests, "get", return_value=private) as get, mock.patch.object(i, "_load_local_construction_history", return_value=old.iloc[:-1]), mock.patch.object(i, "fetch_public_vip", return_value=public) as api:
            with self.assertRaisesRegex(ValueError, "release months differ"):
                i._load_live_construction()
        self.assertEqual(get.call_count, 1)
        self.assertEqual(api.call_count, 1)

    def test_bundle_persists_coherent_projection(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            full, macro, manifest = root / "full.csv", root / "macro.csv", root / "manifest.csv"
            pd.DataFrame([{"source_id": "census-vip-construction", "retrieval_date": "2026-01-01", "derived_sha256": "old"}]).to_csv(manifest, index=False)
            with mock.patch.multiple(i, CONSTRUCTION_HISTORY_PATH=full, DATA_CENTER_CONSTRUCTION_HISTORY_PATH=macro, INFRASTRUCTURE_SOURCE_MANIFEST_PATH=manifest), mock.patch.object(i, "repository_writes_enabled", return_value=True):
                i._persist_construction_bundle(fixture())
            pd.testing.assert_frame_equal(pd.read_csv(full)[["Observation Date", *MACRO]], pd.read_csv(macro), check_dtype=False)
            self.assertEqual(pd.read_csv(manifest).iloc[0]["coverage_period"], "2026-07-01 through 2026-10-01")
            from hashlib import sha256
            self.assertEqual(pd.read_csv(manifest).iloc[0]["derived_sha256"], sha256(full.read_bytes()).hexdigest())

    def test_failed_write_does_not_promote_candidate(self):
        old = fixture()
        changed = old.copy()
        changed.loc[3, MACRO[0]] += 10
        empty = pd.DataFrame()
        registry = {key: empty for key in ("campuses", "observations", "entities", "membership", "unresolved_observations")}
        registry.update(summary={}, retained=True)
        entry = getattr(i.load_infrastructure_data, "__wrapped__", i.load_infrastructure_data)
        with mock.patch.multiple(i, _load_local_construction_history=mock.Mock(return_value=old), _load_live_construction=mock.Mock(return_value=changed), _persist_construction_bundle=mock.Mock(side_effect=OSError("simulated disk failure")), load_retained_universal_data_center_registry=mock.Mock(return_value=registry), load_compute_manufacturing_data=mock.Mock(return_value={}), load_data_center_inventory=mock.Mock(return_value={}), load_data_center_identity_decisions=mock.Mock(return_value=empty), infrastructure_attribution=mock.Mock(return_value={})): 
            out = entry(force_construction_refresh=True, allow_construction_live=True)
        self.assertEqual(out["construction_source"], "Census Retained History")
        self.assertIn("construction", out["refresh_report"]["errors"])
        self.assertNotIn("construction", out["refresh_report"]["refreshed_datasets"])
        pd.testing.assert_frame_equal(out["construction_history"], old)

    def test_reader_does_not_fetch_construction(self):
        old = fixture()[["Observation Date", *MACRO]]
        entry = getattr(m.load_data_center_construction, "__wrapped__", m.load_data_center_construction)
        with mock.patch.object(m, "_load_local_construction_history", return_value=old), mock.patch.object(m.requests, "get", side_effect=AssertionError("network not permitted")):
            result = entry(force_refresh=True, allow_live=False)
        self.assertEqual(result["source"], "Census Local History")
        self.assertEqual(result["value"], old.iloc[-1][MACRO[0]])

    def test_repository_original_workbooks_when_present(self):
        folder = ROOT / "data/infrastructure/raw/census"
        private, public = folder / "privsatime.xlsx", folder / "pubsatime.xlsx"
        if not private.is_file() or not public.is_file():
            self.skipTest("original repository workbooks not available in this checkout")
        a = i.parse_private_infrastructure_workbook(private.read_bytes())
        b = i.parse_public_infrastructure_workbook(public.read_bytes())
        self.assertFalse(a.empty)
        self.assertFalse(b.empty)
        pd.testing.assert_frame_equal(m.parse_private_construction_workbook(private.read_bytes()), a.dropna(subset=[MACRO[0]])[["Observation Date", *MACRO]].reset_index(drop=True))

    def test_captured_btos_release(self):
        if CAPTURE is None:
            self.skipTest("supply infrastructure capture ZIP for original BTOS replay")
        from loaders import adoption_loader as a
        with ZipFile(CAPTURE) as archive:
            national = a.parse_btos_national_workbook(archive.read("responses/btos/National.xlsx"))
            sector = a.parse_btos_sector_workbook(archive.read("responses/btos/Sector.xlsx"))
        self.assertEqual(len(national), 27)
        self.assertEqual(len(sector), 20)
        self.assertEqual(national.iloc[-1]["Date"], pd.Timestamp("2026-12-03"))
        self.assertEqual(sector["Observation Date"].unique().tolist(), [pd.Timestamp("2026-12-03")])
        self.assertAlmostEqual(national.iloc[-1]["Current AI Use"], 24.6)
        self.assertAlmostEqual(national.iloc[-1]["Current AI Use SE"], .32)
        self.assertAlmostEqual(national.iloc[-1]["Expected AI Use"], 28.3)
        self.assertAlmostEqual(national.iloc[-1]["Expected AI Use SE"], .40)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1].endswith(".zip"):
        CAPTURE = sys.argv.pop(1)
    main(verbosity=2)
