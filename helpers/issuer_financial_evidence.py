"""Manually reviewed issuer figures. All values are in base currency units."""
from dataclasses import dataclass

MILLION = 1_000_000
THOUSAND = 1_000
TENTH_MILLION = 100_000


@dataclass(frozen=True)
class Disclosure:
    ticker: str
    period_end: str
    published: str
    field: str
    amount: int
    calculation: str
    sources: tuple[str, ...]


FANUC = 'https://www.fanuc.co.jp/en/ir/announce/pdf/2026/financialresult2026{}_e.pdf'
OMRON = 'https://www.omron.com/global/en/assets/file/ir/irlib/{}_financial_results.pdf'
HESAI_FY = 'https://investor.hesaitech.com/static-files/226428b3-892a-4883-a06a-abcefef0ca82'
HESAI_Q3 = 'https://investor.hesaitech.com/node/8586/pdf'
ASML_FY = 'https://www.sec.gov/Archives/edgar/data/937966/000162828026003701/financialstatementsusgaa.htm'
ASML_Q3 = 'https://www.sec.gov/Archives/edgar/data/937966/000162828026065813/financial_statementsxusx.htm'
ATS_FY = 'https://www.sec.gov/Archives/edgar/data/1394832/000139483226000017/ats-pressreleasexfy26q4.htm'
ATS_Q3 = 'https://www.sec.gov/Archives/edgar/data/1394832/000139483226000028/ats-financialstatementsxfy.htm'
TSMC_FY = 'https://investor.tsmc.com/sites/ir/annual-report/2025/2025%20TSMC%20Annual%20Report.E.pdf'
TSMC_Q3 = 'https://www.sec.gov/Archives/edgar/data/1046179/000104617926000801/0001046179-26-000801-index.htm'
BABA_FY = 'https://data.alibabagroup.com/ecms-files/1532295521/5b1cb883-8d00-4237-a148-6631cc12a5d2/Alibaba%20Group%20Announces%20March%20Quarter%202026%20and%20Fiscal%20Year%202026%20Results.pdf'
BABA_20F = 'https://data.alibabagroup.com/ir_filings/SEC/BABA/000119312526231755/baba-20260331.htm'
BABA_Q3 = 'https://data.alibabagroup.com/ecms-files/1532295521/e676aff4-e76d-489b-960a-47b9cf36485d/Alibaba%20Group%20Announces%20September%20Quarter%202026%20Results%20and%20Interim%20Results%20for%20the%20Six%20Months%20Ended%20September%2030%2C%202026.pdf'
SAP_FY = 'https://news.sap.com/2026/01/sap-announces-q4-and-fy-2025-results/'
SAP_Q3 = 'https://www.sap.com/docs/download/investors/2026/sap-2026-q3-statement.pdf'
SPOT_FY = 'https://www.sec.gov/Archives/edgar/data/1639920/000162828026006874/R30.htm'
SPOT_Q3 = 'https://www.sec.gov/Archives/edgar/data/1639920/000162828026066889/spot-20260930x6xk.htm'

EARLIER_OBSERVATIONS = {
    # Federal Reserve H.10 currency units per U.S. dollar.
    'TWD': {'2026-04-16': 31.55},
    'CNY': {'2026-05-20': 6.8005},
}

DISCLOSURES = []


def add(ticker, period_end, published, scale, sources, fields):
    for field, (components, definition) in fields.items():
        arithmetic = ' '.join(f'{part:+,d}' for part in components).lstrip('+')
        DISCLOSURES.append(Disclosure(ticker, period_end, published, field,
                                      sum(components) * scale, f'{definition} ({arithmetic})', sources))


