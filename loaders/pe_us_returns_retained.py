"""Source-validated, automation-only U.S. PE five-year net investment returns.

Cambridge's pooled horizon IRR is not a distribution yield, cumulative ROI,
or a time-weighted stock index return. Public comparisons are publisher mPME.
"""
from __future__ import annotations

from datetime import date
from io import BytesIO, StringIO
from pathlib import Path
import csv
import logging
import os
import re
from threading import get_ident
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

from helpers.atomic_io import atomic_write_bundle
from config.deployment import repository_writes_enabled

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = ROOT / 'data' / 'private_capital'
NAME = 'us_pe_returns_annual.csv'
PDF_URLS = {
    2024: 'https://www.cambridgeassociates.com/wp-content/uploads/2025/07/2025-07-US-PE-VC-Benchmark-Commentary-CY-2024-PUBLIC.pdf',
    2025: 'https://www.cambridgeassociates.com/wp-content/uploads/2026/07/2026-07-US-PE-VC-Benchmark-Commentary-CY2025-Data-PUBLIC.pdf',
}
FIELDS = ('year', 'period_end', 'pe_5y_annualized_net_pct', 'pe_1y_net_pct',
          'sp500_5y_mpme_pct', 'russell2000_5y_mpme_pct', 'source_url', 'population')
HOSTS = {'cambridgeassociates.com', 'www.cambridgeassociates.com'}
POPULATION = 'Cambridge U.S. Private Equity Index: buyout and growth-equity pooled horizon net IRR'
FIGURE_HEADING = re.compile(r'\bFigure\s*1\s+US\s+private\s+equity\s+and\s+venture\s+capital\s+index\s+returns\b', re.I)


class ReturnSourceRejected(ValueError):
    pass


def _allowed(url: str) -> bool:
    p = urlparse(url)
    return p.scheme == 'https' and p.hostname in HOSTS and not p.username and not p.password


def _fetch(url: str, *, pdf: bool) -> bytes:
    if not _allowed(url):
        raise ReturnSourceRejected('Unapproved return data URL')
    req = Request(url, headers={'User-Agent': 'AI Macro public PE research/1.0',
                                'Accept': 'application/pdf' if pdf else 'text/html'})
    with urlopen(req, timeout=30) as response:
        if not _allowed(response.geturl()):
            raise ReturnSourceRejected('Return data redirected off publisher')
        ctype = response.headers.get('Content-Type', '').lower()
        if ('pdf' if pdf else 'html') not in ctype:
            raise ReturnSourceRejected('Unexpected published report format')
        body = response.read(7_000_001)
    if len(body) > 7_000_000 or len(body) < 500:
        raise ReturnSourceRejected('Unexpected published report size')
    if pdf and not body.startswith(b'%PDF'):
        raise ReturnSourceRejected('Missing PDF signature')
    return body


def _pdf_url(year: int) -> str:
    if year in PDF_URLS:
        return PDF_URLS[year]
    # Discover later annual publications from the publisher, not a speculative PDF path.
    from bs4 import BeautifulSoup
    landing = f'https://www.cambridgeassociates.com/insight/us-pe-vc-benchmark-commentary-calendar-year-{year}/'
    page = _fetch(landing, pdf=False).decode('utf-8-sig')
    links = []
    for anchor in BeautifulSoup(page, 'html.parser').select('a[href]'):
        candidate = urljoin(landing, anchor.get('href', ''))
        if (_allowed(candidate) and urlparse(candidate).path.lower().endswith('.pdf')
            and re.search(rf'(?:cy[-_]?{year}|calendar[-_]?year[-_]?{year})', candidate, re.I)):
            links.append(candidate)
    unique = list(dict.fromkeys(links))
    if len(unique) != 1:
        raise ReturnSourceRejected('Annual return PDF not unambiguously discoverable')
    return unique[0]


