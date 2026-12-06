"""Point-in-time borrower balance and scoped repair regressions; no live requests."""
from pathlib import Path
import sys
import unittest
import tempfile
from unittest.mock import patch
import pandas as pd
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analytics.borrower_strain_history import (instant_group_fact, CASH_GROUPS,
    DEBT_GROUPS, FUNDAMENTAL_COLUMNS, snapshot_to_sector_data)
from analytics.deployment_funding_mix import _normalize_fundamentals
from loaders.borrower_finance_refresh import _reconcile_snapshot_debt
from helpers import repair_borrower_balances as repair


def facts(entries, cik=2488):
    tags = {}
    for tag, end, filed, accession, val, unit in entries:
        tags.setdefault(tag, {'units': {}})['units'].setdefault(unit, []).append(
            dict(end=end, filed=filed, accn=accession, val=val, form='10-Q'))
    return {'cik': cik, 'facts': {'us-gaap': tags}}


def row(**kw):
    r = {c: '' for c in FUNDAMENTAL_COLUMNS}
    r.update({'Date':'2014-12-31','Observation Frequency':'Historical Annual','Ticker':'AMD',
              'Financial Period End':'2014-09-27','Financial Filing Date':'2014-10-30',
              'Revenue':'100','Operating Cash Flow':'30','CapEx':'10','Free Cash Flow':'20','EBITDA':'40',
              'OCF Quarters':'4','CapEx Quarters':'4','Total Debt':'3226000000','Debt Period End':'2026-06-27',
              'Debt Definition':'Total debt, net','Cash':'1060000000','Net Debt':'2166000000',
              'Source URL':'https://data.sec.gov/api/xbrl/companyfacts/CIK0000002488.json'})
    r.update(kw)
    return r


