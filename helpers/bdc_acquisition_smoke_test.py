"""Offline tests of issuer-specific consolidated BDC acquisition contracts."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loaders.bdc_filings_loader import parse_bdc_filing

PERIOD = '2026-09-30'
FILED = '2026-11-20'
FILING = 'https://www.sec.gov/Archives/edgar/data/1/1/filing.htm'
EXHIBIT = 'https://www.sec.gov/Archives/edgar/data/1/2/earnings.htm'


def tagged_cost(value, scale=6, *, statement=True):
    """Synthetic structured-fact regression fixture, not a publisher observation."""
    value = str(value).replace(',', '')
    context = '<xbrli:context id="good"><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>'
    context += '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
    def fact(name, amount):
        return f'<ix:nonFraction name="us-gaap:{name}" contextRef="good" unitRef="usd" scale="{scale}" decimals="-{scale}">{amount}</ix:nonFraction>'
    cost = fact('InvestmentOwnedAtCost', value)
    if statement:
        cost = '<table><tr><td>' + cost + '</td><td>' + fact('Assets', '20000000') + '</td><td>' + fact('Liabilities', '10000000') + '</td></tr></table>'
    return context + cost


def filing(body):
    return ('<html><body>'+body+'</body></html>').encode()


def parse(ticker, body, **kwargs):
    return parse_bdc_filing(filing(body), period=PERIOD, ticker=ticker, source_url=FILING, filed=FILED, **kwargs)


class BDCTests(unittest.TestCase):
    def test_arcc_narrative_with_decimal_grade(self):
        body = tagged_cost(29478)
        body += '<p>As of September 30, 2026 and December 31, 2025, the weighted average grade of the portfolio at fair value was 3.1 and 3.1, respectively, and loans on non-accrual status represented 2.4% of the total investments at amortized cost (or 1.4% at fair value) and 1.8% at amortized cost (or 1.2% at fair value), respectively.</p>'
        row = parse('ARCC',body)
        self.assertEqual((row['Portfolio Cost ($mm)'],row['Nonaccrual at Cost (%)']),(29478,2.4))

    def test_gbdc_cost_first_narrative(self):
        body = tagged_cost(8052958, 3)
        body += '<p>As of September 30, 2026, we had loans in seventeen portfolio companies and preferred equity securities in five portfolio companies on non-accrual status, and non-accrual investments as a percentage of total investments at cost and fair value were 3.3% and 1.6%, respectively.</p>'
        row = parse('GBDC',body)
        self.assertAlmostEqual(row['Portfolio Cost ($mm)'],8052.958)
        self.assertEqual(row['Nonaccrual at Cost (%)'],3.3)

    def test_fsk_and_cion_earnings_exhibits(self):
        for ticker,cost,unit,ratio in [('FSK','12,423','millions',6.4),('CION','1,638,824','thousands',4.85)]:
            body = tagged_cost(cost, 3 if unit == 'thousands' else 6)
            exhibit = filing(f'<p>As of September 30, 2026, investments on non-accrual status represented 1.6% and {ratio}% of the total investment portfolio at fair value and amortized cost, respectively.</p>')
            row = parse(ticker,body,supplemental=[(EXHIBIT,FILED,exhibit)])
            self.assertEqual(row['Nonaccrual at Cost (%)'],ratio)
            self.assertEqual(row['Source URL'],EXHIBIT)
            self.assertEqual(row['Portfolio Cost Source URL'],FILING)

    def test_obdc_table_validates_denominator(self):
        body = '''<table><tr><td>September 30, 2026</td><td>December 31, 2025</td></tr>
        <tr><td>($ in thousands)</td><td>Amortized Cost</td><td>Percentage</td><td>Fair value</td><td>Percentage</td></tr>
        <tr><td>Performing</td><td>14,785,110</td><td>97.1%</td><td>14,968,315</td><td>99.2%</td><td>16,041,906</td><td>97.7%</td><td>16,283,196</td><td>98.9%</td></tr>
        <tr><td>Non-accrual</td><td>448,661</td><td>2.9%</td><td>127,612</td><td>0.8%</td><td>375,873</td><td>2.3%</td><td>187,697</td><td>1.1%</td></tr>
        <tr><td>Total</td><td>15,233,771</td><td>100.0%</td><td>15,095,927</td><td>100.0%</td><td>16,417,779</td><td>100.0%</td><td>16,470,893</td><td>100.0%</td></tr></table>'''
        body = tagged_cost(15233771, 3) + body
        row = parse('OBDC',body)
        self.assertAlmostEqual(row['Portfolio Cost ($mm)'],15233.771)
        self.assertEqual(row['Nonaccrual at Cost (%)'],2.9)
        with self.assertRaises(ValueError):
            parse('OBDC',body.replace('2.9%','8.9%'))

    def test_wrong_period_or_fair_value_only_rejected(self):
        body = tagged_cost(29478)
        for phrase in ['As of June 30, 2026, investments on non-accrual status represented 1.6% and 4.85% of the total investment portfolio at fair value and amortized cost, respectively.',
                       'As of September 30, 2026, investments on non-accrual status represented 1.6% of the total investment portfolio at fair value.']:
            with self.assertRaises(ValueError):
                parse('CION',body+'<p>'+phrase+'</p>')

    @staticmethod
    def rounded_facts(values, *, contexts=None, decimals=None, concepts=None):
        contexts = contexts or ['good'] * len(values)
        decimals = decimals or ['-6', '-5']
        concepts = concepts or ['us-gaap:InvestmentOwnedAtCost'] * len(values)
        header = ''.join(f'<xbrli:context id="{context}"><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>' for context in set(contexts))
        header += '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        for value, context, accuracy, concept in zip(values, contexts, decimals, concepts):
            attr = f' decimals="{accuracy}"' if accuracy is not None else ''
            header += f'<ix:nonFraction name="{concept}" contextRef="{context}" unitRef="usd" scale="6"{attr}>{value}</ix:nonFraction>'
        return header

    def test_same_consolidated_fact_different_publisher_rounding(self):
        body = self.rounded_facts([29478, 29477.5]) + tagged_cost(29478)
        body += '<p>As of September 30, 2026, loans on non-accrual status represented 2.4% of the total investments at amortized cost.</p>'
        row = parse('ARCC', body)
        self.assertEqual((row['Portfolio Cost ($mm)'],row['Nonaccrual at Cost (%)']),(29478,2.4))

    def test_true_conflicts_cannot_be_rescued_by_matching_balance_sheet(self):
        ratio = '<p>As of September 30, 2026, loans on non-accrual status represented 2.4% of the total investments at amortized cost.</p>'
        for facts in [self.rounded_facts([700, 500]),
                      self.rounded_facts([700, 700.2], decimals=['-5','-5']),
                      self.rounded_facts([700, 700.2], contexts=['good','other']),
                      self.rounded_facts([700, 700.2], decimals=[None,'-5']),
                      self.rounded_facts([700, 700.2], concepts=['us-gaap:InvestmentOwnedAtCost','custom:TotalInvestmentsAtCost'])]:
            with self.subTest(facts=facts), self.assertRaisesRegex(ValueError, 'Conflicting consolidated inline XBRL cost facts'):
                parse('ARCC', facts+tagged_cost(700)+ratio)

    def test_rounded_duplicate_independent_of_presentation(self):
        ratio = '<p>As of September 30, 2026, loans on non-accrual status represented 2.4% of the total investments at amortized cost.</p>'
        facts = self.rounded_facts([700, 700.2])
        self.assertEqual(parse('ARCC', facts+ratio)['Portfolio Cost ($mm)'],700.2)
        # Changing presentation does not change the authoritative structured fact.
        self.assertEqual(parse('ARCC', facts+'<p>Completely different layout</p>'+ratio)['Portfolio Cost ($mm)'],700.2)

    def test_untagged_cost_not_extracted_from_prose(self):
        body = '<p>Total investments at fair value (amortized cost of $500 and $600, respectively)</p>'
        body += '<p>As of September 30, 2026, loans on non-accrual status represented 2.4% of the total investments at amortized cost.</p>'
        with self.assertRaisesRegex(ValueError, 'No unambiguous consolidated cost'):
            parse('ARCC',body)

    def test_actual_ratio_concept_and_exclusions(self):
        body = tagged_cost(500)
        body += '<xbrli:unit id="pure"><xbrli:measure>xbrli:pure</xbrli:measure></xbrli:unit>'
        tag = '<ix:nonFraction name="ares:InvestmentOwnedNonAccrualStatusPercentOfCost" contextRef="good" unitRef="pure" scale="-2" decimals="3">2.4</ix:nonFraction>'
        fair = tag.replace('PercentOfCost','PercentOfFairValue').replace('2.4','1.4')
        self.assertEqual(parse('ARCC',body+tag+fair)['Nonaccrual at Cost (%)'],2.4)
        with self.assertRaisesRegex(ValueError, 'nonaccrual at cost'):
            parse('ARCC',body+fair)
        with self.assertRaisesRegex(ValueError, 'Conflicting consolidated inline XBRL nonaccrual'):
            parse('ARCC',body+tag+tag.replace('2.4','2.5'))

    def test_inline_xbrl_legacy_contract(self):
        body = '''<xbrli:context id="good"><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>
        <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
        <xbrli:unit id="pure"><xbrli:measure>xbrli:pure</xbrli:measure></xbrli:unit>
        <ix:nonFraction name="abc:InvestmentsOwnedAtCost" contextRef="good" unitRef="usd" scale="6">500</ix:nonFraction>
        <ix:nonFraction name="abc:NonaccrualPercentageAtCost" contextRef="good" unitRef="pure" scale="-2">2.4</ix:nonFraction>'''
        row = parse('ARCC',body)
        self.assertEqual(row['Portfolio Cost ($mm)'],500)
        self.assertEqual(row['Nonaccrual at Cost (%)'],2.4)


if __name__ == '__main__':
    unittest.main()