def extract_first_page(pdf: bytes, *, layout_warnings: list[dict] | None = None) -> str:
    """Read the report cover and locate the actual Figure 1 page.

    The 2024 PDF has the table on page 2; 2025 has it on page 1. Keep the
    existing function name for callers, but never assume a fixed page index.
    """
    from pypdf import PdfReader
    reader = PdfReader(BytesIO(pdf), strict=True)
    if not reader.pages or len(reader.pages) > 30:
        raise ReturnSourceRejected('Unexpected Cambridge report length')
    cover = None
    figure_pages = []
    logger = logging.getLogger('pypdf._text_extraction._layout_mode._fixed_width_page')
    thread_id = get_ident()
    for page_index, page in enumerate(reader.pages):
        # Rotated text is excluded by pypdf's existing layout-mode default.
        # Keep the notice and its page in the acquisition report, not stdout.
        def record_layout_warning(record):
            if (layout_warnings is not None and record.thread == thread_id
                    and record.getMessage() == 'Rotated text discovered. Output will be incomplete.'):
                layout_warnings.append({'page': page_index + 1, 'message': record.getMessage()})
                return False
            return True
        if layout_warnings is not None:
            logger.addFilter(record_layout_warning)
        try:
            text = page.extract_text(extraction_mode='layout') or ''
        finally:
            if layout_warnings is not None:
                logger.removeFilter(record_layout_warning)
        text = re.sub(r'[\u00a0\u200b]', ' ', text)
        if page_index == 0:
            cover = text
        if FIGURE_HEADING.search(text):
            figure_pages.append((page_index, text))
    if len(figure_pages) != 1:
        raise ReturnSourceRejected('Figure 1 missing or ambiguous across report pages')
    page_index, figure = figure_pages[0]
    return figure if page_index == 0 else f'{cover}\n\f\n{figure}'


def parse_report(text: str, *, year: int, source_url: str) -> dict:
    """Parse only the verified Figure 1 PE cluster, with all eight horizons."""
    if not _allowed(source_url) or not source_url.lower().split('?')[0].endswith('.pdf'):
        raise ReturnSourceRejected('Unapproved PDF provenance')
    flat = re.sub(r'[\u00a0\u200b]', ' ', text)
    if not re.search(r'US\s+(?:Private Equity\s*(?:&|and)\s*Venture|PE\s*/\s*VC\s+Benchmark Commentary)', flat, re.I):
        raise ReturnSourceRejected('Not a US PE/VC commentary')
    if not re.search(rf'Calendar\s+Year\s*(?:[■▪•·|]\s*)?{year}\b', flat, re.I):
        raise ReturnSourceRejected('Wrong calendar-year report')
    headings = list(FIGURE_HEADING.finditer(flat))
    if len(headings) != 1:
        raise ReturnSourceRejected('Missing or ambiguous benchmark return table')
    figure = flat[headings[0].end():]
    # Bind the period to the table, not a date mentioned elsewhere in the prose.
    period = re.match(r'\s*Periods?\s+Ended\s+December\s+31,?\s*(\d{4})\b', figure, re.I)
    if not period or int(period[1]) != year:
        raise ReturnSourceRejected('Wrong Figure 1 end date')
    header = re.search(r'\bIndex\s+6\s*Mo\s+1\s*Yr\s+3\s*Yr\s+5\s*Yr\s+10\s*Yr\s+15\s*Yr\s+20\s*Yr\s+25\s*Yr\b', figure[period.end():], re.I)
    if not header:
        raise ReturnSourceRejected('Horizon column order changed')
    table = figure[period.end() + header.end():]
    # Keep each layout-extracted table row independent. A sidebar on the
    # same line is allowed; whitespace must never span adjacent rows.
    names = {
        'pe': r'CA[ \t]+US[ \t]+Private[ \t]+Equity[ \t]*\*?',
        'russell': r'Russell[ \t]+2000[ \t]*®?[ \t]*mPME',
        'sp500': r'S[ \t]*&[ \t]*P[ \t]*500[ \t]*mPME',
        'vc': r'CA[ \t]+US[ \t]+Venture[ \t]+Capital',
    }
    number = r'[-+−]?\d+(?:\.\d+)?'
    row_patterns = {key: re.compile(
        rf'(?:^[ \t]*|[ \t]{{2,}}){label}[ \t]+((?:{number}[ \t]+){{7}}{number})[ \t]*$', re.I)
        for key, label in names.items()}
    result = {}
    observed_order = []
    vc_found = False
    for line in table.splitlines():
        for key, pattern in row_patterns.items():
            found = pattern.search(line)
            if not found:
                continue
            if key == 'vc':
                vc_found = True
                break
            if key in result:
                raise ReturnSourceRejected(f'Figure 1 duplicate {key} return row')
            nums = [float(x.replace('−', '-')) for x in re.findall(number, found[1])]
            if len(nums) != 8 or any(abs(x) > 150 for x in nums):
                raise ReturnSourceRejected('Implausible annualized return')
            result[key] = (nums[1], nums[3])
            observed_order.append(key)
        if vc_found:
            break
    if not vc_found:
        raise ReturnSourceRejected('Figure 1 missing venture-capital cluster boundary')
    if observed_order != ['pe', 'russell', 'sp500']:
        raise ReturnSourceRejected(f'Figure 1 missing, duplicate or misordered PE rows: {observed_order}')
    return {'year': year, 'period_end': f'{year}-12-31',
            'pe_5y_annualized_net_pct': result['pe'][1],
            'pe_1y_net_pct': result['pe'][0],
            'sp500_5y_mpme_pct': result['sp500'][1],
            'russell2000_5y_mpme_pct': result['russell'][1],
            'source_url': source_url, 'population': POPULATION}


