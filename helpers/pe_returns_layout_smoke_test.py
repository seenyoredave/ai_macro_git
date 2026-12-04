"""Offline regression coverage for the two publisher Figure 1 layouts."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders import pe_us_returns_retained as r

# Transcribed table structure and figures from publisher's 2024 and 2025 PDF
# Figure 1. Fixtures are tests only; production data always uses downloaded PDFs.
HEADER = 'Index  6 Mo  1 Yr  3 Yr  5 Yr  10 Yr  15 Yr  20 Yr  25 Yr'
FIGURE = 'Figure 1 US private equity and venture capital index returns'
COVER_2024 = 'CALENDAR YEAR ■ 2024\nUS PE/ VC BENCHMARK COMMENTARY\nCalendar Year 2024 Highlights'
COVER_2025 = 'US Private Equity & Venture Capital Benchmark Commentary\nCalendar Year 2025'
TABLE_2024 = '\n'.join([
    FIGURE, 'Periods Ended December 31, 2024 • Percent (%)', HEADER,
    'CA US Private Equity*  4.6  8.1  4.4  15.8  15.1  16.0  13.9  12.1',
    'Russell 2000® mPME  9.7  11.5  2.6  7.9  8.0  11.1  8.3  8.3',
    'S&P 500 mPME  8.5  25.0  10.0  15.0  13.3  14.1  10.7  9.1',
    'CA US Venture Capital  4.7  6.2  -6.4  15.1  13.7  14.8  11.9  8.0',
    'Russell 2000® mPME  9.6  11.5  2.3  7.6  7.9  10.8  8.1  8.2',
])
TABLE_2025 = '\n'.join([
    FIGURE, 'Periods ended December 31, 2025 • Percent (%)', HEADER.lower(),
    'CA US Private Equity*  4.5  8.7  8.7  11.7  15.2  15.0  13.2  12.4',
    'Russell 2000® mPME  14.9  12.9  13.7  6.8  9.9  9.9  8.7  8.8',
    'S&P 500 mPME  11.0  17.9  23.0  14.9  15.1  14.3  11.3  10.0',
    'CA US Venture Capital  14.1  21.1  8.7  10.2  14.9  15.5  12.9  8.1',
    'Russell 2000® mPME  14.8  13.3  13.8  6.8  9.7  9.7  8.6  8.8',
])


class LayoutTests(unittest.TestCase):
    def extract(self, *texts):
        pages = [Mock(**{'extract_text.return_value': t}) for t in texts]
        with patch('pypdf.PdfReader', return_value=Mock(pages=pages)):
            return r.extract_first_page(b'%PDF-fixture')

    def test_2024_table_on_second_page(self):
        text = self.extract(COVER_2024, TABLE_2024, 'Figure 2')
        row = r.parse_report(text, year=2024, source_url=r.PDF_URLS[2024])
        self.assertEqual((row['pe_1y_net_pct'], row['pe_5y_annualized_net_pct'],
                          row['sp500_5y_mpme_pct'], row['russell2000_5y_mpme_pct']),
                         (8.1, 15.8, 15.0, 7.9))

    def test_2025_table_on_cover(self):
        text = self.extract(COVER_2025+'\n'+TABLE_2025, 'Figure 2')
        row = r.parse_report(text, year=2025, source_url=r.PDF_URLS[2025])
        self.assertEqual((row['pe_1y_net_pct'], row['pe_5y_annualized_net_pct'],
                          row['sp500_5y_mpme_pct'], row['russell2000_5y_mpme_pct']),
                         (8.7, 11.7, 14.9, 6.8))

    def test_indented_rows_do_not_swallow_sp500(self):
        for year, cover, table, expected in [(2024,COVER_2024,TABLE_2024,15.0),
                                             (2025,COVER_2025,TABLE_2025,14.9)]:
            text = cover + '\n' + '\n'.join('   '+line for line in table.splitlines())
            row = r.parse_report(text, year=year, source_url=r.PDF_URLS[year])
            self.assertEqual(row['sp500_5y_mpme_pct'], expected)

    def test_sidebar_on_vc_line_preserves_prior_sp500_row(self):
        text = COVER_2025+'\n'+TABLE_2025.replace('CA US Venture Capital','Drew Carneal    CA US Venture Capital')
        row = r.parse_report(text, year=2025, source_url=r.PDF_URLS[2025])
        self.assertEqual(row['sp500_5y_mpme_pct'], 14.9)

    def test_missing_pe_sp500_cannot_use_vc_comparator(self):
        table = TABLE_2025.replace('S&P 500 mPME  11.0  17.9  23.0  14.9  15.1  14.3  11.3  10.0\n', '')
        table += '\nS&P 500 mPME  11.0  18.0  22.8  14.8  15.0  14.2  11.3  9.9'
        with self.assertRaises(r.ReturnSourceRejected):
            r.parse_report(COVER_2025+'\n'+table, year=2025, source_url=r.PDF_URLS[2025])

    def test_duplicate_pe_sp500_rejected(self):
        line = next(line for line in TABLE_2025.splitlines() if line.startswith('S&P 500'))
        text = COVER_2025+'\n'+TABLE_2025.replace(line, line+'\n'+line)
        with self.assertRaises(r.ReturnSourceRejected):
            r.parse_report(text, year=2025, source_url=r.PDF_URLS[2025])

    def test_wrong_period_not_rescued_by_cover_date(self):
        text = COVER_2024 + '\nDecember 31, 2024\n' + TABLE_2024.replace('December 31, 2024', 'December 31, 2023')
        with self.assertRaises(r.ReturnSourceRejected):
            r.parse_report(text, year=2024, source_url=r.PDF_URLS[2024])

    def test_missing_pe_comparator_cannot_use_vc(self):
        text = COVER_2024+'\n'+TABLE_2024.replace('Russell 2000® mPME  9.7', 'Other index  9.7')
        with self.assertRaises(r.ReturnSourceRejected):
            r.parse_report(text, year=2024, source_url=r.PDF_URLS[2024])

    def test_duplicate_figure_rejected(self):
        with self.assertRaises(r.ReturnSourceRejected):
            self.extract(COVER_2024, TABLE_2024, TABLE_2024)

    def test_missing_horizon_rejected(self):
        with self.assertRaises(r.ReturnSourceRejected):
            r.parse_report(COVER_2024+'\n'+TABLE_2024.replace('5 Yr','4 Yr'), year=2024, source_url=r.PDF_URLS[2024])


if __name__ == '__main__':
    unittest.main()
