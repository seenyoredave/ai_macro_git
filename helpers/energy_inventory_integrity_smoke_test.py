"""Offline EIA inventory validation and related-table persistence contracts."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
from loaders import energy_market_loader as e
from helpers import atomic_io


def fixture():
    row = {"Plant ID": 10, "Generator ID": "G1", "Technology": "Batteries",
           "Plant State": "WA", "Status": "Operating", "Nameplate Capacity (MW)": 2.,
           "Net Summer Capacity (MW)": 2., "Net Winter Capacity (MW)": 2.,
           "Nameplate Energy Capacity (MWh)": 8., "Latitude": 47., "Longitude": -122.,
           "Planned Retirement Year": 2030, "Planned Retirement Month": 12}
    planned = {**row, "Generator ID": "G2", "Planned Operation Year": 2027,
               "Planned Operation Month": 3, "Status": "Planned"}
    return {"Operating": pd.DataFrame([row]), "Planned": pd.DataFrame([planned])}


def parse(sheets):
    with patch.object(e.pd, "read_excel", return_value=sheets) as read:
        result = e._parse_generators(b"fixture")
    assert read.call_count == 2, "Expected data and literal identity reads"
    return result


class InventoryTests(unittest.TestCase):
    def test_valid_inventory(self):
        result = parse(fixture())
        self.assertEqual(result["capacity_snapshot"]["Storage Energy MWh"].iloc[0], 8.)
        self.assertEqual(set(result["generator_pipeline"]["Pipeline Type"]), {"Addition", "Retirement"})

    def test_literal_generator_id_excel_and_csv(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory
        from pathlib import Path
        sheets = fixture()
        sheets["Operating"]["Generator ID"] = "NA"
        sheets["Planned"]["Generator ID"] = "01"
        workbook = BytesIO()
        with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
            for name, frame in sheets.items():
                frame.to_excel(writer, sheet_name=name, index=False, startrow=2)
        result = e._parse_generators(workbook.getvalue())
        self.assertEqual(result["operating_generators"]["Generator ID"].tolist(), ["NA"])
        self.assertEqual(set(result["generator_pipeline"]["Generator ID"]), {"NA", "01"})
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "generators.csv"
            result["generator_pipeline"].to_csv(path, index=False)
            self.assertEqual(set(e._read(path)["Generator ID"]), {"NA", "01"})

    def test_storage_column_missing(self):
        sheets = fixture()
        sheets["Operating"] = sheets["Operating"].drop(columns="Nameplate Energy Capacity (MWh)")
        with self.assertRaisesRegex(ValueError, "missing columns"):
            parse(sheets)

    def test_planned_column_missing(self):
        sheets = fixture()
        sheets["Planned"] = sheets["Planned"].drop(columns="Planned Operation Year")
        with self.assertRaisesRegex(ValueError, "missing columns"):
            parse(sheets)

    def test_duplicate_identity(self):
        sheets = fixture()
        sheets["Operating"] = pd.concat([sheets["Operating"]] * 2, ignore_index=True)
        with self.assertRaisesRegex(ValueError, "duplicate generator identity"):
            parse(sheets)

    def test_missing_identity(self):
        sheets = fixture()
        sheets["Planned"]["Generator ID"] = ""
        with self.assertRaisesRegex(ValueError, "missing generator identity"):
            parse(sheets)

    def test_invalid_capacity(self):
        for value in (None, -1., float("inf"), "invalid"):
            sheets = fixture()
            sheets["Operating"]["Nameplate Capacity (MW)"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid Nameplate Capacity"):
                parse(sheets)

    def test_storage_coverage_disappears(self):
        retained = parse(fixture())
        sheets = fixture()
        sheets["Operating"]["Nameplate Energy Capacity (MWh)"] = None
        with self.assertRaisesRegex(ValueError, "storage energy coverage missing"):
            e._validate_generator_replacement(parse(sheets), retained)

    def test_retirement_coverage_disappears(self):
        retained = parse(fixture())
        sheets = fixture()
        sheets["Operating"]["Planned Retirement Year"] = None
        with self.assertRaisesRegex(ValueError, "missing retained category"):
            e._validate_generator_replacement(parse(sheets), retained)

    def test_retained_inventory_replay(self):
        # Reconstruct sheet-shaped inputs from the retained source tables,
        # not a claim to have replayed the publisher's original workbook.
        operating = e._read(e.PATHS["operating_generators"])
        pipeline = e._read(e.PATHS["generator_pipeline"])
        planned = pipeline.loc[pipeline["Pipeline Type"].eq("Addition")].rename(columns={"Expected Year": "Planned Operation Year", "Expected Month": "Planned Operation Month"})
        result = parse({"Operating": operating, "Planned": planned})
        self.assertEqual(len(result["operating_generators"]), len(operating))
        self.assertEqual(len(result["generator_pipeline"]), len(pipeline))
        old = pd.read_csv(e.PATHS["capacity_snapshot"]).sort_values("Technology Group").reset_index(drop=True)
        new = result["capacity_snapshot"].sort_values("Technology Group").reset_index(drop=True)
        pd.testing.assert_frame_equal(old, new, check_dtype=False, rtol=1e-10)

    def test_bundle_rollback(self):
        old = parse(fixture())
        sheets = fixture()
        sheets["Operating"]["Nameplate Energy Capacity (MWh)"] = 9.
        new = parse(sheets)
        with TemporaryDirectory() as tmp:
            paths = {name: Path(tmp) / (name + ".csv") for name in old}
            for name, frame in old.items():
                frame.to_csv(paths[name], index=False)
            before = {name: p.read_bytes() for name, p in paths.items()}
            real_commit = atomic_io._commit
            calls = 0
            def fail_second(temp, target):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("simulated disk write failure")
                return real_commit(temp, target)
            with patch.object(e, "PATHS", paths), patch.object(e, "REFRESH_SCOPES", {"all": {"generators"}}), patch.object(e, "repository_writes_enabled", return_value=True), patch.object(e, "_latest_generator_url", return_value="https://example.invalid/generators.xlsx"), patch.object(e, "_get", return_value=b"fixture") as get, patch.object(e, "_parse_generators", return_value=new), patch.object(e, "_load_local", side_effect=lambda: {name: pd.read_csv(p) for name,p in paths.items()}), patch.object(atomic_io, "_commit", side_effect=fail_second):
                _, errors, refreshed, _ = e._refresh()
            get.assert_called_once()
            self.assertIn("generators", errors)
            self.assertEqual(refreshed, [])
            self.assertEqual(before, {name: p.read_bytes() for name,p in paths.items()})
            # A valid replacement commits all three related tables.
            with patch.object(e, "PATHS", paths), patch.object(e, "REFRESH_SCOPES", {"all": {"generators"}}), patch.object(e, "repository_writes_enabled", return_value=True), patch.object(e, "_latest_generator_url", return_value="https://example.invalid/generators.xlsx"), patch.object(e, "_get", return_value=b"fixture"), patch.object(e, "_parse_generators", return_value=new), patch.object(e, "_load_local", side_effect=lambda: {name: pd.read_csv(p) for name,p in paths.items()}):
                _, errors, refreshed, _ = e._refresh()
            self.assertFalse(errors)
            self.assertEqual(set(refreshed), set(old))
            self.assertEqual(pd.read_csv(paths["capacity_snapshot"])["Storage Energy MWh"].iloc[0], 9.)


if __name__ == "__main__":
    unittest.main(verbosity=2)
