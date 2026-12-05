"""Offline regression tests for market observation identity and dated fallbacks.

The 29-cell failure pattern is from the 2026-12-04 canonical publication's
source_status_json. Numerical values used below are synthetic test values,
not actual market quotes, fundamentals, or acquisition results.
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from config.sector_config import (  # noqa: E402
    UNIVERSE_VERSION, UNIVERSE_COUNTS, RETIRED_TICKERS, all_tickers, ticker_to_sector,
)
from loaders.market_freshness import merge_live_with_archive  # noqa: E402

COLS = ("Ticker", "Market Data Date", "Price", "Market Cap", "Enterprise Value",
        "Forward EV/EBIT", "P/E", "Beta", "Revenue", "CapEx", "CapEx Growth",
        "CapEx / OCF YoY Change", "FCF Margin YoY Change", "Net Debt / EBITDA YoY Change",
        "Operating Income", "Operating Margin", "Forward Revenue", "1Y Return",
        "YTD Return", "YTD Start Market Cap", "YTD Year")


def row(ticker, day="2026-12-04", **values):
    return {"Ticker": ticker, "Market Data Date": day, "Price": 100., **values}


def merge(fresh, retained, symbols, columns=COLS):
    return merge_live_with_archive(pd.DataFrame(fresh), pd.DataFrame(retained),
                                   symbols, required_columns=columns)


class MarketObservationTests(unittest.TestCase):
    def test_confirmed_universe_retirement(self):
        self.assertEqual(UNIVERSE_VERSION, "203x15-v2")
        self.assertEqual(UNIVERSE_COUNTS, {"sectors": 15, "tickers": 203})
        self.assertEqual(set(RETIRED_TICKERS), {"ROKU"})
        self.assertEqual(RETIRED_TICKERS["ROKU"]["sector"], "CONSUMER_AI")
        self.assertEqual(RETIRED_TICKERS["ROKU"]["event_date"], "2026-11-06")
        self.assertNotIn("ROKU", ticker_to_sector())
        self.assertEqual(len(set(all_tickers())), 203)

    def test_production_pattern(self):
        # The actual missing field identities from canonical snapshot
        # 01537bfe80111eb48f5d7725 (run 20261204T212719Z_52299bd1).
        gaps = {
            "AUR": ["FCF Margin YoY Change"], "CRWV": ["Beta"],
            "ELV": ["Net Debt / EBITDA YoY Change"], "GTLB": ["CapEx / OCF YoY Change"],
            "GWRE": ["Beta"], "HSAI": ["Forward EV/EBIT"],
            "HUM": ["Net Debt / EBITDA YoY Change"], "IREN": ["P/E", "Net Debt / EBITDA YoY Change"],
            "LITE": ["P/E"], "LMND": ["Operating Income", "Operating Margin"],
            "MET": ["Net Debt / EBITDA YoY Change"], "NBIS": ["P/E"],
            "OSCR": ["Net Debt / EBITDA YoY Change"], "PATH": ["Beta"],
            "PGR": ["Net Debt / EBITDA YoY Change"], "ROOT": ["Net Debt / EBITDA YoY Change"],
            "RR": ["P/E", "Forward EV/EBIT"], "S": ["Beta"], "SAIL": ["Beta"],
            "SDGR": ["CapEx / OCF YoY Change"], "TRV": ["Net Debt / EBITDA YoY Change"],
            "TSM": ["Forward EV/EBIT"], "VEEV": ["CapEx", "CapEx Growth", "CapEx / OCF YoY Change", "Beta"],
        }
        self.assertEqual(sum(map(len, gaps.values())), 29)
        fresh, retained = [], []
        for ticker in all_tickers():
            old_values = {field: 1.0 for field in COLS if field not in {"Ticker", "Market Data Date", "Price"}}
            old_values.update({"YTD Year": 2026, "YTD Return": .1, "YTD Start Market Cap": 100.})
            new_values = {**old_values, "YTD Return": .2}
            for field in gaps.get(ticker, []):
                new_values[field] = None
            fresh.append(row(ticker, **new_values))
            retained.append(row(ticker, "2026-12-03", **old_values))
        # Retired symbol still physically exists in the prior archive.
        retained.append(row("ROKU", "2026-11-06"))
        result = merge(fresh, retained, all_tickers())
        report = result.attrs["load_report"]
        self.assertEqual(len(result), 203)
        self.assertEqual(report["source_mode"], "live_complete")
        self.assertEqual(report["live_tickers"], 203)
        self.assertEqual(report["archive_fallback_tickers"], 0)
        self.assertEqual(report["missing_tickers"], [])
        self.assertEqual(report["archive_field_backfills"], 16)
        self.assertEqual(report["archive_field_backfills_blocked"], 13)
        self.assertEqual(report["archive_field_backfill_columns"], {
            "CapEx": 1, "CapEx / OCF YoY Change": 3, "CapEx Growth": 1,
            "FCF Margin YoY Change": 1, "Net Debt / EBITDA YoY Change": 8,
            "Operating Income": 1, "Operating Margin": 1,
        })
        self.assertEqual(set(report["archive_field_backfill_source_market_dates"].values()), {"2026-12-03"})
        self.assertEqual(report["universe_version"], "203x15-v2")
        self.assertEqual(retained[-1]["Ticker"], "ROKU")

    def test_older_live_row_cannot_replace_newer_retained(self):
        result = merge([row("A", "2026-12-02", Price=10.), row("B")],
                       [row("A", "2026-12-03", Price=12.)], ["A", "B"])
        self.assertEqual(result.loc[result.Ticker.eq("A"), "Price"].iloc[0], 12.)
        self.assertEqual(result.attrs["load_report"]["archive_fallback_symbols"], ["A"])
        self.assertIn("A", result.attrs["load_report"]["rejected_live_market_rows"])
        self.assertEqual(result.attrs["load_report"]["live_tickers"], 1)

    def test_invalid_live_date_is_not_repaired_with_archive_date(self):
        result = merge([row("A", "bad-date", Price=110.)],
                       [row("A", "2026-12-03", Price=100.)], ["A"])
        self.assertEqual(result.iloc[0]["Market Data Date"], "2026-12-03")
        self.assertEqual(result.iloc[0]["Price"], 100.)
        self.assertEqual(result.attrs["load_report"]["source_mode"], "archive_fallback")
        self.assertEqual(result.attrs["load_report"]["live_tickers"], 0)

    def test_no_usable_row_remains_missing(self):
        result = merge([row("A", None)], [row("A", "bad")], ["A"])
        self.assertTrue(result.empty)
        self.assertEqual(result.attrs["load_report"]["missing_tickers"], ["A"])
        self.assertEqual(result.attrs["load_report"]["source_mode"], "unavailable")

    def test_invalid_price_retains_whole_prior_observation(self):
        result = merge([row("A", Price=None, Revenue=600.)], [row("A", "2026-12-03", Price=10., Beta=1.2,
                     **{"P/E": 20., "Market Cap": 1000., "Revenue": 500.})], ["A"])
        self.assertEqual(result.iloc[0]["Market Data Date"], "2026-12-03")
        self.assertEqual(result.iloc[0]["Price"], 10.)
        self.assertEqual(result.iloc[0]["Revenue"], 500.)
        self.assertEqual(result.iloc[0]["Beta"], 1.2)
        report = result.attrs["load_report"]
        self.assertEqual(report["live_tickers"], 0)
        self.assertEqual(report["source_mode"], "archive_fallback")
        self.assertEqual(report["invalid_price_tickers"], ["A"])
        self.assertEqual(report["archive_fallback_symbols"], ["A"])

    def test_same_day_missing_quote_retains_same_day_row(self):
        result = merge([row("A", Price=None, Beta=2.0)], [row("A", Price=12., Beta=1.2)], ["A"])
        self.assertEqual(result.iloc[0]["Price"], 12.)
        self.assertEqual(result.iloc[0]["Beta"], 1.2)
        self.assertEqual(result.attrs["load_report"]["archive_fallback_symbols"], ["A"])
        self.assertEqual(result.attrs["load_report"]["archive_field_backfills"], 0)

    def test_invalid_prices_without_retained_do_not_count_as_live(self):
        for price in (None, 0, -1, float("inf"), float("nan"), "invalid"):
            with self.subTest(price=price):
                result = merge([row("A", Price=price)], [], ["A"])
                self.assertTrue(result.empty)
                report = result.attrs["load_report"]
                self.assertEqual(report["live_tickers"], 0)
                self.assertEqual(report["source_mode"], "unavailable")
                self.assertEqual(report["invalid_price_tickers"], ["A"])
                self.assertEqual(report["missing_tickers"], ["A"])

    def test_invalid_retained_quote_does_not_disqualify_valid_live_row(self):
        result = merge([row("A", "2026-12-03", Price=10.)], [row("A", Price=0)], ["A"])
        self.assertEqual(result.iloc[0]["Price"], 10.)
        self.assertEqual(result.attrs["load_report"]["live_tickers"], 1)

    def test_invalid_retained_cannot_be_fallback(self):
        result = merge([row("A", Price=None)], [row("A", Price=-1)], ["A"])
        self.assertTrue(result.empty)
        self.assertEqual(result.attrs["load_report"]["archive_fallback_tickers"], 0)

    def test_valid_other_constituents_are_not_rolled_back(self):
        result = merge([row("A", Price=101.), row("B", Price=None)],
                       [row("A", "2026-12-03", Price=99.), row("B", "2026-12-03", Price=12.)], ["A", "B"])
        report = result.attrs["load_report"]
        self.assertEqual(report["source_mode"], "live_with_archive_row_fallback")
        self.assertEqual(report["live_tickers"], 1)
        self.assertEqual(report["archive_fallback_symbols"], ["B"])
        self.assertEqual(result.set_index("Ticker").loc["A", "Price"], 101.)

    def test_prior_year_ytd_is_not_carried_forward(self):
        old = row("A", "2026-12-31", **{"YTD Year": 2026, "YTD Return": .2, "YTD Start Market Cap": 100.})
        fresh = row("A", "2027-01-04")
        result = merge([fresh], [old], ["A"])
        self.assertTrue(result[list(("YTD Year", "YTD Return", "YTD Start Market Cap"))].isna().all().all())
        self.assertEqual(result.attrs["load_report"]["archive_field_backfills_blocked"], 3)

    def test_same_day_ytd_fill_requires_consistent_tuple(self):
        retained = row("A", **{"YTD Year": 2026, "YTD Return": .2, "YTD Start Market Cap": 100.})
        live = row("A", **{"YTD Year": 2026, "YTD Return": .3})
        result = merge([live], [retained], ["A"])
        self.assertTrue(pd.isna(result.iloc[0]["YTD Start Market Cap"]))
        self.assertEqual(result.iloc[0]["YTD Return"], .3)
        result2 = merge([row("A", **{"YTD Year": 2026, "YTD Return": .2})], [retained], ["A"])
        self.assertEqual(result2.iloc[0]["YTD Start Market Cap"], 100.)

    def test_wrong_ytd_year_rejected(self):
        result = merge([row("A", **{"YTD Year": 2025, "YTD Return": .2, "YTD Start Market Cap": 100.})], [], ["A"])
        self.assertTrue(pd.isna(result.iloc[0]["YTD Return"]))
        self.assertEqual(result.attrs["load_report"]["invalid_ytd_year_tickers"], ["A"])

    def test_retained_fundamental_fields_keep_prior_policy(self):
        tickers = [f"T{i:03d}" for i in range(204)]
        fresh = [row(ticker, **{"Forward Revenue": None if i < 21 else 1000.+i}) for i,ticker in enumerate(tickers)]
        old = [row(ticker, "2026-12-03", **{"Forward Revenue": 900.+i}) for i,ticker in enumerate(tickers)]
        result = merge(fresh, old, tickers, columns=("Ticker", "Market Data Date", "Price", "Forward Revenue"))
        report = result.attrs["load_report"]
        self.assertEqual(report["source_mode"], "live_complete")
        self.assertEqual(report["live_tickers"], 204)
        self.assertEqual(report["archive_field_backfills"], 21)
        self.assertEqual(report["archive_fallback_tickers"], 0)

    def test_missing_without_archive_is_partial(self):
        result = merge([row("A")], [], ["A", "B"])
        self.assertEqual(result.attrs["load_report"]["source_mode"], "live_partial")
        self.assertEqual(result.attrs["load_report"]["missing_tickers"], ["B"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
