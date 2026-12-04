"""Replay publisher responses from an existing AI Macro source-capture ZIP.

Usage: python helpers/source_capture_replay_test.py /path/to/capture.zip
No network traffic, Git operations, production data writes, or OpenAI calls.
The expected numbers below are assertions for the December 4, 2026 capture;
production loaders never import this module or use these values.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from zipfile import ZipFile

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXPECTED_BDC = {
    ('ARCC', '2026-06-30'): (29675.0, 2.4),
    ('ARCC', '2026-09-30'): (29478.0, 2.4),
    ('OBDC', '2026-06-30'): (15113.516, 2.8),
    ('OBDC', '2026-09-30'): (15233.771, 2.9),
    ('FSK', '2026-06-30'): (12605.0, 7.1),
    ('FSK', '2026-09-30'): (12423.0, 6.4),
    ('GBDC', '2026-06-30'): (8377.113, 2.9),
    ('GBDC', '2026-09-30'): (8052.958, 3.3),
    ('CION', '2026-06-30'): (1930.556, 4.41),
    ('CION', '2026-09-30'): (1638.824, 4.85),
}
EXPECTED_PE = {2024: (8.1, 15.8, 15.0, 7.9), 2025: (8.7, 11.7, 14.9, 6.8)}
PE_KEYS = ('pe_1y_net_pct', 'pe_5y_annualized_net_pct', 'sp500_5y_mpme_pct', 'russell2000_5y_mpme_pct')

class Replay:
    def __init__(self, archive):
        self.archive = archive
        self.index = json.loads(archive.read('capture_index.json'))
        self.urls = {}
        self.calls = []
        for d in self.index['documents']:
            if not d.get('ok'):
                raise AssertionError(f"Incomplete capture: {d}")
            body = archive.read(d['path'])
            assert len(body) == d['bytes'] and hashlib.sha256(body).hexdigest() == d['sha256'], d['path']
            if d.get('url'):
                self.urls[d['url']] = d

    def get(self, url, **kwargs):
        if url not in self.urls:
            raise AssertionError(f'Uncaptured request: {url}')
        self.calls.append(url)
        doc = self.urls[url]
        response = requests.Response()
        response.status_code = doc['status']
        response.url = doc['final_url']
        response.headers['Content-Type'] = doc['content_type']
        response._content = self.archive.read(doc['path'])
        return response

    def urlopen(self, request, **kwargs):
        response = self.get(request.full_url)
        response.raise_for_status()
        result = io.BytesIO(response.content)
        result.headers = response.headers
        result.geturl = lambda: response.url
        return result

    def cik_map(self):
        return {d['path'].split('/')[1]: int(d['url'].rsplit('CIK', 1)[1].split('.')[0])
                for d in self.index['documents'] if d['path'].endswith('/submissions.json')}


def check_bdc(replay, directory):
    from loaders import bdc_filings_loader as b
    original = pd.read_csv(io.BytesIO(replay.archive.read('local/data/private_credit_bdc_history.csv')))
    # Reproduce the original six-month-stale local history for ALL five issuers;
    # previously acquired rows are separately checked against the fresh replay.
    baseline = original.loc[original['Date'] <= '2026-03-31'].reset_index(drop=True)
    assert len(baseline) == 10
    target = directory / 'bdc.csv'
    baseline.to_csv(target, index=False)
    with patch.dict(os.environ, {'AI_MACRO_MODE': 'developer'}), \
         patch.object(b.requests, 'get', side_effect=replay.get), \
         patch.object(b, 'load_ticker_cik_map', side_effect=replay.cik_map), \
         patch.object(b.time, 'sleep'):
        result = b.refresh_bdc_filings(force_refresh=True, allow_live=True, path=target)
        assert not result['errors'], result
        assert set(result['updated_periods']) == {f'{t}:{d}' for t,d in EXPECTED_BDC}, result
        persisted = pd.read_csv(target)
        assert len(persisted) == 20
        pd.testing.assert_frame_equal(persisted.loc[persisted['Date'] <= '2026-03-31'].reset_index(drop=True)[baseline.columns], baseline, check_dtype=False)
        for _, row in persisted.loc[persisted['Date'] > '2026-03-31'].iterrows():
            key = row['Ticker'], row['Date']
            expected = EXPECTED_BDC[key]
            assert abs(row['Portfolio Cost ($mm)'] - expected[0]) < 1e-8 and abs(row['Nonaccrual at Cost (%)'] - expected[1]) < 1e-8, row
            assert row['Source URL'] in replay.urls and row['Portfolio Cost Source URL'] in replay.urls
            print('PASS BDC', *key, *expected)
        prior = original.loc[original['Date'] > '2026-03-31']
        for _, row in prior.iterrows():
            key = row['Ticker'], row['Date']
            assert abs(row['Portfolio Cost ($mm)'] - EXPECTED_BDC[key][0]) < 1e-8
            assert abs(row['Nonaccrual at Cost (%)'] - EXPECTED_BDC[key][1]) < 1e-8
        before = target.read_bytes()
        rerun = b.refresh_bdc_filings(force_refresh=True, allow_live=True, path=target)
        assert not rerun['errors'] and not rerun['updated_periods'] and target.read_bytes() == before, rerun
        print('PASS BDC history preserved, ten new periods, repeat refresh unchanged')
        # Run against the actual captured partial history, not just the old base.
        partial = directory / 'partial.csv'
        partial.write_bytes(replay.archive.read('local/data/private_credit_bdc_history.csv'))
        repair = b.refresh_bdc_filings(force_refresh=True, allow_live=True, path=partial)
        assert not repair['errors'] and set(repair['updated_periods']) == {f'{t}:{d}' for t,d in EXPECTED_BDC if t in ('ARCC','FSK')}, repair
        completed = pd.read_csv(partial)
        assert len(completed) == 20
        keys = ['Ticker', 'Date']
        old_rows = original.set_index(keys).sort_index()
        new_rows = completed.set_index(keys).sort_index()
        pd.testing.assert_frame_equal(new_rows.loc[old_rows.index, old_rows.columns], old_rows, check_dtype=False)
        print('PASS BDC exact captured local history: four missing periods repaired')


def check_bdc_structured(replay):
    """Prove production structured paths using the exact captured filings."""
    from loaders import bdc_filings_loader as b
    for (ticker, period), expected in EXPECTED_BDC.items():
        filename = f'{ticker.lower()}-{period.replace("-", "")}.htm'
        doc = next(d for d in replay.index['documents']
                   if d['path'].startswith(f'sec/{ticker}/{period}/')
                   and d['path'].endswith('/'+filename))
        content = replay.archive.read(doc['path'])
        root = b._root(content)
        candidates = b._inline_candidates(root, period)
        assert abs(b._consolidated_inline_cost(candidates) - expected[0]) < 1e-8
        if ticker == 'ARCC':
            assert b._unique(candidates['nonaccrual'], 'ratio') == expected[1]
            with patch.object(b, '_narrative_ratio', side_effect=AssertionError('Prose used for tagged ARCC ratio')), \
                 patch.object(b, '_obdc_table', side_effect=AssertionError('Table used for tagged ARCC ratio')):
                assert b._extract(content, period=period, ticker=ticker) == expected
        # Remove presentation wrappers from the REAL filing's numeric facts;
        # preserve original tag names, contexts, units, scale and decimals.
        # This is a transformation test, not another publisher document.
        from lxml import etree
        import copy
        stripped = etree.Element('html')
        body = etree.SubElement(stripped, 'body')
        for node in root.iter():
            if b._local(node.tag) in {'context', 'unit', 'nonfraction'}:
                body.append(copy.deepcopy(node))
        flat = b._inline_candidates(stripped, period)
        original = b._consolidated_inline_cost(candidates)
        transformed = b._consolidated_inline_cost(flat)
        # A changed presentation can change which duplicate displays more
        # precision, but the selected value must be a reported structured fact
        # within the overlapping accuracy of the same consolidated amount.
        assert transformed in flat['cost'] or abs(transformed-original) < 1e-8
        if len(set(flat['cost'])) == 1:
            assert abs(transformed-original) < 1e-8
        else:
            assert abs(transformed-original) <= .5
        if ticker == 'ARCC':
            assert b._unique(flat['nonaccrual'], 'ratio') == expected[1]
        print('PASS BDC structured facts, no presentation cost parser', ticker, period, original, transformed)


def check_pe(replay, directory):
    from loaders import pe_us_returns_retained as p
    from analytics.pe_us_conditions import validated_return_rows
    with patch.object(p, 'urlopen', side_effect=replay.urlopen):
        result = p.refresh(out_dir=directory, current_year=2026, current_month=12)
        assert result['status'] == 'updated' and result['rows'] == 2, result
        rows = validated_return_rows(directory/p.NAME)
        for row in rows:
            assert tuple(row[k] for k in PE_KEYS) == EXPECTED_PE[row['year']], row
            print('PASS Cambridge original PDF', row['year'], *(row[k] for k in PE_KEYS))
        # Also test the exact layout extraction produced by the owner's pypdf.
        for year in EXPECTED_PE:
            pages = json.loads(replay.archive.read(f'cambridge/{year}_layout_extraction.json'))
            # Only cover + Figure 1 page, matching production extractor behavior.
            figures = [x['text'] for x in pages if p.FIGURE_HEADING.search(x['text'])]
            assert len(figures) == 1
            figure = figures[0]
            text = figure if figure == pages[0]['text'] else pages[0]['text']+'\n\f\n'+figure
            row = p.parse_report(text, year=year, source_url=p.PDF_URLS[year])
            assert tuple(row[k] for k in PE_KEYS) == EXPECTED_PE[year]
            print('PASS Cambridge owner-runtime extraction', year)
        before = (directory/p.NAME).read_bytes()
        assert p.refresh(out_dir=directory, current_year=2026, current_month=12)['status'] == 'unchanged'
        assert (directory/p.NAME).read_bytes() == before
        # Historical discrepancies must not be silently overwritten.
        changed = dict(rows[0]); changed['pe_1y_net_pct'] += .1
        (directory/p.NAME).write_bytes(p._csv_bytes([changed, rows[1]]))
        protected = (directory/p.NAME).read_bytes()
        failure = p.refresh(out_dir=directory, current_year=2026, current_month=12)
        assert failure['status'] == 'retained_on_failure' and 'revision' in failure['error'].lower(), failure
        assert (directory/p.NAME).read_bytes() == protected
        print('PASS Cambridge idempotency and revision protection')


def check_btos(replay):
    from loaders import adoption_loader as a
    national = a.parse_btos_national_workbook(replay.get(a.BTOS_NATIONAL_URL).content)
    sector = a.parse_btos_sector_workbook(replay.get(a.BTOS_SECTOR_URL).content)
    assert len(national) == 27 and len(sector) == 20
    last = national.iloc[-1]
    assert str(last['Date'].date()) == '2026-12-03'
    assert (last['Current AI Use'], last['Expected AI Use'], last['Current AI Use SE'], last['Expected AI Use SE']) == (24.6,28.3,.32,.4)
    assert sector['Observation Date'].nunique() == 1 and sector['Observation Date'].iloc[0] == last['Date']
    retained = pd.read_csv(io.BytesIO(replay.archive.read('local/data/adoption_national_history.csv')))
    merged,revisions = a._merge_national_history(retained,national)
    assert len(merged) == len(retained) and not revisions, revisions
    retained_sector = pd.read_csv(io.BytesIO(replay.archive.read('local/data/adoption_sector_snapshot.csv')))
    retained_sector['Sector Code'] = retained_sector['Sector Code'].astype(str)
    columns = ['Current AI Use', 'Expected AI Use', 'Current AI Use SE', 'Expected AI Use SE']
    pd.testing.assert_frame_equal(sector.set_index('Sector Code')[columns].sort_index(),
                                  retained_sector.set_index('Sector Code')[columns].sort_index(), check_dtype=False)
    print('PASS BTOS 27 national releases and 20 sectors, retained data agrees with actual workbooks')


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    with ZipFile(sys.argv[1]) as archive, tempfile.TemporaryDirectory() as tmp:
        replay = Replay(archive)
        directory = Path(tmp)
        check_bdc(replay,directory)
        check_bdc_structured(replay)
        check_pe(replay,directory)
        check_btos(replay)
        print(f'PASS all source-capture replay checks; {len(replay.calls)} recorded source responses used')

if __name__ == '__main__':
    main()
