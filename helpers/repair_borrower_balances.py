#!/usr/bin/env python3
"""Stage a point-in-time balance repair; never overwrite the source tables.

Run from the project root with --live to use SEC Companyfacts plus the retained
reviewed debt ledger. Without --live, use only dated retained evidence. Copy
only the three staged data files into the project after reviewing reconciliation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from analytics.borrower_strain_history import (
    BORROWER_STRAIN_CIKS, CASH_GROUPS, DEBT_GROUPS, ANET_BORROWING_GROUPS, FUNDAMENTAL_COLUMNS,
    instant_group_observations, select_instant_group_fact, reviewed_anet_debt,
)
from config.borrower_debt_review import ANET_ZERO_DEBT_REVIEWS
from helpers.backfill_borrower_strain import (
    SecClient, SEC_COMPANYFACTS, sec_user_agent, build_history,
)

FUNDAMENTALS = 'borrower_strain_fundamentals_history.csv'
DEBT_LEDGER = 'debt_financing_observations.csv'
COMMITMENTS = 'capital_commitments_history.csv'
HISTORY = 'borrower_strain_history.csv'
REVIEW = 'borrower_strain_backfill_review.csv'
BALANCE_COLUMNS = ('Total Debt', 'Debt Period End', 'Debt Definition', 'Cash',
                   'Cash Period End', 'Cash Definition', 'Net Debt', 'Financial Filing Date')


def _day(value):
    return pd.to_datetime(value, errors='coerce')


def _amount(value):
    value = pd.to_numeric(value, errors='coerce')
    return float(value) if pd.notna(value) and np.isfinite(value) and value >= 0 else None


def _text(value):
    return '' if pd.isna(value) else str(value).strip()


def _source_valid(url, ticker):
    cik = BORROWER_STRAIN_CIKS[ticker]
    parsed = urlsplit(_text(url))
    return parsed.scheme == 'https' and (
        (parsed.hostname == 'data.sec.gov' and parsed.path == f'/api/xbrl/companyfacts/CIK{cik}.json')
        or (parsed.hostname == 'www.sec.gov' and parsed.path.startswith(f'/Archives/edgar/data/{int(cik)}/')))


def _reviewed_debt(ledger, ticker, target, cutoff):
    eligible = []
    for row in ledger:
        if row.get('Ticker') != ticker or _day(row.get('Period End')) != target:
            continue
        filed = _day(row.get('Filing Date'))
        amount = _amount(row.get('Debt'))
        if (pd.isna(filed) or not target <= filed <= cutoff or amount is None
                or not _text(row.get('Definition')) or not _text(row.get('Evidence Note'))
                or not _source_valid(row.get('Source URL'), ticker)):
            continue
        eligible.append((filed, amount, row['Definition'], row['Source URL']))
    if not eligible:
        return None
    latest = max(item[0] for item in eligible)
    latest_rows = [item for item in eligible if item[0] == latest]
    if len({(item[1], item[2]) for item in latest_rows}) != 1:
        return None
    filed, amount, definition, url = latest_rows[0]
    return amount, filed, definition, url, ""


def _dated_retained(row, value, prefix, target, cutoff):
    period = _day(row.get(f'{prefix} Period End'))
    filed = _day(row.get('Financial Filing Date'))
    amount = _amount(row.get(value))
    return (amount is not None and pd.notna(period) and period == target and
            pd.notna(filed) and period <= filed <= cutoff and
            bool(_text(row.get(f'{prefix} Definition'))) and _source_valid(row.get('Source URL'), row['Ticker']))


def repair_balances(original, ledger, facts_by_ticker=None):
    """Keep row identities and flow facts; repair only balances/provenance.

    A missing matched-debt observation on a current refresh is intentional:
    do not bypass that separate definition-matched debt contract. The generic
    historical balance repair never writes to the dedicated debt ledger.
    """
    if not set(FUNDAMENTAL_COLUMNS).issubset(original.columns):
        raise ValueError('Unexpected fundamentals schema')
    if original.duplicated(['Date', 'Ticker']).any():
        raise ValueError('Duplicate observation identity')
    if not set(original['Ticker']).issubset(BORROWER_STRAIN_CIKS):
        raise ValueError('Unexpected issuer in fundamentals')
    result = original.copy().astype(object)
    evidence = []
    indexed = {}
    for ticker, facts in (facts_by_ticker or {}).items():
        if ticker not in BORROWER_STRAIN_CIKS or str(facts.get('cik', '')).lstrip('0') != BORROWER_STRAIN_CIKS[ticker].lstrip('0'):
            raise ValueError(f'{ticker}: SEC Companyfacts identity mismatch')
        indexed[ticker] = {'Debt': instant_group_observations(facts, ANET_BORROWING_GROUPS if ticker == 'ANET' else DEBT_GROUPS),
                           'Cash': instant_group_observations(facts, CASH_GROUPS)}
    ledger_rows = ledger.to_dict('records')
    for idx, row in original.iterrows():
        ticker = row['Ticker']
        cutoff = _day(row['Date'])
        target = _day(row['Financial Period End'])
        original_filed = _day(row['Financial Filing Date'])
        valid_target = (pd.notna(target) and pd.notna(original_filed) and pd.notna(cutoff)
                        and target <= original_filed <= cutoff)
        current = row['Observation Frequency'] == 'Current SEC refresh'
        filings = [original_filed] if pd.notna(original_filed) else []
        methods = {}
        for value, prefix in [('Total Debt', 'Debt'), ('Cash', 'Cash')]:
            period_col, definition_col = f'{prefix} Period End', f'{prefix} Definition'
            if valid_target and _dated_retained(row, value, prefix, target, cutoff):
                methods[prefix] = ('dated retained balance', '', _text(row['Source URL']), '')
                continue
            recovered = None
            # A deliberately missing current debt contract stays missing.
            intentional_missing = current and prefix == 'Debt' and _amount(row[value]) is None and not _text(row[period_col]) and ticker != 'ANET'
            if valid_target and not intentional_missing:
                if prefix == 'Debt':
                    recovered = _reviewed_debt(ledger_rows, ticker, target, cutoff)
                    if recovered is not None:
                        method = 'reviewed retained SEC debt ledger'
                if recovered is None and ticker in indexed:
                    # For current debt with a reviewed definition, do not
                    # silently substitute a generic XBRL debt definition.
                    reviewed_definition = current and prefix == 'Debt' and ticker != 'ANET' and bool(_text(row[definition_col])) and _text(row[definition_col]) not in {';'.join(group) for group in DEBT_GROUPS}
                    if not reviewed_definition:
                        fact = select_instant_group_fact(indexed[ticker][prefix], cutoff, period_end=target)
                        if pd.notna(fact.value):
                            recovered = (float(fact.value), fact.filed, ';'.join(fact.tags),
                                         SEC_COMPANYFACTS.format(cik=BORROWER_STRAIN_CIKS[ticker]), fact.accession)
                            method = 'eligible SEC Companyfacts'
            if recovered is None and valid_target and prefix == 'Debt' and ticker == 'ANET':
                fact = reviewed_anet_debt(ticker, cutoff, target)
                if pd.notna(fact.value):
                    source = next(entry[3] for entry in ANET_ZERO_DEBT_REVIEWS if entry[2] == fact.accession)
                    recovered = (0.0, fact.filed, ';'.join(fact.tags), source, fact.accession)
                    method = 'filing-reviewed ANET borrowing balance'
            if recovered is None:
                result.loc[idx, [value, period_col, definition_col]] = ''
                methods[prefix] = ('retained missing by debt contract' if intentional_missing else 'unverified or unavailable; missing', '', '', '')
            else:
                amount, filed, definition, source, accession = recovered
                result.loc[idx, [value, period_col, definition_col]] = [str(amount), target.date().isoformat(), definition]
                filings.append(filed)
                methods[prefix] = (method, filed.date().isoformat(), source, accession)
        updated = result.loc[idx]
        debt, cash = _amount(updated['Total Debt']), _amount(updated['Cash'])
        if debt is not None and cash is not None and valid_target and _day(updated['Debt Period End']) == _day(updated['Cash Period End']) == target:
            net = debt - cash
            prior_net = pd.to_numeric(row['Net Debt'], errors='coerce')
            result.at[idx, 'Net Debt'] = row['Net Debt'] if pd.notna(prior_net) and abs(float(prior_net) - net) < 0.005 else str(net)
        else:
            result.at[idx, 'Net Debt'] = ''
        if valid_target and filings:
            result.at[idx, 'Financial Filing Date'] = max(filings).date().isoformat()
        after = result.loc[idx]
        if any(_text(row[col]) != _text(after[col]) for col in BALANCE_COLUMNS):
            record = {'Date': row['Date'], 'Ticker': ticker, 'Observation Frequency': row['Observation Frequency'],
                      'Target Period': row['Financial Period End']}
            for col in BALANCE_COLUMNS:
                record['Before ' + col] = row[col]
                record['After ' + col] = after[col]
            for prefix, (method, filed, url, accession) in methods.items():
                record[prefix + ' Resolution'] = method
                record[prefix + ' Evidence Filing Date'] = filed
                record[prefix + ' Evidence URL'] = url
                record[prefix + ' Evidence Accession'] = accession
            evidence.append(record)
    return result, pd.DataFrame(evidence)


def _read(path):
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def stage(root, out, *, live=False):
    root, out = Path(root).resolve(), Path(out).resolve()
    if out == root or (root / 'data') in (out, *out.parents) or (root / 'archive') in (out, *out.parents):
        raise ValueError('Output directory must be separate from live retained data')
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError('Output directory must be new or empty')
    paths = {name: root / 'data' / name for name in (FUNDAMENTALS, DEBT_LEDGER, COMMITMENTS, HISTORY, REVIEW)}
    hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in paths.items()}
    original = _read(paths[FUNDAMENTALS])
    ledger = _read(paths[DEBT_LEDGER])
    history = _read(paths[HISTORY])
    if history['Date'].duplicated().any():
        raise ValueError('Duplicate historical score date')
    facts, errors = {}, {}
    if live:
        with tempfile.TemporaryDirectory(prefix='borrower-sec-') as tmp:
            client = SecClient(sec_user_agent(), Path(tmp))
            for ticker, cik in BORROWER_STRAIN_CIKS.items():
                try:
                    payload = client.json(SEC_COMPANYFACTS.format(cik=cik))
                    if str(payload.get('cik', '')).lstrip('0') != cik.lstrip('0') or not isinstance(payload.get('facts', {}).get('us-gaap'), dict):
                        raise ValueError('SEC Companyfacts identity or schema mismatch')
                    facts[ticker] = payload
                    print(f'SEC {ticker}: received Companyfacts', flush=True)
                except Exception as exc:
                    errors[ticker] = type(exc).__name__
                    print(f'SEC {ticker}: {type(exc).__name__}', flush=True)
    repaired, evidence = repair_balances(original, ledger, facts)
    # Rebuild only the existing historical score dates, not today's snapshots.
    observations = [(pd.Timestamp(row.Date), row['Observation Frequency']) for _, row in history.iterrows()]
    rebuilt = build_history(repaired.replace('', np.nan), pd.read_csv(paths[COMMITMENTS]), observations)
    if any(hashlib.sha256(path.read_bytes()).hexdigest() != hashes[name] for name, path in paths.items()):
        raise RuntimeError('Input changed during repair; rerun against stable local files')
    out.mkdir(parents=True, exist_ok=True)
    (out / 'data').mkdir()
    repaired.to_csv(out / 'data' / FUNDAMENTALS, index=False)
    rebuilt.to_csv(out / 'data' / HISTORY, index=False)
    rebuilt.to_csv(out / 'data' / REVIEW, index=False)
    evidence.to_csv(out / 'reconciliation.csv', index=False)
    def count(frame, field):
        return int(pd.to_numeric(frame[field], errors='coerce').notna().sum())
    summary = {'mode': 'live' if live else 'retained only', 'source_sha256': hashes,
               'rows': len(original), 'amended_rows': len(evidence),
               'historical_score_dates': len(rebuilt), 'SEC_success': sorted(facts), 'SEC_errors': errors,
               'balance_coverage': {field: {'before': count(original, field), 'after': count(repaired, field)}
                                    for field in ('Total Debt', 'Cash', 'Net Debt')},
               'historical_scores_available': int(rebuilt['Borrower Strain'].notna().sum())}
    (out / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(summary, indent=2))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Fetch SEC Companyfacts with your existing SEC_USER_AGENT')
    parser.add_argument('--output-dir', required=True, type=Path, help='New staging directory; source tables are never overwritten')
    args = parser.parse_args()
    summary = stage(ROOT, args.output_dir, live=args.live)
    return int(bool(summary['SEC_errors']))


if __name__ == '__main__':
    raise SystemExit(main())
