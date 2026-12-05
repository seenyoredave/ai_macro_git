"""Offline source-contract regressions; no live provider access."""
from datetime import date
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
import pandas as pd
from loaders import edgar_facts as facts, edgar_loader as loader
from loaders import official_series_refresh as official
from loaders import current_context_discovery as context
from water.usdm_county import normalize_county_statistics, reconcile_county_snapshots


def annual(start, end, value, filed):
    return dict(start=start, end=end, val=value, filed=filed, fy=int(end[:4]), fp="FY", form="10-K")


def unit(rows, currency="USD"):
    return {"units": {currency: rows}}


def cad_company():
    return {"cik": 1394832, "facts": {"ifrs-full": {
        "Revenue": unit([annual("2024-04-01", "2025-03-31", 200, "2025-06-01"),
                         annual("2025-04-01", "2026-03-31", 300, "2026-06-01")], "CAD"),
        "PurchaseOfPropertyPlantAndEquipment": unit([annual("2024-04-01", "2025-03-31", 20, "2025-06-01"),
                         annual("2025-04-01", "2026-03-31", 36, "2026-06-01")], "CAD")}}}


def exchange_rates():
    d = pd.bdate_range("2024-04-01", "2026-03-31")
    return pd.DataFrame({"Date": d, "Value": [1.25 if x < pd.Timestamp("2025-04-01") else 1.5 for x in d]})


class SourceIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch.object(facts, "market_date", return_value=date(2026,12,4))
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_total_revenue_precedes_subtotal_even_when_subtotal_filed_later(self):
        # Annual statement values from MetLife's 2025 audited filing.
        # Synthetic XBRL envelope, not a captured CompanyFacts response.
        total = [annual("2024-01-01", "2024-12-31", 70.986e9, "2025-02-20"), annual("2025-01-01", "2025-12-31", 77.084e9, "2026-02-20")]
        subtotal = [annual("2024-01-01", "2024-12-31", 2.245e9, "2026-02-21"), annual("2025-01-01", "2025-12-31", 2.436e9, "2026-03-01")]
        result = facts.extract_company_metrics({"facts": {"us-gaap": {"Revenues": unit(total), "RevenueFromContractWithCustomerExcludingAssessedTax": unit(subtotal)}}})
        self.assertEqual(result["Revenue"], 77.084e9)
        self.assertAlmostEqual(result["Revenue Growth"], 77.084 / 70.986 - 1)
        self.assertTrue(pd.isna(result["CapEx"]))

    def test_revenue_growth_does_not_compare_total_and_subtotal(self):
        total = [annual("2025-01-01", "2025-12-31", 77.084e9, "2026-02-20")]
        subtotal = [annual("2024-01-01", "2024-12-31", 2.245e9, "2025-02-20")]
        result = facts.extract_company_metrics({"facts": {"us-gaap": {"Revenues": unit(total), "RevenueFromContractWithCustomerExcludingAssessedTax": unit(subtotal)}}})
        self.assertTrue(pd.isna(result["Revenue Growth"]))

    def test_cad_translates_each_fiscal_period_before_comparison(self):
        company = cad_company()
        self.assertIsNotNone(facts.ats_cad_fx_start(company))
        result = facts.extract_company_metrics(company, cad_rates=exchange_rates())
        self.assertAlmostEqual(result["Revenue"], 200)
        self.assertAlmostEqual(result["Revenue Growth"], 200/160-1)
        self.assertAlmostEqual(result["CapEx"], 24)
        self.assertAlmostEqual(result["CapEx Growth"], .5)
        self.assertIn("DEXCAUS", result["EDGAR Status"])

    def test_incomplete_and_invalid_exchange_rates_are_rejected(self):
        rates = exchange_rates()
        for bad in (rates.iloc[:5], rates.assign(Value=0), pd.concat([rates, rates.iloc[:1]])):
            with self.subTest(len=len(bad)), self.assertRaises(ValueError):
                facts.extract_company_metrics(cad_company(), cad_rates=bad)

    def test_no_unverified_currency_assumptions(self):
        company = cad_company(); company["cik"] = 123456
        self.assertIsNone(facts.ats_cad_fx_start(company))
        self.assertTrue(pd.isna(facts.extract_company_metrics(company, cad_rates=exchange_rates())["Revenue"]))

    def test_ats_loader_requests_only_one_fx_series(self):
        with patch.object(loader, "automation_mode", return_value=False), patch.object(loader, "fetch_company_facts", return_value=cad_company()), patch.object(official, "fetch_fred_series_batch", return_value={"DEXCAUS": exchange_rates()}) as fetch:
            data, report = loader._fetch_live_edgar_subset(["ATS"], {"ATS":"0001394832"}, {})
        fetch.assert_called_once_with(["DEXCAUS"], start_date=facts.ats_cad_fx_start(cad_company()))
        self.assertAlmostEqual(data["ATS"]["Revenue"], 200)

    def test_approved_publisher_feed_shared_and_attributed(self):
        url = context.DIRECT_PUBLISHER_FEEDS["finance"][0][1]
        body = b'''<rss><channel><item><title>Data center construction</title><link>https://www.datacenterdynamics.com/en/news/example/</link><pubDate>Thu, 03 Dec 2026 12:00:00 GMT</pubDate></item><item><title>Unrelated link</title><link>https://unknown.example/story</link><pubDate>Thu, 03 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>'''
        token = context._RUN_FEEDS.set(context._RunFeedCache())
        try:
            with patch.object(context, "_fetch_bytes_uncached", return_value=(body, "")) as get:
                for domain in ("finance", "data_center", "connectivity"):
                    source, feed = context.DIRECT_PUBLISHER_FEEDS[domain][0]
                    items, error = context.fetch_publisher_feed(source, feed)
                    self.assertFalse(error)
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0]["provider"], "publisher_feed")
                    self.assertEqual(items[0]["source_url"], "https://datacenterdynamics.com")
                get.assert_called_once_with(url)
        finally:
            context._RUN_FEEDS.reset(token)

    def test_publisher_feed_error_surfaces(self):
        with patch.object(context, "_fetch_bytes", return_value=(b"", "HTTP 403")):
            self.assertEqual(context.fetch_publisher_feed("DCD", "https://www.datacenterdynamics.com/rss/"), ([], "HTTP 403"))

    @staticmethod
    def counties():
        return pd.DataFrame([dict(FIPS=fips, State="WA", MapDate=day, D0=50, D1=40, D2=30, D3=20, D4=10) for day in ("2026-11-24", "2026-12-01") for fips in ("53001", "53003")])

    def test_water_selects_complete_week_not_per_county_latest(self):
        raw = self.counties()
        result = normalize_county_statistics(raw, state="WA")
        self.assertEqual(set(result["Snapshot Date"]), {"2026-12-01"})
        self.assertEqual(len(result), 2)
        for bad in (raw.iloc[:-1], pd.concat([raw, raw.iloc[-1:]]), raw.assign(D4=99)):
            with self.assertRaises(ValueError):
                normalize_county_statistics(bad, state="WA")

    def test_water_does_not_replace_complete_snapshot_with_partial_or_older(self):
        raw = self.counties()
        old = normalize_county_statistics(raw, state="WA")
        for bad in (old.iloc[:1], old.assign(**{"Snapshot Date": "2026-11-24"})):
            report = {}
            self.assertTrue(reconcile_county_snapshots(old, bad, report).empty)
            self.assertIn("WA", report["errors"])
        report = {}
        self.assertEqual(len(reconcile_county_snapshots(old, old, report)), 2)
        self.assertEqual(report["refreshed_states"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