def _csv_bytes(rows: list[dict]) -> bytes:
    writer_buffer = StringIO()
    writer = csv.DictWriter(writer_buffer, FIELDS, lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    return writer_buffer.getvalue().encode('utf-8')


def refresh(*, out_dir: Path = PRODUCTION, current_year: int | None = None,
            current_month: int | None = None) -> dict:
    if out_dir.resolve() == PRODUCTION.resolve() and not repository_writes_enabled():
        raise PermissionError('PE return publication requires authorized automation mode')
    today = date.today()
    now = current_year or today.year
    month = current_month or today.month
    latest = now - (1 if month >= 8 else 2)
    dest = out_dir / NAME
    layout_warnings = []
    try:
        from analytics.pe_us_conditions import validated_return_rows
        existing = validated_return_rows(dest)
        rows = {r['year']: r for r in existing}
        for year in range(max(2024, latest-1), latest+1):
            pdf_url = _pdf_url(year)
            payload = _fetch(pdf_url, pdf=True)
            page_warnings = []
            try:
                text = extract_first_page(payload, layout_warnings=page_warnings)
            finally:
                layout_warnings.extend({'year': year, **item} for item in page_warnings)
            observation = parse_report(text, year=year, source_url=pdf_url)
            previous = rows.get(year)
            if previous:
                for field in FIELDS[2:6]:
                    if abs(float(previous[field])-float(observation[field])) > 0.00001:
                        raise ReturnSourceRejected(f'Historical benchmark revision requires review: {year}, {field}')
            rows[year] = observation
        if latest not in rows:
            raise ReturnSourceRejected('Most recent completed period missing')
        output = _csv_bytes([rows[year] for year in sorted(rows)])
        changed = not dest.exists() or dest.read_bytes() != output
        if changed:
            out_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_bundle({dest: output}, transaction_key=dest)
        result = {'source': 'cambridge_return', 'status': 'updated' if changed else 'unchanged',
                  'latest_year': latest, 'rows': len(rows), 'file': str(dest)}
    except Exception as exc:
        result = {'source': 'cambridge_return',
                  'status': 'retained_on_failure' if dest.exists() else 'unavailable',
                  'error': f'{type(exc).__name__}: {exc}', 'file': str(dest)}
    if layout_warnings:
        result["pdf_layout_warnings"] = layout_warnings
    return result