class BalanceIntegrity(unittest.TestCase):
    def test_recency_before_tag_preference(self):
        data = facts([
            ('CashCashEquivalentsAndShortTermInvestments','2013-09-28','2013-10-30','0000002488-13-000001',106,'USD'),
            ('CashAndCashEquivalentsAtCarryingValue','2026-09-26','2026-11-04','0000002488-26-000002',700,'USD')])
        value = instant_group_fact(data, CASH_GROUPS, '2026-12-05')
        self.assertEqual(value.value, 700)
        self.assertEqual(str(value.period_end.date()), '2026-09-26')
        self.assertEqual(instant_group_fact(data, CASH_GROUPS, '2014-12-31').value,106)

    def test_exact_period_filing_and_currency(self):
        tag='CashAndCashEquivalentsAtCarryingValue'
        data=facts([(tag,'2014-09-27','2014-10-30','0000002488-14-000001',30,'USD'),
                    (tag,'2014-09-27','2015-01-01','0000002488-15-000001',999,'USD'),
                    (tag,'2026-06-27','2014-10-31','0000002488-14-000002',999,'USD'),
                    (tag,'2014-09-27','2014-11-01','0000002488-14-000003',999,'pure')])
        val=instant_group_fact(data,CASH_GROUPS,'2014-12-31',period_end='2014-09-27')
        self.assertEqual(val.value,30)
        self.assertTrue(np.isnan(instant_group_fact(data,CASH_GROUPS,'2014-12-31',period_end='2014-06-30').value))

    def test_same_accession_required_and_missing_not_zero(self):
        data=facts([('DebtCurrent','2014-09-27','2014-10-30','0000002488-14-000001',1,'USD'),
                    ('DebtNoncurrent','2014-09-27','2014-10-30','0000002488-14-000002',2,'USD')])
        self.assertTrue(np.isnan(instant_group_fact(data,DEBT_GROUPS,'2014-12-31').value))
        data['facts']['us-gaap']['DebtNoncurrent']['units']['USD'][0]['accn']='0000002488-14-000001'
        self.assertEqual(instant_group_fact(data,DEBT_GROUPS,'2014-12-31').value,3)

    def test_live_repair_preserves_flow_and_current_row(self):
        old=row()
        current=row(**{'Date':'2026-12-05','Observation Frequency':'Current SEC refresh','Financial Period End':'2026-09-26',
            'Financial Filing Date':'2026-11-04','Debt Period End':'2026-09-26','Total Debt':'100','Cash':'30',
            'Cash Period End':'2026-09-26','Cash Definition':'CashAndCashEquivalentsAtCarryingValue','Net Debt':'70'})
        data=facts([('CashAndCashEquivalentsAtCarryingValue','2014-09-27','2014-10-30','0000002488-14-000001',30,'USD'),
                    ('LongTermDebt','2014-09-27','2014-10-30','0000002488-14-000001',50,'USD')])
        df=pd.DataFrame([old,current])
        out,log=repair.repair_balances(df,pd.DataFrame(),{'AMD':data})
        self.assertEqual(float(out.iloc[0]['Net Debt']),20)
        self.assertEqual(out.iloc[0]['Debt Period End'],'2014-09-27')
        self.assertEqual(out.iloc[0]['Revenue'],old['Revenue'])
        pd.testing.assert_series_equal(out.iloc[1],df.iloc[1])
        self.assertEqual(len(log),1)
        self.assertEqual(log.iloc[0]["Cash Evidence Accession"], "0000002488-14-000001")

    def test_offline_reviewed_ledger_requires_cutoff_and_exact_period(self):
        df=pd.DataFrame([row()]); ledger=pd.DataFrame([
            {'Ticker':'AMD','Period End':'2014-09-27','Filing Date':'2014-10-30','Debt':'50','Definition':'Total debt, net',
             'Source URL':'https://www.sec.gov/Archives/edgar/data/2488/filing.htm','Evidence Note':'Reviewed'},
            {'Ticker':'AMD','Period End':'2014-09-27','Filing Date':'2015-01-01','Debt':'999','Definition':'Total debt, net',
             'Source URL':'https://www.sec.gov/Archives/edgar/data/2488/filing.htm','Evidence Note':'Reviewed'}])
        out,log=repair.repair_balances(df,ledger)
        self.assertEqual(float(out.iloc[0]['Total Debt']),50)
        self.assertEqual(out.iloc[0]['Cash'],'')
        self.assertEqual(out.iloc[0]['Net Debt'],'')
        self.assertEqual(log.iloc[0]['Debt Evidence Filing Date'],'2014-10-30')
        again,log2=repair.repair_balances(out,ledger)
        pd.testing.assert_frame_equal(again,out)
        self.assertTrue(log2.empty)

    def test_runtime_read_guard(self):
        df=pd.DataFrame([row()])
        cohort=snapshot_to_sector_data(df)['Historical Borrower Strain Cohort']
        self.assertTrue(pd.isna(cohort.iloc[0]['Net Debt']))
        normalized=_normalize_fundamentals(df)
        self.assertTrue(pd.isna(normalized.iloc[0]['Total Debt']))
        self.assertTrue(pd.isna(normalized.iloc[0]['Cash']))

    def test_refresh_scoped_reconciliation(self):
        df=pd.DataFrame([row(),row(**{'Date':'2026-12-05','Financial Period End':'2026-09-26','Financial Filing Date':'2026-11-04','Cash Period End':'2013-09-28'})])
        debt={'Debt':70,'Period End':'2026-09-26','Filing Date':'2026-11-04','Definition':'Total debt, net'}
        with self.assertRaises(ValueError):
            _reconcile_snapshot_debt(df,ticker='AMD',debt_row=debt)
        _reconcile_snapshot_debt(df,ticker='AMD',debt_row=debt,observation_date='2026-12-05')
        self.assertEqual(df.iloc[0]['Total Debt'],'3226000000')
        self.assertTrue(pd.isna(df.iloc[1]['Net Debt']))
        _reconcile_snapshot_debt(df,ticker='AMD',debt_row=debt,observation_date='2014-12-31')
        self.assertTrue(pd.isna(df.iloc[0]['Total Debt']))

    def test_no_generic_replacement_for_intentionally_unresolved_current_debt(self):
        df=pd.DataFrame([row(**{'Observation Frequency':'Current SEC refresh','Total Debt':'','Debt Period End':'','Debt Definition':'','Net Debt':''})])
        data=facts([('LongTermDebt','2014-09-27','2014-10-30','0000002488-14-000001',50,'USD')])
        out,_=repair.repair_balances(df,pd.DataFrame(),{'AMD':data})
        self.assertEqual(out.iloc[0]['Total Debt'],'')

    def test_live_stage_does_not_overwrite_inputs(self):
        from analytics.borrower_strain_history import LEDGER_COLUMNS, BORROWER_STRAIN_CIKS
        data = facts([('CashAndCashEquivalentsAtCarryingValue','2014-09-27','2014-10-30','0000002488-14-000001',30,'USD'),
                      ('LongTermDebt','2014-09-27','2014-10-30','0000002488-14-000001',50,'USD')])
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); retained=root/'data'; retained.mkdir()
            pd.DataFrame([row()]).to_csv(retained/repair.FUNDAMENTALS,index=False)
            pd.DataFrame(columns=['Ticker','Period End','Filing Date','Debt','Definition','Source URL','Evidence Note']).to_csv(retained/repair.DEBT_LEDGER,index=False)
            pd.DataFrame(columns=LEDGER_COLUMNS).to_csv(retained/repair.COMMITMENTS,index=False)
            history=pd.DataFrame([{'Date':'2014-12-31','Observation Frequency':'Historical Annual'}])
            for name in (repair.HISTORY,repair.REVIEW):history.to_csv(retained/name,index=False)
            before={p.name:p.read_bytes() for p in retained.iterdir()}
            with patch.object(repair,'sec_user_agent',return_value='Fixture test fixture@example.invalid'), patch.object(repair,'SecClient') as client:
                def get(url):
                    cik=int(url.split('CIK')[1].split('.')[0])
                    return data if cik==2488 else {'cik':cik,'facts':{'us-gaap':{}}}
                client.return_value.json.side_effect=get
                result=repair.stage(root,root/'stage',live=True)
                self.assertEqual(client.return_value.json.call_count,len(BORROWER_STRAIN_CIKS))
            self.assertEqual(result['SEC_errors'],{})
            self.assertEqual(result['amended_rows'],1)
            self.assertEqual(pd.read_csv(root/'stage'/'data'/repair.FUNDAMENTALS).iloc[0]['Net Debt'],20)
            self.assertEqual({p.name:p.read_bytes() for p in retained.iterdir()},before)
            with self.assertRaises(ValueError):repair.stage(root,retained,live=False)


