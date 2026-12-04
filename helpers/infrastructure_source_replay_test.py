"""Replay the owner's captured publisher responses. No live requests or production writes.

Usage: python helpers/infrastructure_source_replay_test.py INFRASTRUCTURE_ZIP PULSE_ZIP
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main, mock
from zipfile import ZipFile
import pandas as pd
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import connectivity_loader as c, gigawatt_acquisition as g
from water import eia_thermoelectric as e, refresh as w
from helpers import build_water_ledger as b
BASE_CAPTURE = PULSE_CAPTURE = None


def read(zip_path, suffix):
    with ZipFile(zip_path) as archive:
        names = [n for n in archive.namelist() if n.endswith(suffix)]
        if len(names) != 1:
            raise ValueError(f"Expected one capture entry for {suffix}: {names}")
        return archive.read(names[0])


class Reply:
    def __init__(self, data, status=200):
        self.content = data
        self.status_code = status
    @property
    def text(self):
        return self.content.decode('utf-8')
    def json(self):
        return json.loads(self.content)
    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(f"HTTP {self.status_code}")


class SourceReplay(TestCase):
    def pulse_get(self, url, **kwargs):
        if url == c.PULSE_URL:
            self.assertNotIn('Authorization', kwargs['headers'])
            return Reply(read(BASE_CAPTURE, 'responses/pulse/ixp_country_page.html'))
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer replay-only')
        self.assertFalse(kwargs['allow_redirects'])
        name = {'/ixp/country': 'country.json', '/ixp/info': 'info.json', '/resilience': 'resilience.json'}[url.removeprefix(c.PULSE_API)]
        return Reply(read(PULSE_CAPTURE, 'responses/pulse/' + name))

    def test_pulse_structured_and_page_values_reconcile(self):
        with mock.patch.dict(os.environ, {'PULSE_API_TOKEN': 'replay-only'}), mock.patch.object(c.requests, 'get', side_effect=self.pulse_get) as get:
            ixps, national = c._parse_pulse_pages()
        self.assertEqual(get.call_count, 4)
        self.assertEqual(len(ixps), 171)
        self.assertEqual(int(ixps['Reported Members'].sum()), 7157)
        self.assertEqual([national.iloc[0][k] for k in c.REQUIRED_NATIONAL_FIELDS], [171, 2865, 40, 75, 65, 96, 19015, 74])
        self.assertEqual(national.iloc[0]['Internet Resilience Score Source Period'], '2026 Q1')

    def test_pulse_rejects_nonreconciling_population(self):
        country = json.loads(read(PULSE_CAPTURE, 'responses/pulse/country.json'))['data']
        info = json.loads(read(PULSE_CAPTURE, 'responses/pulse/info.json'))['data']
        with self.assertRaisesRegex(ValueError, 'reconcile'):
            c._pulse_country_and_exchanges(country, info[:-1], retrieved='2026-12-04')

    def test_pulse_rejected_authentication_is_not_a_live_observation(self):
        with mock.patch.dict(os.environ, {'PULSE_API_TOKEN': 'replay-only'}), mock.patch.object(c.requests, 'get', return_value=Reply(b'{}', 401)) as get:
            with self.assertRaisesRegex(ValueError, 'HTTP 401'):
                c._parse_pulse_pages()
            self.assertEqual(get.call_count, 1)

    def test_pulse_no_token_or_reader_authorization(self):
        with mock.patch.dict(os.environ, {'PULSE_API_TOKEN': ''}), mock.patch.object(c.requests, 'get', side_effect=AssertionError('no network')):
            with self.assertRaisesRegex(ValueError, 'not configured'):
                c._parse_pulse_pages()
        loader = getattr(c.load_connectivity_data, '__wrapped__', c.load_connectivity_data)
        with mock.patch.object(c, 'repository_writes_enabled', return_value=False), mock.patch.object(c, '_load_csv', return_value=pd.DataFrame()), mock.patch.object(c.requests, 'get', side_effect=AssertionError('reader made request')):
            result = loader(force_refresh=True, allow_live=True)
        self.assertFalse(result['load_report']['executed'])

    def test_gigawatt_verified_migration_and_unchanged(self):
        raw = read(BASE_CAPTURE, 'responses/gigawatt/datacenters.csv')
        manifest = read(BASE_CAPTURE, 'responses/gigawatt/manifest.json')
        legacy = read(BASE_CAPTURE, 'local/data/infrastructure/raw/gigawattmap/datacenters.csv')
        verified = read(BASE_CAPTURE, 'local/data/infrastructure/derived/gigawatt_verified_us_projects.csv')
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            raw_path, active, state, verified_path = (folder/name for name in ('publisher.csv', 'effective.csv', 'state.json', 'verified.csv'))
            active.write_bytes(legacy)
            verified_path.write_bytes(verified)
            def get(url, **kwargs):
                if url == g.MANIFEST_URL:
                    return Reply(manifest)
                self.assertEqual(url, json.loads(manifest)['artifacts']['datacenters.csv']['r2_url'])
                return Reply(raw)
            with mock.patch.multiple(g, RAW_DIR=folder, RAW_PATH=raw_path, EFFECTIVE_PATH=active, STATE_PATH=state, VERIFIED_PATH=verified_path), mock.patch.object(g, 'repository_writes_enabled', return_value=True), mock.patch.object(g.requests, 'get', side_effect=get) as calls:
                result = g.refresh_gigawatt()
                self.assertEqual(result['status'], 'updated', result)
                self.assertEqual((result['publisher_rows'], result['effective_rows']), (4255, 4254))
                self.assertEqual(active.read_bytes(), legacy)
                self.assertEqual(verified_path.read_bytes(), verified)
                self.assertEqual(raw_path.read_bytes(), raw)
                self.assertEqual(g.refresh_gigawatt()['status'], 'unchanged')
                self.assertEqual(calls.call_count, 3)
                active.write_bytes(legacy + b'\n')
                self.assertEqual(g.refresh_gigawatt()['source_mode'], 'retained_fallback')
                self.assertEqual(active.read_bytes(), legacy + b'\n')

    def test_gigawatt_checksum_mismatch_does_not_publish(self):
        manifest = read(BASE_CAPTURE, 'responses/gigawatt/manifest.json')
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            raw_path, active, state, verified_path = (folder/name for name in ('publisher.csv', 'effective.csv', 'state.json', 'verified.csv'))
            with mock.patch.multiple(g, RAW_DIR=folder, RAW_PATH=raw_path, EFFECTIVE_PATH=active, STATE_PATH=state, VERIFIED_PATH=verified_path), mock.patch.object(g, 'repository_writes_enabled', return_value=True), mock.patch.object(g.requests, 'get', side_effect=[Reply(manifest), Reply(b'invalid data')]):
                result = g.refresh_gigawatt()
            self.assertEqual(result['source_mode'], 'retained_fallback')
            self.assertFalse(active.exists())
            self.assertFalse(state.exists())

    def test_actual_eia_workbooks(self):
        for year, count, plants in [(2022, 13507, 776), (2023, 13210, 757), (2024, 12988, 744)]:
            with self.subTest(year=year):
                raw = e.load_raw_frame(read(BASE_CAPTURE, f'responses/water/summary_{year}.xlsx'), expected_year=year)
                summary = e.national_summary(raw)
                self.assertEqual((len(raw), summary['plants']), (count, plants))
                ledger = e.normalize_observation_ledger(raw, retrieved_at='2026-12-04')
                self.assertFalse(ledger.observation_id.duplicated().any())
                self.assertEqual(len(ledger), raw[e.WITHDRAWAL_COLUMN].notna().sum() + raw[e.CONSUMPTION_COLUMN].notna().sum())
                self.assertAlmostEqual(summary['withdrawal_bgal_day'], summary['withdrawal_million_gallons'] / (366000 if year == 2024 else 365000))

    def test_eia_discovery_and_reporting_year_guard(self):
        year, url = w._latest_summary_url(read(BASE_CAPTURE, 'responses/water/index.html').decode('utf-8'))
        self.assertEqual(year, 2024)
        self.assertTrue(url.endswith('Cooling_Boiler_Generator_Data_Summary_2024.xlsx'))
        with self.assertRaisesRegex(ValueError, 'reporting year'):
            e.load_raw_frame(read(BASE_CAPTURE, 'responses/water/summary_2024.xlsx'), expected_year=2023)

    def test_eia_full_rollover_and_unchanged(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            water = root / 'data/water'
            raw_usgs = water / 'raw/usgs/usco2015v2.0.xlsx'
            raw_usgs.parent.mkdir(parents=True)
            raw_usgs.write_bytes(read(BASE_CAPTURE, 'local/data/water/raw/usgs/usco2015v2.0.xlsx'))
            raw_dir, derived, manifest = water/'raw/eia', water/'derived', water/'source_manifest.csv'
            manifest.write_bytes(read(BASE_CAPTURE, 'local/data/water/source_manifest.csv'))
            def get(url, **kwargs):
                if url == w.WATER_PAGE_URL:
                    return Reply(read(BASE_CAPTURE, 'responses/water/index.html'))
                return Reply(read(BASE_CAPTURE, 'responses/water/summary_2024.xlsx'))
            with mock.patch.multiple(b, ROOT=root, RAW_USGS=raw_usgs, RAW_EIA_DIR=raw_dir, DERIVED=derived, MANIFEST_PATH=manifest, DICTIONARY_PATH=water/'field_dictionary.csv'), mock.patch.multiple(w, RAW_EIA_DIR=raw_dir, DERIVED=derived, MANIFEST=manifest), mock.patch.object(w, 'repository_writes_enabled', return_value=True), mock.patch.object(w.requests, 'get', side_effect=get):
                previous = b.build(quiet=True, workbook=read(BASE_CAPTURE, 'responses/water/summary_2023.xlsx'), expected_year=2023, eia_retrieval_date='2026-12-04')
                old_ledger = (derived/'water_observations.csv.gz').read_bytes()
                result = w.refresh_water_sources()
                self.assertEqual(result['status'], 'updated', result)
                summary = json.loads((derived/'water_national_summary.json').read_text())
                self.assertEqual(e.active_eia_summary(summary)['year'], 2024)
                self.assertEqual(summary['eia_2023_thermoelectric'], previous['eia_2023_thermoelectric'])
                self.assertEqual(summary['observation_rows'], 111433)
                self.assertEqual(summary['reconciliation']['usgs_county_records_reconciled'], 3223)
                archive = derived/'archive'/f"water_observations_2023_{hashlib.sha256(old_ledger).hexdigest()}.csv.gz"
                self.assertEqual(archive.read_bytes(), old_ledger)
                self.assertTrue((raw_dir/'Cooling_Boiler_Generator_Data_Summary_2023.xlsx').is_file())
                with mock.patch.object(w, 'rebuild_water_ledger', side_effect=AssertionError('unchanged workbook rebuilt')):
                    self.assertEqual(w.refresh_water_sources()['status'], 'unchanged')
                with mock.patch.object(w.requests, 'get', return_value=Reply(b'<a href="/electricity/data/water/xls/Cooling_Boiler_Generator_Data_Summary_2023.xlsx">older</a>')):
                    self.assertEqual(w.refresh_water_sources()['source_mode'], 'retained_fallback')
                self.assertEqual(json.loads((derived/'water_national_summary.json').read_text()), summary)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    BASE_CAPTURE, PULSE_CAPTURE = map(Path, sys.argv[1:])
    sys.argv[1:] = []
    main(verbosity=2)