add('FANUY', '2026-03-31', '2026-04-24', MILLION, (FANUC.format('03'),), {
    'Revenue': ((857_831,), 'Full-year net sales'),
    'CapEx': ((21_181,), 'Full-year purchases of property, plant and equipment'),
    'Operating Income': ((183_763,), 'Full-year operating income'),
    'Operating Cash Flow': ((250_896,), 'Full-year net operating cash flow'),
    'Net Income': ((166_543,), 'Full-year net income attributable to owners of the parent'),
    'Cash': ((718_071, 35_800), 'Cash and deposits plus marketable securities'),
})
add('FANUY', '2026-06-30', '2026-07-31', MILLION, (FANUC.format('06'), FANUC.format('03')), {
    'Revenue': ((857_831, 231_035, -196_363), 'Trailing-year net sales'),
    'Operating Income': ((183_763, 53_492, -42_428), 'Trailing-year operating income'),
    'Net Income': ((166_543, 50_981, -37_844), 'Trailing-year net income attributable to owners of the parent'),
    'Cash': ((721_468, 40_800), 'Cash and deposits plus marketable securities'),
})
add('FANUY', '2026-09-30', '2026-10-23', MILLION, (FANUC.format('09'), FANUC.format('03')), {
    'Revenue': ((857_831, 473_708, -407_568), 'Trailing-year net sales'),
    'Operating Income': ((183_763, 116_662, -85_964), 'Trailing-year operating income'),
    'Operating Cash Flow': ((250_896, 155_858, -127_918), 'Trailing-year operating cash flow'),
    'Net Income': ((166_543, 112_576, -79_820), 'Trailing-year net income attributable to owners of the parent'),
    'Cash': ((746_285, 40_800), 'Cash and deposits plus marketable securities'),
})
add('OMRNY', '2026-03-31', '2026-05-13', MILLION, (OMRON.format('20260513'),), {
    'Revenue': ((767_351,), 'Full-year US GAAP net sales'),
    'CapEx': ((53_105,), 'Full-year purchases of property, plant and equipment'),
    'Cash': ((166_541,), 'Cash and cash equivalents from continuing operations'),
})
add('OMRNY', '2026-09-30', '2026-11-10', MILLION, (OMRON.format('20261110'),), {
    'Cash': ((171_170,), 'IFRS cash and cash equivalents'),
    'Total Debt': ((121_511, 12_301, 75_314, 29_690), 'IFRS current and non-current bonds and borrowings plus leases'),
})
add('HSAI', '2025-12-31', '2026-03-24', THOUSAND, (HESAI_FY,), {
    'Revenue': ((3_027_573,), 'Full-year net revenue'),
})
add('HSAI', '2026-09-30', '2026-11-10', THOUSAND, (HESAI_Q3, HESAI_FY), {
    'Revenue': ((3_027_573, 2_609_675, -2_027_085), 'Trailing-year net revenue'),
    'Cash': ((3_135_226, 3_857_955), 'Cash and cash equivalents plus short-term investments'),
    'Total Debt': ((667_910, 247_165, 59_654), 'Short-term borrowings plus long-term borrowings and noncurrent lease liabilities'),
})
add('ASML', '2025-12-31', '2026-01-28', TENTH_MILLION, (ASML_FY,), {
    'Revenue': ((326_673,), 'Full-year net sales in tenths of millions'),
    'Operating Income': ((113_014,), 'Full-year operating income in tenths of millions'),
    'Net Income': ((96_094,), 'Full-year net income in tenths of millions'),
    'CapEx': ((15_736, 576), 'Full-year purchases of property, plant and equipment and intangibles in tenths of millions'),
    'Operating Cash Flow': ((126_585,), 'Full-year operating cash flow in tenths of millions'),
    'Cash': ((129_160, 4_059), 'Cash and cash equivalents plus short-term investments in tenths of millions'),
    'Total Debt': ((27_090,), 'Reported long-term debt in tenths of millions'),
})
add('ASML', '2026-09-27', '2026-10-14', TENTH_MILLION, (ASML_Q3, ASML_FY), {
    'Revenue': ((326_673, 297_554, -229_492), 'Trailing-year net sales in tenths of millions'),
    'Operating Income': ((113_014, 117_868, -78_705), 'Trailing-year operating income in tenths of millions'),
    'Net Income': ((96_094, 106_347, -67_698), 'Trailing-year net income in tenths of millions'),
    'Operating Cash Flow': ((126_585, 113_150, -12_482), 'Trailing-year operating cash flow in tenths of millions'),
    'Cash': ((80_309, 47_042), 'Cash and cash equivalents plus short-term investments in tenths of millions'),
    'Total Debt': ((19_630,), 'Reported long-term debt in tenths of millions'),
})
add('ATS', '2026-03-31', '2026-05-28', THOUSAND, (ATS_FY,), {
    'Revenue': ((2_972_932,), 'Full-year revenue'),
})
add('ATS', '2026-09-27', '2026-11-04', THOUSAND, (ATS_Q3, ATS_FY), {
    'Revenue': ((2_972_932, 1_359_487, -1_465_176), 'Trailing-year revenue'),
    'Cash': ((230_968,), 'Cash and cash equivalents'),
})
add('TSM', '2025-12-31', '2026-04-16', THOUSAND, ('https://www.sec.gov/Archives/edgar/data/1046179/000162828026025362/tsm-20251231.htm',), {
    'Revenue': ((3_809_054_272,), 'Full-year net revenue'),
})
add('TSM', '2026-09-30', '2026-11-13', THOUSAND, (TSMC_Q3, TSMC_FY), {
    'Revenue': ((3_809_054_272, 3_898_726_974, -2_762_963_851), 'Trailing-year net revenue reconstructed at filed precision'),
})
add('BABA', '2026-03-31', '2026-05-13', MILLION, (BABA_FY,), {
    'Revenue': ((1_023_670,), 'Full-year native-currency reported revenue'),
})
add('BABA', '2026-03-31', '2026-05-20', MILLION, (BABA_20F,), {
    'CapEx': ((126_063, 874), 'Full-year purchases of land use rights, property, equipment and intangibles'),
})
add('BABA', '2026-09-30', '2026-11-19', MILLION, (BABA_Q3, BABA_FY), {
    'Revenue': ((1_023_670, 540_472, -495_447), 'Trailing-year reported revenue'),
    'Cash': ((192_143, 168_017, 67_081), 'Cash and cash equivalents, short-term investments and other current equity securities and investments'),
})
add('SAP', '2025-12-31', '2026-01-29', MILLION, (SAP_FY,), {
    'Revenue': ((36_800,), 'Full-year IFRS total revenue'),
})
add('SAP', '2026-09-30', '2026-10-21', MILLION, (SAP_Q3, SAP_FY), {
    'Revenue': ((36_800, 29_703, -27_116), 'Trailing-year IFRS total revenue'),
    'Cash': ((9_364, 1_633), 'Cash and cash equivalents plus other current financial assets'),
})
add('SPOT', '2025-12-31', '2026-02-10', MILLION, (SPOT_FY,), {
    'Revenue': ((17_186,), 'Full-year revenue'),
})
add('SPOT', '2026-09-30', '2026-10-22', MILLION, (SPOT_Q3, SPOT_FY), {
    'Revenue': ((17_186, 14_279, -12_655), 'Trailing-year revenue'),
})
