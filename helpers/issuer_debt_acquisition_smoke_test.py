"""Offline regression tests using values and tag families reviewed in SEC reports.
Payloads are reconstructed fixtures, not cached raw SEC API responses.
Run from repository root: python helpers/issuer_debt_acquisition_smoke_test.py
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pandas as pd

from loaders import issuer_debt_facts as debt


CURRENT = "2026-12-04"
PRIOR = "2025-12-04"
META_PRIOR = {"Ticker": "META", "Period End": "2025-09-30", "Filing Date": "2025-10-30",
              "Debt": 28_834_000_000, "Definition": debt.CONTRACTS["META"][1],
              "Source URL": "https://data.sec.gov/api/xbrl/companyfacts/CIK0001326801.json",
              "Evidence Note": "Reviewed prior carrying amount"}


def facts(ticker, entries):
    concepts = {}
    for tag, end, filed, accession, amount in entries:
        concepts.setdefault(tag, {"units": {"USD": []}})["units"]["USD"].append(
            {"end": end, "filed": filed, "accn": accession, "val": amount, "form": "10-Q"})
    return {"cik": int(debt.CONTRACTS[ticker][0]), "facts": {"us-gaap": concepts}}


def pair(ticker, data, end, retained=None):
    return debt.resolve_issuer_debt_pair(ticker=ticker, companyfacts=data,
        retained_debt=retained, current_cutoff=CURRENT, prior_cutoff=PRIOR,
        current_capex_period_end=end)


def xml(period, group, amounts, *, entity="0001375365", dimension=False, currency="USD", extra=""):
    segment = '<xbrli:segment><smci:fixture>Not consolidated</smci:fixture></xbrli:segment>' if dimension else ""
    values = "".join(f'<{tag} contextRef="c" unitRef="u" decimals="-3">{amount}</{tag}>'
                     for tag, amount in zip(group, amounts))
    return f'''<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
      xmlns:us-gaap="http://fasb.org/us-gaap/{period[:4]}" xmlns:smci="http://www.smci.com/{period.replace('-', '')}"
      xmlns:iso4217="http://www.xbrl.org/2003/iso4217">
      <xbrli:context id="c"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">{entity}</xbrli:identifier>{segment}</xbrli:entity>
      <xbrli:period><xbrli:instant>{period}</xbrli:instant></xbrli:period></xbrli:context>
      <xbrli:unit id="u"><xbrli:measure>iso4217:{currency}</xbrli:measure></xbrli:unit>
      {values}{extra}</xbrli:xbrl>'''.encode()


class IssuerDebtTests(unittest.TestCase):
    def test_meta_current_plus_noncurrent_and_retained_prior(self):
        data = facts("META", [("LongTermDebtCurrent", "2026-09-30", "2026-10-22", "0001628280-26-066773", 2_747_000_000),
                              ("LongTermDebtNoncurrent", "2026-09-30", "2026-10-22", "0001628280-26-066773", 80_922_000_000)])
        current, prior = pair("META", data, "2026-09-30", pd.DataFrame([META_PRIOR]))
        self.assertEqual(current["Debt"], 83_669_000_000)
        self.assertEqual(prior["Debt"], 28_834_000_000)
        self.assertEqual(prior["Evidence Note"], META_PRIOR["Evidence Note"])
        self.assertEqual(prior["Filing Date"], META_PRIOR["Filing Date"])

    def test_oracle_notes_payable(self):
        data = facts("ORCL", [("NotesPayableCurrent", "2026-08-31", "2026-09-11", "0001193125-26-389274", 7_625_000_000),
                               ("LongTermNotesAndLoans", "2026-08-31", "2026-09-11", "0001193125-26-389274", 117_712_000_000),
                               ("NotesPayableCurrent", "2025-08-31", "2025-09-10", "0001193125-25-200095", 9_079_000_000),
                               ("LongTermNotesAndLoans", "2025-08-31", "2025-09-10", "0001193125-25-200095", 82_236_000_000)])
        current, prior = pair("ORCL", data, "2026-08-31")
        self.assertEqual((current["Debt"], prior["Debt"]), (125_337_000_000, 91_315_000_000))

    def test_missing_component_not_zero(self):
        data = facts("META", [("LongTermDebtNoncurrent", "2026-09-30", "2026-10-22", "0001628280-26-066773", 80_922_000_000)])
        with self.assertRaisesRegex(ValueError, "No complete"):
            pair("META", data, "2026-09-30", pd.DataFrame([META_PRIOR]))

    def test_cross_filing_components_not_combined(self):
        data = facts("ORCL", [("NotesPayableCurrent", "2026-08-31", "2026-09-11", "0001193125-26-389274", 7_625_000_000),
                               ("LongTermNotesAndLoans", "2026-08-31", "2026-09-11", "0001193125-26-389275", 117_712_000_000)])
        with self.assertRaisesRegex(ValueError, "No complete"):
            pair("ORCL", data, "2026-08-31")

    def test_conflicting_facts_rejected(self):
        data = facts("ORCL", [(tag, "2026-08-31", "2026-09-11", "0001193125-26-389274", amount)
                              for tag, amount in [("NotesPayableCurrent", 7), ("NotesPayableCurrent", 8), ("LongTermNotesAndLoans", 117)]])
        with self.assertRaisesRegex(ValueError, "Conflicting debt"):
            pair("ORCL", data, "2026-08-31")

    def test_smci_current_and_prior_tag_families(self):
        current = xml("2026-09-30", debt.SMCI_GROUPS[0], [1_962_690_000, 2_014_381_000, 4_668_946_000])
        prior = xml("2025-09-30", debt.SMCI_GROUPS[1], [100_618_000, 25_199_000, 4_649_889_000])
        filings = [("10-Q", "2026-09-30", "2026-11-06", "0001375365-26-000027", "smci-20260930.htm"),
                   ("10-Q", "2025-09-30", "2025-11-07", "0001375365-25-000030", "smci-20250930.htm")]
        def get(url, headers):
            return Mock(content=current if "20260930" in url else prior)
        with patch.object(debt, "_submissions", return_value=filings) as sub, patch.object(debt, "_get", side_effect=get) as request:
            first, second = pair("SMCI", {}, "2026-09-30")
            self.assertEqual((first["Debt"], second["Debt"]), (8_646_017_000, 4_775_706_000))
            self.assertEqual(sub.call_count, 1)
            self.assertEqual(request.call_count, 2)
            self.assertTrue(first["Source URL"].endswith("/smci-20260930_htm.xml"))
            retained = pd.DataFrame([first, second])
            self.assertEqual(pair("SMCI", {}, "2026-09-30", retained), (first, second))
            self.assertEqual(request.call_count, 2)

    def test_xml_nonconsolidated_currency_issuer_period_and_missing_leg(self):
        for payload in [xml("2026-09-30", debt.SMCI_GROUPS[0], [1, 2, 3], dimension=True),
                        xml("2026-09-30", debt.SMCI_GROUPS[0], [1, 2, 3], currency="EUR"),
                        xml("2026-09-30", debt.SMCI_GROUPS[0], [1, 2, 3], entity="0000000001"),
                        xml("2026-06-30", debt.SMCI_GROUPS[0], [1, 2, 3]),
                        xml("2026-09-30", debt.SMCI_GROUPS[0], [1, 2])]:
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "Incomplete issuer debt"):
                    debt._instance_amount(payload, "0001375365", "2026-09-30")

    def test_future_filing_not_eligible(self):
        later = [("10-Q", "2025-09-30", "2025-12-05", "0001375365-25-000030", "smci-20250930.htm")]
        with self.assertRaisesRegex(ValueError, "No eligible"):
            debt._report(later, "2025-09-30", PRIOR)

    def test_reviewed_fallback_exact_period_and_cutoff(self):
        current = {**META_PRIOR, "Period End": "2026-09-30", "Filing Date": "2026-10-22", "Debt": 83_669_000_000}
        kwargs = {"ticker": "META", "current_cutoff": CURRENT, "prior_cutoff": PRIOR,
                  "current_capex_period_end": "2026-09-30"}
        c, p, err = debt.retained_issuer_debt_pair(retained_debt=pd.DataFrame([current, META_PRIOR]), **kwargs)
        self.assertIsNone(err)
        self.assertEqual((c["Debt"], p["Debt"]), (83_669_000_000, 28_834_000_000))
        for bad in [{**META_PRIOR, "Filing Date": "2025-12-05"}, {**META_PRIOR, "Period End": "2025-06-30"},
                    {**META_PRIOR, "Source URL": "https://example.com"}]:
            c, p, err = debt.retained_issuer_debt_pair(retained_debt=pd.DataFrame([current, bad]), **kwargs)
            self.assertIsNone(c)
            self.assertIsNone(p)
            self.assertIsNotNone(err)

    def test_sec_failure_not_a_zero_balance(self):
        response = Mock(status_code=403)
        with patch.object(debt.requests, "get", return_value=response):
            with self.assertRaisesRegex(ValueError, "SEC HTTP 403"):
                pair("SMCI", {}, "2026-09-30")

    def test_refresh_route_preserves_definition_without_generic_fallback(self):
        from loaders import borrower_finance_refresh as refresh
        data = facts("META", [("LongTermDebtCurrent", "2026-09-30", "2026-10-22", "0001628280-26-066773", 2_747_000_000),
                              ("LongTermDebtNoncurrent", "2026-09-30", "2026-10-22", "0001628280-26-066773", 80_922_000_000)])
        kwargs = dict(ticker="META", debt_definition=debt.CONTRACTS["META"][1],
                      current_cutoff=pd.Timestamp(CURRENT), prior_cutoff=pd.Timestamp(PRIOR),
                      current_capex_period_end="2026-09-30", retained_debt=pd.DataFrame([META_PRIOR]))
        with patch.object(refresh, "instant_group_fact", side_effect=AssertionError("Generic path must not run")):
            c, p, err = refresh._matched_debt_pair(companyfacts=data, **kwargs)
            self.assertIsNone(err)
            self.assertEqual(c["Debt"], 83_669_000_000)
            self.assertEqual(p["Debt"], 28_834_000_000)
            c, p, err = refresh._matched_debt_pair(companyfacts=facts("META", []), **kwargs)
            self.assertIsNone(c)
            self.assertIsNone(p)
            self.assertIn("Issuer debt contract", err)

    def test_wrong_issuer_rejected(self):
        with self.assertRaisesRegex(ValueError, "issuer mismatch"):
            pair("META", {"cik": 123}, "2026-09-30")


if __name__ == "__main__":
    unittest.main(verbosity=2)
