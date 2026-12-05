"""Read-only regression and optional replay of supplied live JSON captures.

python helpers/pipeline_contract_replay_test.py
python helpers/pipeline_contract_replay_test.py --census-capture path.zip --eia-capture path.zip
"""
import argparse
from datetime import date
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import census, eia_api as eia
from helpers.verify_pipeline_contracts import select_btos_period
from loaders.acquisition_scope import acquisition_scope

CENSUS_CAPTURE = None
EIA_CAPTURE = None


def fixture_retail(month='2025-01'):
    return eia.normalize_retail([dict(period=month, stateid=state, sectorid=sector,
        sales='2', revenue='0.2', customers='10', price='10', **{
            'sales-units':'million kilowatthours','revenue-units':'million dollars',
            'customers-units':'number of customers','price-units':'cents per kilowatthour'})
        for state in (*eia.STATES,'US') for sector in eia.SECTORS], start=month)


def fixture_vip(year=2026):
    header = ['data_type_code','time_slot_id','seasonally_adj','category_code','cell_value','error_data','time']
    return [header] + [['P','0','yes',code,str(j*100+month),'no',f'{year}-{month:02d}']
                       for j,code in enumerate(census.VIP_PUBLIC_SERIES,1) for month in (1,2)]


class ContractReplayTests(unittest.TestCase):
    def test_eia_retains_complete_row_and_labels_aggregate(self):
        old = eia.merge_retail(pd.DataFrame(),fixture_retail())
        new = fixture_retail()
        mask = new.Geography.eq('NM') & new.Sector.eq('Residential')
        new.loc[mask, ['Sales MWh','Revenue Thousand Dollars','Price Cents per kWh']] = [float('nan'),300.,15.]
        merged = eia.merge_retail(old,new)
        prior = old.loc[old.Geography.eq('NM') & old.Sector.eq('Residential'),list(eia.FIELDS.values())].reset_index(drop=True)
        retained = merged.loc[merged['Data Status'].eq(eia.RETAINED_STATUS),list(eia.FIELDS.values())].reset_index(drop=True)
        pd.testing.assert_frame_equal(prior, retained)
        mixed = merged.loc[merged['Data Status'].eq(eia.MIXED_STATUS)]
        self.assertEqual(len(mixed),1)
        self.assertEqual(mixed.iloc[0].Sector,'Residential')
        self.assertEqual(mixed.iloc[0]['Sales MWh'],102000.)
        again = eia.merge_retail(merged,new)
        pd.testing.assert_frame_equal(merged,again)

    def test_eia_missing_new_state_without_prior_rejected(self):
        new = fixture_retail()
        new.loc[new.Geography.eq('NM') & new.Sector.eq('Residential'),'Sales MWh'] = float('nan')
        with self.assertRaisesRegex(ValueError,'without retained values'):
            eia.merge_retail(pd.DataFrame(),new)

    def test_eia_gap_after_history_rejected(self):
        old=eia.merge_retail(pd.DataFrame(),fixture_retail())
        with self.assertRaisesRegex(ValueError,'gap after retained'):
            eia.merge_retail(old,fixture_retail('2025-03'))

    def test_btos_rejects_future_and_unreleased(self):
        periods=[{'PERIOD_ID':'132','COLLECTION_END':'15-AUG-27 12.00.00.000000 AM'},
                 {'PERIOD_ID':'115','COLLECTION_END':'13-DEC-26 12.00.00.000000 AM'},
                 {'PERIOD_ID':'114','COLLECTION_END':'29-NOV-26 12.00.00.000000 AM'},
                 {'PERIOD_ID':'113','COLLECTION_END':'15-NOV-26 12.00.00.000000 AM'}]
        self.assertEqual(select_btos_period(periods,as_of=date(2026,12,4)),114)
        self.assertEqual(select_btos_period(periods,as_of=date(2026,12,2)),113)

    def test_vip_normalization_and_filters(self):
        payload=fixture_vip()
        payload.append(['V','0','yes','A12XX','999','no','2026-01'])
        payload.append(['P','0','no','A12XX','999','no','2026-01'])
        frame=census.normalize_public_vip(payload,start_year=2026)
        self.assertEqual(len(frame),2)
        self.assertEqual(frame.iloc[0]['Public Highway and Street Construction'],101)
        with self.assertRaisesRegex(ValueError,'revision window'):
            census.normalize_public_vip(payload,start_year=2025)

    def test_vip_rejects_duplicate_and_missing(self):
        payload=fixture_vip()
        with self.assertRaisesRegex(ValueError,'duplicate'):
            census.normalize_public_vip(payload+[payload[1]])
        with self.assertRaisesRegex(ValueError,'missing series'):
            census.normalize_public_vip(payload[:1]+payload[2:])

    def test_vip_request_shared(self):
        response=Mock(); response.json.return_value=fixture_vip()
        with acquisition_scope(), patch('loaders.provider_credentials.require_provider_key',return_value='fixture'), patch('requests.get',return_value=response) as get:
            first=census.fetch_public_vip(2026); second=census.fetch_public_vip(2026)
        self.assertEqual(get.call_count,1)
        self.assertEqual(get.call_args.kwargs['params']['time'],'from 2026')
        pd.testing.assert_frame_equal(first,second)

    def test_real_eia_capture(self):
        if not EIA_CAPTURE: self.skipTest('supply --eia-capture to replay provider responses')
        with ZipFile(EIA_CAPTURE) as z:
            pages=[json.loads(z.read(n)) for n in sorted(z.namelist()) if Path(n).name.startswith('eia-retail-page-')]
        self.assertTrue(pages)
        rows=[row for page in pages for row in page['data']]
        self.assertTrue(all(int(page['total'])==len(rows) for page in pages))
        candidate=eia.normalize_retail(rows,start=min(row['period'] for row in rows))
        old=pd.read_csv(ROOT/'data/energy_retail_market_history.csv',parse_dates=['Date'])
        merged=eia.merge_retail(old,candidate)
        self.assertEqual(merged.Date.min(),old.Date.min())
        self.assertGreaterEqual(len(merged),len(old))
        prev=old.set_index(eia.KEYS); after=merged.set_index(eia.KEYS)
        for col in eia.FIELDS.values():
            self.assertFalse((prev[col].notna() & after.loc[prev.index,col].isna()).any())
        earlier=old.loc[old.Date.lt(candidate.Date.min())].sort_values(eia.KEYS).reset_index(drop=True)
        pd.testing.assert_frame_equal(earlier,merged.loc[merged.Date.lt(candidate.Date.min())].reset_index(drop=True))
        print(f'Live EIA replay: {len(rows):,} records; {len(merged):,} history rows; '
              f'{merged["Data Status"].eq(eia.RETAINED_STATUS).sum()} retained state rows; '
              f'{merged["Data Status"].eq(eia.MIXED_STATUS).sum()} mixed national rows')

    def test_real_census_capture(self):
        if not CENSUS_CAPTURE: self.skipTest('supply --census-capture to replay provider responses')
        with ZipFile(CENSUS_CAPTURE) as z:
            payload=json.loads(z.read('census-vip.json')); periods=json.loads(z.read('btos-periods.json'))
        candidate=census.normalize_public_vip(payload,start_year=2026)
        old=pd.read_csv(ROOT/'data/infrastructure_construction_history.csv',parse_dates=['Observation Date'])
        cols=list(census.VIP_PUBLIC_SERIES.values())
        overlap=old.merge(candidate,on='Observation Date',suffixes=('_old','_new'))
        self.assertGreater(len(overlap),0)
        for col in cols: pd.testing.assert_series_equal(overlap[col+'_old'],overlap[col+'_new'],check_names=False,check_dtype=False)
        merged=census.merge_construction_history(old,candidate,columns=cols)
        self.assertEqual(len(merged),len(old))
        self.assertEqual(select_btos_period(periods,as_of=date(2026,12,4)),114)
        print(f'Live Census replay: {len(overlap)*len(cols)} exact public construction observations; BTOS period 114')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--eia-capture');parser.add_argument('--census-capture')
    args,remaining=parser.parse_known_args();EIA_CAPTURE=args.eia_capture;CENSUS_CAPTURE=args.census_capture
    unittest.main(argv=[sys.argv[0],*remaining],verbosity=2)
