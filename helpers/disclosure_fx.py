"""Replay the archived USD values against dated issuer disclosures."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict

import numpy as np
import pandas as pd

from helpers import historical_financial_fx as audit
from helpers.issuer_financial_evidence import DISCLOSURES, EARLIER_OBSERVATIONS

METRICS = ('Revenue', 'CapEx', 'Operating Income', 'Operating Cash Flow', 'Enterprise Value')
CONVERSION_FIELDS = tuple(sorted({record.field for record in DISCLOSURES}))
MAX_FX_AGE_DAYS = 14
MATCH_COLUMNS = ('row', 'archive_date', 'quote_date', 'ticker', 'period_end', 'published', 'field',
                 'amount', 'calculation', 'sources', 'currency', 'archived_native', 'quote_fx_date',
                 'disclosure_fx_date', 'usd_per_native_unit', 'fx_source', 'quote_date_usd', 'disclosure_date_usd')
VALUATION_COLUMNS = ('row', 'ticker', 'archive_date', 'quote_date', 'period_end', 'publication_date',
                     'debt_basis', 'quote_date_ev', 'disclosure_date_ev')


def rates_by_currency(rates, series_by_currency):
    result = {}
    for currency, (series_name, invert) in series_by_currency.items():
        if series_name not in rates:
            continue
        available = pd.to_numeric(rates[series_name], errors='coerce').dropna().to_dict()
        result[currency] = pd.Series({
            date: (1 / value if invert else value)
            for date, value in available.items() if np.isfinite(value) and value > 0
        }, dtype=float).sort_index()
    return result


def previous_rate(series, requested):
    if series is None or series.empty:
        return None
    requested = pd.Timestamp(requested)
    location = series.index.searchsorted(requested, side='right') - 1
    if location >= 0:
        date = series.index[location]
        if (requested - date).days <= MAX_FX_AGE_DAYS:
            return date.date().isoformat(), float(series.iloc[location])
    return None


def disclosure_rate(currency, requested, rates, fx):
    # Before the retained daily series starts, the reviewed early rates are
    # individual observations. They can only establish an exact-date rate.
    early = EARLIER_OBSERVATIONS.get(currency, {})
    value = early.get(requested, audit.EARLY.get(currency, {}).get(requested))
    if value is not None:
        _, invert = fx.FX_SERIES[currency]
        return requested, 1 / value if invert else value
    return previous_rate(rates.get(currency), requested)


def build_index(records):
    lookup = defaultdict(list)
    for record in records:
        assert record.period_end < record.published and record.amount != 0, record
        for encoded in {float(record.amount), float(np.float32(record.amount))}:
            lookup[record.ticker, record.field, encoded].append(record)
    return lookup


def disclosure_match(index, ticker, field, raw_value, observation):
    eligible = [record for record in index.get((ticker, field, raw_value), ())
                if record.published < observation]
    if len({record.period_end for record in eligible}) != 1:
        return None
    return min(eligible, key=lambda record: record.published)


def same_balance_sheet(debt, cash):
    return (debt.period_end, debt.published) == (cash.period_end, cash.published)


def consistent_no_debt(row):
    return row['Total Debt'] == 0 and row['Net Debt'] == -row['Cash']


def replay(raw, fx):
    raw = raw.reset_index(drop=True)
    baseline = fx.normalize_legacy_amounts(raw, extended_history=True)
    candidate = baseline.copy()
    provenance = []
    valuation_matches = []
    fields = build_index(DISCLOSURES)
    rates = rates_by_currency(fx._retained_fx_rates(), fx.FX_SERIES)
    status = raw['Financial Currency Status'].fillna('').str.strip()
    eligible = raw['Ticker'].isin(fx.LEGACY_CURRENCIES) & status.eq('')
    for index, row in raw.loc[eligible].iterrows():
        ticker = row['Ticker']
        currency = fx.LEGACY_CURRENCIES[ticker]
        archive = audit.day(row['Date'])
        quote = audit.day(row['Market Data Date'])
        if not archive or not quote or quote > archive:
            continue
        converted = {}
        for field in CONVERSION_FIELDS:
            raw_value = audit.number(row[field])
            original_usd = audit.number(baseline.at[index, field])
            if raw_value is None or original_usd is None or audit.known_usd(fx, ticker, field, raw_value, archive):
                continue
            fact = disclosure_match(fields, ticker, field, raw_value, min(quote, archive))
            if fact is None:
                continue
            observed_rate = disclosure_rate(currency, fact.published, rates, fx)
            if observed_rate is None:
                continue
            rate_date, rate = observed_rate
            # Convert the archived value so the comparison isolates the choice of exchange rate.
            usd = raw_value * rate
            candidate.at[index, field] = usd
            converted[field] = fact
            evidence = asdict(fact)
            evidence['sources'] = ' | '.join(fact.sources)
            provenance.append({'row': index, 'archive_date': archive, 'quote_date': quote, **evidence,
                               'currency': currency, 'archived_native': raw_value,
                               'quote_fx_date': baseline.at[index, 'Financial FX Date'],
                               'disclosure_fx_date': rate_date, 'usd_per_native_unit': rate, 'fx_source': audit.H10[currency],
                               'quote_date_usd': original_usd, 'disclosure_date_usd': usd})
        cash, debt = converted.get('Cash'), converted.get('Total Debt')
        if cash is None or not ((debt and same_balance_sheet(debt, cash)) or consistent_no_debt(row)):
            continue
        if any(audit.number(baseline.at[index, field]) is None
               for field in ('Market Cap', 'Cash', 'Total Debt', 'Enterprise Value')):
            continue
        net = candidate.at[index, 'Total Debt'] - candidate.at[index, 'Cash']
        ev = baseline.at[index, 'Market Cap'] + net
        candidate.at[index, 'Net Debt'] = net
        candidate.at[index, 'Enterprise Value'] = ev
        ebit = audit.number(baseline.at[index, 'Forward EBIT'])
        if ev > 0 and ebit is not None and abs(ebit) > 1e-9:
            candidate.at[index, 'Forward EV/EBIT'] = ev / ebit
        valuation_matches.append({'row': index, 'ticker': ticker, 'archive_date': archive, 'quote_date': quote,
                                  'period_end': cash.period_end, 'publication_date': cash.published,
                                  'debt_basis': 'same filing' if debt else 'archived zero reconciles to net debt',
                                  'quote_date_ev': baseline.at[index, 'Enterprise Value'],
                                  'disclosure_date_ev': ev})

    daily = pd.DataFrame(index=sorted(raw.loc[eligible, 'Date'].unique())).rename_axis('date')
    for metric in METRICS:
        original = baseline.loc[eligible, ['Date', metric]]
        reconstructed = candidate.loc[eligible, ['Date', metric]]
        daily[metric + ' quote USD'] = original.groupby('Date')[metric].sum(min_count=1)
        daily[metric + ' disclosure USD'] = reconstructed.groupby('Date')[metric].sum(min_count=1)
        daily[metric + ' change pct'] = 100 * (
            daily[metric + ' disclosure USD'] / daily[metric + ' quote USD'] - 1)
    return {
        'matches': pd.DataFrame.from_records(provenance, columns=MATCH_COLUMNS),
        'valuations': pd.DataFrame.from_records(valuation_matches, columns=VALUATION_COLUMNS),
        'daily': daily,
        'baseline': baseline,
        'candidate': candidate,
    }