class ReviewedAnetDebtTests(unittest.TestCase):
    def test_reviewed_zero_exact_period_and_cutoff(self):
        from analytics.borrower_strain_history import reviewed_anet_debt
        from config.borrower_debt_review import ANET_ZERO_DEBT_REVIEWS
        self.assertEqual(len(ANET_ZERO_DEBT_REVIEWS),19)
        for period,filed,accession,url,form,note in ANET_ZERO_DEBT_REVIEWS:
            with self.subTest(period=period):
                result=reviewed_anet_debt('ANET',filed,period)
                self.assertEqual(result.value,0)
                self.assertEqual(result.accession,accession)
                self.assertTrue(url.startswith('https://www.sec.gov/Archives/edgar/data/1596532/'))
                self.assertTrue(np.isnan(reviewed_anet_debt('ANET',pd.Timestamp(filed)-pd.Timedelta(days=1),period).value))
                self.assertTrue(np.isnan(reviewed_anet_debt('AMD',filed,period).value))
        self.assertTrue(np.isnan(reviewed_anet_debt('ANET','2027-03-31','2026-12-31').value))

    def test_live_debt_precedence_and_lease_exclusion(self):
        from analytics.borrower_strain_history import borrower_debt_fact
        end='2026-09-30'; filed='2026-11-04'; accession='0001596532-26-000254'
        data=facts([('LongTermDebt',end,filed,accession,75,'USD')],cik=1596532)
        self.assertEqual(borrower_debt_fact('ANET',data,'2026-12-05',end).value,75)
        data['cik']=2488
        self.assertTrue(np.isnan(borrower_debt_fact('ANET',data,'2026-12-05',end).value))
        data=facts([('LongTermDebtAndFinanceLeaseObligations',end,filed,accession,75,'USD')],cik=1596532)
        self.assertEqual(borrower_debt_fact('ANET',data,'2026-12-05',end).value,0)
        self.assertTrue(np.isnan(borrower_debt_fact('ANET',data,'2027-03-01','2026-12-31').value))
        data['cik']=2488
        self.assertTrue(np.isnan(borrower_debt_fact('ANET',data,'2026-12-05',end).value))

    def test_snapshot_recovers_zero_without_carrying_forward(self):
        from analytics import borrower_strain_history as hist
        with patch.object(hist,'ttm_fact',return_value=hist.FactValue(100,pd.Timestamp('2026-09-30'),pd.Timestamp('2026-11-04'),'fixture',quarters=4)):
            data=facts([('CashAndCashEquivalentsAtCarryingValue','2026-09-30','2026-11-04','0001596532-26-000254',30,'USD'),
                        ('LongTermDebt','2014-06-30','2014-08-01','0001596532-14-000004',0,'USD')],cik=1596532)
            out=hist.build_company_snapshot('ANET',data,'2026-12-05','Current SEC refresh')
            self.assertEqual(out['Debt Period End'],'2026-09-30')
            self.assertEqual(out['Total Debt'],0)
            self.assertEqual(out['Net Debt'],-30)
        with patch.object(hist,'ttm_fact',return_value=hist.FactValue(100,pd.Timestamp('2026-12-31'),pd.Timestamp('2027-02-15'),'fixture',quarters=4)):
            out=hist.build_company_snapshot('ANET',data,'2027-03-01','Current SEC refresh')
            self.assertTrue(np.isnan(out['Total Debt']))
            self.assertTrue(np.isnan(out['Net Debt']))

    def test_repair_idempotent_and_unreviewed_period_stays_missing(self):
        anet=row(**{'Ticker':'ANET','Date':'2026-12-05','Observation Frequency':'Current SEC refresh',
            'Financial Period End':'2026-09-30','Financial Filing Date':'2026-11-04','Total Debt':'','Debt Period End':'',
            'Debt Definition':'','Cash':'30','Cash Period End':'2026-09-30','Cash Definition':'CashAndCashEquivalentsAtCarryingValue',
            'Net Debt':'','Source URL':'https://data.sec.gov/api/xbrl/companyfacts/CIK0001596532.json'})
        original=pd.DataFrame([anet]);out,log=repair.repair_balances(original,pd.DataFrame())
        self.assertEqual(float(out.iloc[0]['Net Debt']),-30)
        self.assertEqual(log.iloc[0]['Debt Evidence Accession'],'0001596532-26-000254')
        self.assertEqual(log.iloc[0]['Debt Resolution'],'filing-reviewed ANET borrowing balance')
        self.assertEqual(original.iloc[0]['Total Debt'],'')
        again,log2=repair.repair_balances(out,pd.DataFrame());pd.testing.assert_frame_equal(again,out);self.assertTrue(log2.empty)
        unreviewed=original.copy();unreviewed.loc[0,['Date','Financial Period End','Financial Filing Date','Cash Period End']]=['2027-03-01','2026-12-31','2027-02-15','2026-12-31']
        missing,_=repair.repair_balances(unreviewed,pd.DataFrame());self.assertEqual(missing.iloc[0]['Total Debt'],'')



if __name__=='__main__':
    unittest.main(verbosity=2)
