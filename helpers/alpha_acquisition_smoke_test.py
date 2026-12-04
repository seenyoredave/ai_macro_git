"""Offline regression tests for the three alpha acquisition repairs.

All remote responses here are deliberately synthetic fixtures. These tests do
not contact a provider, touch retained production files or establish live
endpoint availability. Run from the application root:
    python helpers/alpha_acquisition_smoke_test.py
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main, mock
import sys

import pandas as pd
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from loaders import official_series_refresh as official
from loaders import connectivity_loader as connectivity
from loaders import commercialization_loader as commercial


class Reply:
    def __init__(self, payload):
        self.payload = payload
    def raise_for_status(self):
        return None
    def json(self):
        return self.payload


class AcquisitionTests(TestCase):
    def test_native_bls_quarters_and_annual_average(self):
        frame = official._parse_bls_series("PRS85006093", [
            {"year":"2024","period":"Q04","value":"110.2"},
            {"year":"2024","period":"Q05","value":"109.1"},
            {"year":"2024","period":"Q01","value":"105.3"},
        ])
        self.assertEqual(frame.Date.dt.strftime("%Y-%m-%d").tolist(), ["2024-01-01", "2024-10-01"])
        self.assertEqual(frame.Value.tolist(), [105.3, 110.2])

    def test_bls_batch_identity_and_partial_failure(self):
        ids = ["CES2023713001", "JTS230000000000000JOL"]
        response = Reply({"status":"REQUEST_SUCCEEDED", "Results":{"series":[
            {"seriesID":ids[0], "data":[{"year":"2024", "period":"M02", "value":"234.1"},
                                        {"year":"2024", "period":"M13", "value":"999"}]},
            {"seriesID":ids[1], "data":[]},
        ]}})
        with mock.patch.object(official.requests, "post", return_value=response) as post:
            batch = official.fetch_bls_series_batch(ids, start_date="2024-01-01")
        self.assertEqual(batch[ids[0]].Value.tolist(), [234.1])
        self.assertIn(ids[1], batch.errors)
        self.assertEqual(batch.network_requests, 1)
        self.assertEqual(post.call_args.kwargs["json"]["seriesid"], ids)
        self.assertEqual(post.call_args.args[0], official.BLS_API_URL)

    def test_bls_and_fred_routes_are_isolated(self):
        ids = ["CES2023713003", "JTS540099000000000QUR", "PRS85006093", "LES1252881600Q", "CPIAUCSL"]
        with mock.patch.object(official, "fetch_bls_series_batch", return_value=official.FredSeriesBatch()) as bls, \
             mock.patch.object(official, "fetch_fred_series_batch", return_value=official.FredSeriesBatch()) as fred:
            result = official._fetch_official_series_batch(ids, start_date="2020-01-01")
        self.assertEqual(bls.call_args.args[0], ids[:3])
        self.assertEqual(fred.call_args.args[0], ids[3:])
        self.assertEqual(result.providers[ids[3]], "FRED")

    def test_confirmed_fred_exception_isolated_from_native_bls(self):
        ids = ["PRS30006041", "PRS30006093", "CES2023713001"]
        with mock.patch.object(official, "fetch_bls_series_batch", return_value=official.FredSeriesBatch()) as bls, mock.patch.object(official, "fetch_fred_series_batch", return_value=official.FredSeriesBatch()) as fred:
            result = official._fetch_official_series_batch(ids, start_date="2020-01-01")
        self.assertEqual(bls.call_args.args[0], ids[1:])
        self.assertEqual(fred.call_args.args[0], ids[:1])
        self.assertEqual(result.providers[ids[0]], "FRED")

    def test_pulse_visible_summary_with_nested_tags(self):
        html = """<html><main><p>There are <strong>173</strong> active Internet Exchange Points (IXPs), with a combined total of <span>2,901</span> members as of November 2025.</p>
        <p>IXPs are present in <b>41</b> of the <b>76</b> population centers over 300,000.</p>
        <p>The proportion of <strong>19,101</strong> active networks that can exchange traffic through IXPs.</p><strong>66</strong><span>%</span><p>of networks are either members of IXPs themselves.</p>
        <strong>95%</strong><p>of the 1000 most-visited websites can be accessed through an in-country cache.</p>
        <dt>Internet Resilience Score</dt><dd><strong>73</strong> / 100</dd></main></html>"""
        row = connectivity._parse_pulse_summary(html).iloc[0]
        self.assertEqual([row[k] for k in connectivity.REQUIRED_NATIONAL_FIELDS], [173, 2901, 41, 76, 66, 95, 19101, 73])
        self.assertEqual(row["Source Period"], "November 2025")
        partial = connectivity._parse_pulse_summary(html.replace("Internet Resilience Score", "Unrelated Score")).iloc[0]
        self.assertTrue(pd.isna(partial["Internet Resilience Score"]))

    def test_alphabet_primary_alternative_contracts(self):
        blog = "https://blog.google/company-news/inside-google/message-ceo/alphabet-earnings-q3-2025/"
        soup = BeautifulSoup('<html><title>Q3 2025 earnings call</title><article><p>Google Cloud revenues grew 79%. Our Gemini app has a billion users.</p><img alt="Earnings highlights: Gemini App (1B+ monthly active users)"></article></html>', "html.parser")
        body = commercial._text(soup, alphabet_blog=True)
        self.assertEqual(commercial._release_period("Alphabet", blog, "Q3 2025 earnings call " + body), date(2025,9,30))
        self.assertEqual(commercial._parse_contract("alphabet_q2", body)[commercial.PARSER_CONTRACTS["alphabet_q2"][1]], 79)
        self.assertEqual(commercial._parse_contract("alphabet_q4", body)[commercial.PARSER_CONTRACTS["alphabet_q4"][0]], 1000)
        self.assertIsNone(commercial._parse_contract("alphabet_q4", "The Gemini app has one billion users.")[commercial.PARSER_CONTRACTS["alphabet_q4"][0]])
        self.assertIsNone(commercial._release_period("Alphabet", blog, "Q1 2025 earnings call"))
        filing = "Alphabet Inc. As of September 30, 2025, we had $600.2 billion of remaining performance obligations (“revenue backlog”), of which $581.3 billion related to Google Cloud."
        self.assertEqual(commercial._sec_backlog(filing, date(2025,9,30)), 581.3)
        self.assertIsNone(commercial._sec_backlog(filing, date(2025,6,30)))
        self.assertEqual(commercial._parse_contract("alphabet_q2", "Gemini Enterprise, with nearly 87% of the Fortune 100 using it.")[commercial.PARSER_CONTRACTS["alphabet_q2"][2]], 87)

    def test_history_preserves_unreturned_dates_and_failed_series(self):
        sid = "CES2023713001"
        missing = "JTS230000000000000JOL"
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"series.csv"
            pd.DataFrame({"Series ID":[sid,sid,sid,missing],"Date":["2019-12-01","2020-01-01","2020-02-01","2020-01-01"],"Value":[1,2,3,4],"Retrieved":["2020-03-01"]*4,"Unit":["thousand jobs"]*3+["thousand openings"]}).to_csv(path,index=False)
            old_bytes = path.read_bytes()
            result = official.FredSeriesBatch({sid:pd.DataFrame({"Date":pd.to_datetime(["2020-02-01","2020-03-01"]),"Value":[3.5,5]})}, errors={missing:"synthetic failure"}, providers={sid:"BLS",missing:"BLS"})
            with mock.patch.object(official,"_fetch_official_series_batch",return_value=result), mock.patch.object(official,"repository_writes_enabled",return_value=False):
                frame, report = official.refresh_templated_history(path,start_date="2020-01-01")
            self.assertEqual(path.read_bytes(),old_bytes)
            self.assertEqual(frame.loc[frame["Series ID"].eq(sid),"Value"].tolist(),[1,2,3.5,5])
            old_row=frame.loc[frame["Date"].eq(pd.Timestamp("2020-01-01")) & frame["Series ID"].eq(sid)].iloc[0]
            self.assertEqual(old_row["Retrieved"],"2020-03-01")
            self.assertEqual(report["source_mode"],"partial_refresh")
            self.assertIn(sid,report["errors"])
            self.assertIn(missing,report["errors"])

    def test_national_merge_keeps_field_dates(self):
        values = {field:10 for field in connectivity.REQUIRED_NATIONAL_FIELDS}
        stale=connectivity.REQUIRED_NATIONAL_FIELDS[-1]
        retained=pd.DataFrame([{**values,"Observation Date":"2024-01-01",f"{stale} Observation Date":"2023-12-01","Source URL":"https://old.example/"}])
        live=pd.DataFrame([{**values,stale:None,"Observation Date":"2025-01-01","Source URL":"https://new.example/"}])
        frame,report=connectivity._merge_national_refresh(live,retained)
        row=frame.iloc[0]
        self.assertEqual(row[f"{stale} Observation Date"],"2023-12-01")
        self.assertEqual(row["Observation Date"],"2023-12-01")
        self.assertEqual(row[f"{stale} Source URL"],"https://old.example/")
        self.assertEqual(row[f"{connectivity.REQUIRED_NATIONAL_FIELDS[0]} Observation Date"],"2025-01-01")
        self.assertFalse(report["complete"])
        frame,_=connectivity._merge_national_refresh(live,retained.drop(columns=[f"{stale} Observation Date"]))
        self.assertIsNone(frame.iloc[0][f"{stale} Observation Date"])
        self.assertIsNone(frame.iloc[0]["Observation Date"])
        self.assertEqual(frame.iloc[0]["Legacy Retained Row Date"],"2024-01-01")

    def test_pulse_failure_reports_retained_field_coverage(self):
        fields = list(connectivity.REQUIRED_NATIONAL_FIELDS)
        old = {field: 10.0 for field in fields[:-1]}
        old.update({"Observation Date": "2025-09-01", f"{fields[0]} Observation Date": "2025-08-31"})
        retained = pd.DataFrame([old])
        def read(path):
            return retained.copy() if path == connectivity.NATIONAL_PATH else pd.DataFrame()
        loader = getattr(connectivity.load_connectivity_data, "__wrapped__", connectivity.load_connectivity_data)
        with mock.patch.object(connectivity, "_load_csv", side_effect=read), mock.patch.object(connectivity, "_parse_pulse_pages", side_effect=TimeoutError("fixture timeout")), mock.patch.object(connectivity, "_parse_telegeography_catalog", side_effect=RuntimeError("fixture unavailable")), mock.patch.object(connectivity, "_fetch_peeringdb_facilities", side_effect=RuntimeError("fixture unavailable")), mock.patch.object(connectivity, "_refresh_ntia_summary", side_effect=RuntimeError("fixture unavailable")), mock.patch.object(connectivity, "repository_writes_enabled", return_value=False):
            result = loader(force_refresh=True, allow_live=True)
            retained_result = loader(force_refresh=False, allow_live=False)
        for payload in (result, retained_result):
            report = payload["load_report"]["national_validation"]
            self.assertFalse(report["complete"])
            self.assertEqual(report["live_fields"], [])
            self.assertEqual(report["retained_fields"], fields[:-1])
            self.assertEqual(report["missing_fields"], fields[-1:])
            self.assertEqual(report["field_observation_dates"][fields[0]], "2025-08-31")
            self.assertIsNone(report["field_observation_dates"][fields[1]])
            self.assertEqual(payload["national_summary"]["Observation Date"], "2025-09-01")
        self.assertEqual(result["load_report"]["layers"]["ixp"]["source_mode"], "retained_fallback")

    def test_pulse_rejected_candidate_cannot_report_live_validation(self):
        fields = list(connectivity.REQUIRED_NATIONAL_FIELDS)
        retained = pd.DataFrame([{**dict.fromkeys(fields, 10.0), "Observation Date": "2025-09-01"}])
        fresh = pd.DataFrame([{**dict.fromkeys(fields, 20.0), "Observation Date": "2025-10-01"}])
        def read(path):
            return retained.copy() if path == connectivity.NATIONAL_PATH else pd.DataFrame()
        loader = getattr(connectivity.load_connectivity_data, "__wrapped__", connectivity.load_connectivity_data)
        with mock.patch.object(connectivity, "_load_csv", side_effect=read), mock.patch.object(connectivity, "_parse_pulse_pages", return_value=(pd.DataFrame(), fresh)), mock.patch.object(connectivity, "_build_ixp_markets", return_value=pd.DataFrame()), mock.patch.object(connectivity, "atomic_write_bundle", side_effect=OSError("fixture write failure")), mock.patch.object(connectivity, "_parse_telegeography_catalog", side_effect=RuntimeError("fixture unavailable")), mock.patch.object(connectivity, "_fetch_peeringdb_facilities", side_effect=RuntimeError("fixture unavailable")), mock.patch.object(connectivity, "_refresh_ntia_summary", side_effect=RuntimeError("fixture unavailable")), mock.patch.object(connectivity, "repository_writes_enabled", return_value=True):
            result = loader(force_refresh=True, allow_live=True)
        report = result["load_report"]["national_validation"]
        self.assertFalse(report["complete"])
        self.assertEqual(report["live_fields"], [])
        self.assertEqual(report["retained_fields"], fields)
        self.assertEqual(result["national_summary"][fields[0]], 10.0)
        self.assertEqual(result["national_summary"]["Observation Date"], "2025-09-01")

    def test_structured_cable_catalog_and_landing_validation(self):
        records=[{"id":f"fixture-{i}","name":f"Synthetic Cable {i}","rfs_year":2024,"is_planned":False} for i in range(80)]
        def fetch(url):
            if "/country/" in url:
                return {"id":"united-states","name":"United States","cables":records}
            item=next(row for row in records if url.endswith("/"+row["id"]+".json"))
            return {**item,"landing_points":[{"id":"fixture-landing","name":"Synthetic landing, United States","country":"United States"}]}
        with mock.patch.object(connectivity,"_json_get",side_effect=fetch):
            frame=connectivity._parse_telegeography_catalog()
        self.assertEqual(len(frame),80)
        self.assertEqual(frame["Cable ID"].nunique(),80)
        self.assertTrue(frame["Retained RFS Year"].eq(2024).all())
        self.assertTrue(frame["Source URL"].str.contains("/cable/fixture-").all())
        def bad(url):
            value=fetch(url)
            if url.endswith("fixture-0.json"):
                value["landing_points"]=[{"country":"France","name":"Synthetic site, France"}]
            return value
        with mock.patch.object(connectivity,"_json_get",side_effect=bad):
            with self.assertRaisesRegex(ValueError,"membership"):
                connectivity._parse_telegeography_catalog()

    def test_market_summary_rebuilt_from_current_ixps(self):
        ixps=pd.DataFrame([{"Location":"Fixture City","State":"WA","IXP Name":"Fixture IX 1","Reported Members":11,"Physical Locations":2,"Observation Date":"2025-01-01"},
                           {"Location":"Fixture City","State":"WA","IXP Name":"Fixture IX 2","Reported Members":19,"Physical Locations":3,"Observation Date":"2025-01-01"}])
        market=connectivity._build_ixp_markets(ixps).iloc[0]
        self.assertEqual(market["Reported Memberships"],30)
        self.assertEqual(market["IXPs"],2)
        self.assertEqual(market["Observation Date"],"2025-01-01")

    def test_commercialization_metric_boundaries(self):
        values=commercial._parse_contract("openai_scale","ChatGPT has more than 2 billion weekly active users and over 60 million subscribers. More than 12 million paying business users rely on ChatGPT for work.")
        self.assertEqual(list(values.values()),[2000,60,12])
        values=commercial._parse_contract("openai_scale","Codex has 40 million weekly active users. Our products have 3 million business organizations.")
        self.assertTrue(all(value is None for value in values.values()))
        values=commercial._parse_contract("alphabet_q2","Cloud revenues were up 91% to $30 billion. Google Cloud's backlog was $600 billion. Nearly 92% of the Fortune 100 use Gemini Enterprise.")
        self.assertEqual(list(values.values()),[600,91,92])
        seats=commercial._parse_contract("alphabet_q4","Across all our AI services we have sold more than 100 million seats for knowledge work.")
        self.assertIsNone(seats[commercial.PARSER_CONTRACTS["alphabet_q4"][1]])
        self.assertEqual(commercial._release_period("Microsoft","https://www.microsoft.com/en-us/investor/earnings/FY-2027-Q1/press-release-webcast","Earnings Release FY27 Q1"),date(2026,9,30))

    def test_dynamic_discovery_and_historical_retention(self):
        url="https://abc.xyz/investor/events/event-details/2025/2025-Q3-Earnings-Call-fixture/default.aspx"
        old_url="https://abc.xyz/investor/events/event-details/2025/2025-Q2-Earnings-Call-fixture/default.aspx"
        def soup(text):
            return BeautifulSoup(text,"html.parser")
        index=soup(f'<main><a href="{url}">2025 Q3 earnings call</a></main>')
        with mock.patch.object(commercial,"_page",return_value=(index,"https://abc.xyz/investor/earnings/")), mock.patch.object(commercial,"_alphabet_sec_urls",return_value=[]):
            links,errors=commercial._discover("Alphabet")
        self.assertIn(url,links)
        self.assertFalse(errors)
        key=commercial.PARSER_CONTRACTS["alphabet_q2"][0]
        row={**dict(zip(commercial.KEY_COLUMNS,key)),"Value":100.0,"Unit":"USD billions","Observation Date":"2025-06-30","Metric Type":"direct_disclosure","Comparability Group":"backlog","Source URL":old_url,"Notes":"Synthetic fixture only","Evidence Grade":"A","Source Label":"Alphabet primary disclosure","Retrieved":"2025-08-01"}
        history=commercial._normalize(pd.DataFrame([row]))
        def discover(provider):
            return ([url],[]) if provider=="Alphabet" else ([],[])
        def page(provider,source):
            value=100 if source==old_url else 125
            q=2 if source==old_url else 3
            return soup(f'<html><head><title>2025 Q{q} Earnings Call</title></head><main><p>Google Cloud\'s backlog was ${value} billion in the quarter.</p><p>{"Synthetic test disclosure only. "*12}</p></main></html>'),source
        with mock.patch.object(commercial,"_discover",side_effect=discover),mock.patch.object(commercial,"_page",side_effect=page):
            updated,errors,reports,count=commercial._refresh_history(history,pd.DataFrame())
        self.assertEqual(len(updated),2)
        self.assertEqual(count,1)
        self.assertEqual(updated.iloc[0]["Source URL"],old_url)
        self.assertEqual(updated.iloc[0]["Retrieved"],"2025-08-01")
        latest=commercial._latest(updated).iloc[0]
        self.assertEqual(latest["Value"],125)
        self.assertEqual(latest["Observation Date"],"2025-09-30")
        self.assertEqual(latest["Source URL"],url)
        self.assertIn("OpenAI:discovery",errors)

    def test_alphabet_alternate_discovery_survives_blocked_ir(self):
        # Synthetic values and URLs. The historical original source fails;
        # the publisher blog and filing yield dated, independently scoped facts.
        old_url = "https://abc.xyz/investor/events/event-details/2026/2026-Q2-Earnings-Call-fixture/default.aspx"
        blog = "https://blog.google/company-news/inside-google/message-ceo/alphabet-earnings-q3-2026"
        sec = "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000001/goog-20260930.htm"
        keys = commercial.PARSER_CONTRACTS["alphabet_q2"][:2]
        history = commercial._normalize(pd.DataFrame([{**dict(zip(commercial.KEY_COLUMNS, k)), "Value": v, "Unit": u, "Observation Date": "2026-06-30", "Source URL": old_url, "Retrieved": "2026-08-01"} for k,v,u in zip(keys,[500,80],["USD billions","percent year over year"])]))
        def discover(provider):
            return ([blog,sec], ["historical IR index blocked"]) if provider == "Alphabet" else ([],[])
        def page(provider, url):
            if url == old_url:
                raise RuntimeError("HTTP 403 fixture")
            if url == blog:
                body = "Q3 2026 earnings call. Google Cloud revenues grew 97%. "
            elif url == sec:
                body = "Alphabet Inc. As of September 30, 2026, we had $620 billion of remaining performance obligations (“revenue backlog”), of which $610.8 billion related to Google Cloud. "
            else:
                raise AssertionError(url)
            return BeautifulSoup('<main>'+body+'Synthetic regression fixture. '*12+'</main>', 'html.parser'),url
        with mock.patch.object(commercial, "_discover", side_effect=discover), mock.patch.object(commercial, "_page", side_effect=page):
            updated, errors, reports, count = commercial._refresh_history(history, pd.DataFrame())
        self.assertEqual(count, 2)
        self.assertEqual(len(updated), 4)
        self.assertEqual(reports["Alphabet"]["discovered_pages_verified"], 2)
        self.assertEqual(reports["Alphabet"]["new_observations"], 2)
        self.assertIn("Alphabet:pages", errors)
        self.assertEqual(commercial._latest(updated).set_index("Metric").loc["Backlog", "Value"], 610.8)
        self.assertEqual(commercial._latest(updated).set_index("Metric").loc["Revenue growth", "Value"], 97)
        self.assertTrue(updated.loc[updated["Observation Date"].eq("2026-06-30"),"Retrieved"].eq("2026-08-01").all())

    def test_retained_commercialization_never_calls_network(self):
        with TemporaryDirectory() as tmp:
            original = getattr(commercial.load_commercialization_data,"__wrapped__",commercial.load_commercialization_data)
            with mock.patch.object(commercial,"LEDGER_PATH",Path(tmp)/"ledger.csv"),mock.patch.object(commercial,"MANIFEST_PATH",Path(tmp)/"manifest.csv"),mock.patch.object(commercial,"_discover",side_effect=AssertionError("network not authorized")):
                result=original(force_refresh=True,allow_live=False)
            self.assertEqual(result["source_mode"],"retained")
            self.assertFalse(result["load_report"]["executed"])


if __name__=="__main__":
    main(verbosity=2)
