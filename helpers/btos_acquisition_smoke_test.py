"""Synthetic XLSX tests of comparable national/sector BTOS core questions."""
from io import BytesIO
from pathlib import Path
import sys
import unittest

import pandas as pd
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import adoption_loader as a

CURRENT_AI = 'Between MMM DD and MMM DD, did this business use Artificial Intelligence (AI) in any of its business functions?'
EXPECTED_AI = 'During the next six months, do you think this business will be using Artificial Intelligence (AI) in any of its business functions?'
CURRENT_SI = 'Between MMM DD and MMM DD, did this business use Super Intelligence or SI in any of its business functions?'
EXPECTED_SI = 'During the next six months, do you think this business will be using Super Intelligence or SI in any of its business functions?'
OLD = 'Between MMM DD and MMM DD, did this business use Artificial Intelligence (AI) in producing goods or services?'


def workbook(*, sectors=False, missing_expected=False, duplicate=False, numeric_unknown=False):
    wb = Workbook()
    metadata = wb.active
    metadata.title = 'Question descriptions'
    metadata.append(['Question ID','Question Text'])
    for qid,question in [(7,OLD),(71,CURRENT_AI),(72,EXPECTED_AI),(91,CURRENT_SI),(92,EXPECTED_SI),
                         (93,'Did this business’s employees use generative AI in any work-related tasks?')]:
        metadata.append([qid,question])
    if duplicate:
        metadata.append([94,CURRENT_SI])
    dates = wb.create_sheet('Collection and Reference Dates')
    dates.append(['Smpdt','Publication Date'])
    for cycle, day in [(202523,'2025-11-20'),(202524,'2025-12-04'),(202623,'2026-11-19')]:
        dates.append([cycle,pd.Timestamp(day).to_pydatetime()])
    for name,is_error in [('Response Estimates',False),('Response Standard Errors',True)]:
        sheet = wb.create_sheet(name)
        sheet.append((['Sector'] if sectors else [])+['Question ID','Answer',202523,202524,202623])
        for sector in a.NAICS_SECTORS if sectors else ['']:
            prefix = [sector] if sectors else []
            vals = [(7,['5%',None,None]),(71,[None,'17.3%',None]),(72,[None,'21.1%',None]),
                    (91,[None,None,.246]),(92,[None,None,None if missing_expected else .286]),
                    (93,[None,None,'99%'])]
            if duplicate:
                vals.append((94,[None,None,'25%']))
            for qid,data in vals:
                if is_error:
                    data = ['0.2%' if v is not None else None for v in data]
                sheet.append(prefix+[qid,'Yes']+data)
                for cell in sheet[sheet.max_row]:
                    if isinstance(cell.value,float) and not numeric_unknown:
                        cell.number_format='0.0%'
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


class BTOSCoreTests(unittest.TestCase):
    def test_question_ids_change_and_percent_format(self):
        df = a.parse_btos_national_workbook(workbook())
        self.assertEqual(df['Cycle'].tolist(),['202524','202623'])
        self.assertAlmostEqual(df.iloc[-1]['Current AI Use'],24.6)
        self.assertAlmostEqual(df.iloc[-1]['Expected AI Use'],28.6)
        self.assertEqual(df.iloc[-1]['Expected AI Use Question ID'],'92')
        self.assertEqual(df.iloc[-1]['Current AI Use SE'],.2)

    def test_sector_matching_and_latest_date(self):
        frame = a.parse_btos_sector_workbook(workbook(sectors=True))
        self.assertEqual(len(frame),len(a.NAICS_SECTORS))
        self.assertEqual(frame['Observation Date'].nunique(),1)
        self.assertAlmostEqual(frame.iloc[0]['Expected Adoption Gap'],4.0)

    def test_missing_latest_metric_rejected(self):
        with self.assertRaises(ValueError):
            a.parse_btos_national_workbook(workbook(missing_expected=True))

    def test_duplicate_question_rejected(self):
        with self.assertRaises(ValueError):
            a.parse_btos_national_workbook(workbook(duplicate=True))

    def test_unknown_numeric_unit_rejected(self):
        with self.assertRaises(ValueError):
            a.parse_btos_national_workbook(workbook(numeric_unknown=True))

    def test_history_retains_old_rows_and_flags_revisions(self):
        full = a.parse_btos_national_workbook(workbook())
        retained = full.iloc[:1].copy()
        retained.loc[retained.index[0],'Current AI Use'] = 17.4
        merged, revisions = a._merge_national_history(retained,full)
        self.assertEqual(len(merged),2)
        self.assertAlmostEqual(merged.iloc[0]['Current AI Use'],17.4)
        self.assertEqual(len(revisions),1)
        merged2, revisions2 = a._merge_national_history(retained,full.iloc[1:])
        self.assertEqual(len(merged2),2)
        self.assertFalse(revisions2)


if __name__ == '__main__':
    unittest.main()
