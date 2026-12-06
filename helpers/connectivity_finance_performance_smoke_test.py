"""Offline equivalence and input-isolation contracts for the v3.0.9.13 engines."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
from analytics import deployment_funding_mix as finance
from loaders import connectivity_loader as connectivity


class ConnectivityPerformanceTests(unittest.TestCase):
    def test_vectorized_matches_scalar_reference_across_batches(self):
        rng = np.random.default_rng(721)
        targets = pd.DataFrame({"Facility": [f"F{i}" for i in range(80)],
                                "Latitude": rng.uniform(20, 49, 80),
                                "Longitude": rng.uniform(-125, -65, 80)})
        origins = pd.DataFrame({"Latitude": rng.uniform(20, 49, 270),
                                "Longitude": rng.uniform(-125, -65, 270)})
        origins.loc[129, "Latitude"] = np.nan
        targets.loc[3, "Longitude"] = np.nan
        names, miles = connectivity._nearest_markets(origins, targets, "Facility")
        for i, origin in enumerate(origins.itertuples(index=False)):
            distances = [connectivity._haversine_miles(origin.Latitude, origin.Longitude, target.Latitude, target.Longitude)
                         for target in targets.itertuples(index=False)]
            if np.isnan(distances).all():
                self.assertEqual(names[i], "")
                self.assertTrue(np.isnan(miles[i]))
            else:
                best = np.nanargmin(distances)
                self.assertEqual(names[i], targets.iloc[best]["Facility"])
                self.assertAlmostEqual(miles[i], distances[best], places=10)

    def test_ties_missing_coordinates_and_input_order(self):
        origins = pd.DataFrame({"Latitude": ["0", 0, "bad", 90], "Longitude": [0, 1, 0, 0]}, index=[4, 2, 9, 7])
        targets = pd.DataFrame({"Facility": ["first", "second", "invalid", "pole"],
                                "Latitude": [0, 0, np.nan, 90], "Longitude": [-1, 1, 0, 0]}, index=[9, 8, 7, 6])
        names, miles = connectivity._nearest_markets(origins, targets, "Facility")
        self.assertEqual(names, ["first", "second", "", "pole"])
        self.assertEqual(miles[1], 0.)
        self.assertTrue(np.isnan(miles[2]))
        self.assertEqual(miles[3], 0.)

    def test_missing_target_schema_and_empty_origins(self):
        origins = pd.DataFrame({"Latitude": [0.], "Longitude": [0.]})
        for targets in (None, pd.DataFrame(), pd.DataFrame({"Latitude": [0.]})):
            names, miles = connectivity._nearest_markets(origins, targets, "Facility")
            self.assertEqual(names, [""])
            self.assertTrue(np.isnan(miles[0]))
        names, miles = connectivity._nearest_markets(origins.iloc[:0], pd.DataFrame(), "Facility")
        self.assertEqual(names, [])
        self.assertEqual(len(miles), 0)


def fixtures():
    fundamentals, commitments, debt = [], [], []
    for ticker in ("META", "MSFT"):
        for year, debt_amount, capex, ocf, cash, commitment in ((2024, 80., 20., 40., 10., 30.), (2025, 100., 30., 60., 15., 60.), (2026, 130., 40., 80., 20., 100.)):
            period = f"{year}-06-30"
            filed = f"{year}-07-30"
            observation = f"{year}-08-09"
            fundamentals.append({"Ticker": ticker, "Date": observation,
                "Financial Period End": period, "Financial Filing Date": filed,
                "OCF Period End": period, "CapEx Period End": period, "Debt Period End": period, "Cash Period End": period,
                "Operating Cash Flow": ocf, "CapEx": capex, "Cash": cash, "Total Debt": debt_amount,
                "OCF Quarters": 4, "CapEx Quarters": 4, "Debt Definition": "matched", "Cash Definition": "cash"})
            debt.append({"Ticker": ticker, "Period End": period, "Filing Date": filed, "Debt": debt_amount, "Definition": "matched"})
            commitments.append({"Ticker": ticker, "As Of Date": period, "Filing Date": filed,
                                "Uncommenced Leases": commitment, "Purchase or Contractual Commitments": 0.})
    f, c, d = map(pd.DataFrame, (fundamentals, commitments, debt))
    # Latest filing is after the last fundamentals observation; cannot be used by historical debt selection.
    d.loc[len(d)] = ["META", "2026-09-30", "2026-10-31", 999., "matched"]
    return f, c, d


class FinancePerformanceTests(unittest.TestCase):
    def calculate(self, f, c, d):
        return finance.calculate_deployment_funding_mix({}, fundamentals_history=f, commitments_history=c,
                                                        commitments_df=c, debt_observations=d)

    def test_full_history_and_current_values(self):
        f, c, d = fixtures()
        result = self.calculate(f, c, d)
        history = result["history"].set_index("Date")
        expected = [(2024, 2., .5, np.nan, 1.5), (2025, 2., .5, 20/30, 2.), (2026, 2., .5, 30/40, 2.5)]
        for year, *values in expected:
            np.testing.assert_allclose(history.loc[pd.Timestamp(f"{year}-08-09")].to_numpy(dtype=float), values, equal_nan=True)
        current = result["current"]
        self.assertEqual(current["total_debt"], 260.)
        self.assertEqual(current["prior_year_total_debt"], 200.)
        self.assertEqual(current["debt_financing_companies"], 2)
        self.assertEqual(current["commitment_companies"], 2)
        self.assertEqual(current["debt_financing_pulse"], .75)
        self.assertEqual(current["forward_commitment_load"], 2.5)
        self.assertEqual(result["series"]["debt_financing_pulse"]["Value"].tolist(), [20/30, .75])

    def test_normalizes_once_and_does_not_mutate_inputs_or_reuse_stale_matches(self):
        f, c, d = fixtures()
        originals = [frame.copy(deep=True) for frame in (f, c, d)]
        with (patch.object(finance, "_normalize_fundamentals", wraps=finance._normalize_fundamentals) as nf,
              patch.object(finance, "_normalize_debt_observations", wraps=finance._normalize_debt_observations) as nd):
            first = self.calculate(f, c, d)
            self.assertEqual(nf.call_count, 1)
            self.assertEqual(nd.call_count, 1)
        for actual, original in zip((f, c, d), originals):
            assert_frame_equal(actual, original)
        d.loc[d["Period End"].eq("2026-06-30"), "Debt"] = 150.
        second = self.calculate(f, c, d)
        self.assertEqual(first["current"]["debt_financing_pulse"], .75)
        self.assertEqual(second["current"]["debt_financing_pulse"], 1.25)

    def test_legacy_debt_fallback_and_empty_input(self):
        f, c, _ = fixtures()
        result = self.calculate(f, c, pd.DataFrame())
        self.assertEqual(result["current"]["debt_financing_pulse"], .75)
        self.assertEqual(result["current"]["debt_financing_companies"], 2)
        empty = self.calculate(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
        self.assertTrue(empty["history"].empty)
        self.assertEqual(empty["current"]["cohort_companies"], 0)

    def test_stable_snapshot_ties_and_no_future_commitments(self):
        f, c, d = fixtures()
        tie = f.loc[(f["Ticker"] == "META") & (f["Date"] == "2025-08-09")].copy()
        tie["Operating Cash Flow"] = 90.
        f = pd.concat([f, tie], ignore_index=True)
        snapshot = finance._latest_fundamentals_snapshot(f, "2025-08-09")
        self.assertEqual(snapshot.loc[snapshot["Ticker"].eq("META"), "Operating Cash Flow"].iloc[0], 90.)
        # A future filing with a larger commitment cannot enter earlier history.
        c.loc[len(c)] = ["META", "2027-06-30", "2027-07-30", 999., 0.]
        result = self.calculate(f, c, d)
        history = result["history"].set_index("Date")
        self.assertEqual(history.loc[pd.Timestamp("2025-08-09"), "Internal Funding Coverage"], 2.5)
        self.assertEqual(history.loc[pd.Timestamp("2025-08-09"), "Forward Commitment Load"], 2.)


if __name__ == "__main__":
    unittest.main(verbosity=2)
