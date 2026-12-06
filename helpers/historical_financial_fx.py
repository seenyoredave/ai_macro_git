"""Offline parallel FX reconstruction; never edits or feeds the active archive.

Publication dates are dated issuer announcements, not Yahoo update timestamps.
Matched cached statement values are retrospective proxies, not original vintages.
"""
from __future__ import annotations
import argparse
import json
import math
import sys
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
FIELDS = ('Revenue','CapEx','Operating Income','Operating Cash Flow','Free Cash Flow','Net Income','EBITDA','Total Debt','Cash','Net Debt','Forward Revenue','Forward EBIT')
LABELS = {'Revenue':('Total Revenue','Operating Revenue'), 'CapEx':('Capital Expenditure',), 'Operating Income':('Operating Income',), 'Operating Cash Flow':('Operating Cash Flow',), 'Free Cash Flow':('Free Cash Flow',), 'Net Income':('Net Income',), 'EBITDA':('EBITDA',), 'Total Debt':('Total Debt',), 'Cash':('Cash Cash Equivalents And Short Term Investments','Cash And Cash Equivalents')}
# Statement-cache column dates -> verified publication date and issuer/filing URL.
RELEASES = {
 'FANUY': {'2026-03-31':('2026-04-24','https://www.fanuc.co.jp/en/ir/announce/pdf/2026/financialresult202603_e.pdf')},
 'OMRNY': {'2026-03-31':('2026-05-13','https://www.omron.com/global/en/assets/file/ir/irlib/20260513_financial_results.pdf')},
 'TSM': {'2025-12-31':('2026-01-15','https://investor.tsmc.com/english/quarterly-results/2025/q4'), '2026-06-30':('2026-07-16','https://investor.tsmc.com/english/quarterly-results/2026/q2'), '2026-09-30':('2026-10-15','https://investor.tsmc.com/english/quarterly-results/2026/q3')},
 'BABA': {p:(d,'https://home.alibabagroup.com/en-US/ir-news-filings') for p,d in [('2026-03-31','2026-05-13'),('2026-06-30','2026-08-20'),('2026-09-30','2026-11-19')]},
 'HSAI': {'2025-12-31':('2026-03-24','https://investor.hesaitech.com/news-releases/news-release-details/hesai-group-reports-fourth-quarter-and-full-year-2025-unaudited'), '2026-06-30':('2026-08-18','https://investor.hesaitech.com/news-releases/news-release-details/hesai-group-reports-second-quarter-2026-unaudited-financial'), '2026-09-30':('2026-11-10','https://investor.hesaitech.com/news-releases/news-release-details/hesai-group-reports-third-quarter-2026-unaudited-financial')},
 'ASML': {'2025-12-31':('2026-01-28','https://investor.asml.com/news-releases/news-release-details/q4-2025-financial-results'), '2026-06-30':('2026-07-15','https://www.investor.asml.com/news-releases/news-release-details/q2-2026-financial-results'), '2026-09-30':('2026-10-14','https://www.investor.asml.com/news-releases/news-release-details/asml-reports-eu11.7-billion-total-net-sales-and-eu5.0-billion-net-income-q3-2026')},
 'SAP': {'2025-12-31':('2026-01-29','https://news.sap.com/2026/01/sap-announces-q4-and-fy-2025-results/'), '2026-06-30':('2026-07-23','https://news.sap.com/2026/07/sap-announces-q2-and-half-year-2026-results/'), '2026-09-30':('2026-10-21','https://news.sap.com/2026/10/sap-announces-q3-2026-results/')},
 'ATS': {'2026-03-31':('2026-05-28','https://investors.atsautomation.com/financials/quarterly-results/default.aspx'), '2026-06-30':('2026-08-06','https://www.sec.gov/Archives/edgar/data/1394832/000139483226000023/ats-pressreleasexfy27q1.htm'), '2026-09-30':('2026-11-04','https://www.sec.gov/Archives/edgar/data/1394832/000139483226000028/ats-pressreleasexfy27q2.htm')},
 'SPOT': {'2025-12-31':('2026-02-10','https://investors.spotify.com/news/'), '2026-06-30':('2026-08-04','https://newsroom.spotify.com/2026-08-04/spotify-q2-2026-earnings/'), '2026-09-30':('2026-10-22','https://www.sec.gov/Archives/edgar/data/1639920/000114036126040435/ef20084028_6k.htm')},
}
# Official H.10 observations before the retained June-November history begins.
# Values in each series' native quotation convention, not all USD-per-unit.
EARLY = {'JPY':{'2026-04-24':159.35,'2026-05-13':157.84},'TWD':{'2026-01-15':31.57},'CNY':{'2026-05-13':6.7908,'2026-03-24':6.8918},'EUR':{'2026-01-28':1.1941,'2026-01-29':1.1943,'2026-02-10':1.1898},'CAD':{'2026-05-28':1.3798}}
H10 = {c:'https://www.federalreserve.gov/releases/h10/hist/dat00_'+s+'.htm' for c,s in {'JPY':'ja','TWD':'ta','CNY':'ch','EUR':'eu','CAD':'ca'}.items()}
PRIMARY = {'FANUY':{'Revenue':857831e6,'CapEx':21181e6,'Operating Income':183763e6,'Operating Cash Flow':250896e6,'Net Income':166543e6},'OMRNY':{'Revenue':767351e6,'CapEx':53105e6}}

def number(value):
    try:
        value=float(value)
        return value if math.isfinite(value) else None
    except (TypeError,ValueError,OverflowError):return None

def day(value):
    try:
        d=pd.Timestamp(value)
        return None if pd.isna(d) else d.date().isoformat()
    except (TypeError,ValueError,OverflowError):return None

def statement_candidates(cache):
    out={ticker:{} for ticker in RELEASES}
    for ticker, by in out.items():
        for kind, entry in cache.get('tickers',{}).get(ticker,{}).items():
            if not entry.get('frame'):continue
            frame=json.loads(entry['frame']); dates=[day(x) for x in frame['columns']]
            for field,names in LABELS.items():
                row_index=next((i for i,label in enumerate(frame['index']) if label in names),None)
                if row_index is None:continue
                row=frame['data'][row_index]
                for i,date in enumerate(dates):
                    if date is None:continue
                    value=number(row[i]); basis=kind
                    if kind.startswith('quarterly') and 'balance' not in kind:
                        ds=dates[i:i+4]; vs=[number(x) for x in row[i:i+4]]
                        if len(ds)!=4 or None in ds or None in vs:continue
                        # This checks the duration of the four-quarter flow, not observation freshness.
                        gaps=[(pd.Timestamp(a)-pd.Timestamp(b)).days for a,b in zip(ds,ds[1:])]
                        if not all(75<=g<=105 for g in gaps):continue
                        value=sum(vs);basis=kind+'_trailing_four_quarters'
                    if value is None:continue
                    if field=='CapEx':value=abs(value)
                    by.setdefault(field,[]).append((date,value,basis))
        for field,value in PRIMARY.get(ticker,{}).items():
            by.setdefault(field,[]).append(('2026-03-31',value,'issuer_report_amount_match'))
    return out

def match_publication(candidates,ticker,field,value,quote,archive):
    if quote is None or archive is None or quote>archive:return None
    found=[]
    for period,amount,basis in candidates.get(ticker,{}).get(field,[]):
        # Exact native or known IEEE float32 representation; no relative-value tolerance.
        if period<=quote and (value==amount or value==float(np.float32(amount))):found.append((period,basis))
    periods={p for p,_ in found}
    if len(periods)!=1:return None
    period=periods.pop(); release=RELEASES[ticker].get(period)
    if not release or release[0]>quote or release[0]>archive:return None
    basis='issuer_report_amount_match' if any(b=='issuer_report_amount_match' for _,b in found) else 'retrospective_statement_period_proxy'
    return period,release[0],release[1],basis

def publication_rate(currency, date, rates, fx):
    series,invert=fx.FX_SERIES[currency]
    value=number(EARLY.get(currency,{}).get(date))
    if value is None and series in rates:
        ts=pd.Timestamp(date)
        if ts in rates.index:value=number(rates.at[ts,series])
    return (1/value if invert else value) if value is not None and value>0 else None

def known_usd(fx,ticker,field,value,date):
    return (fx._LEGACY_USD_VALUES.get(ticker,{}).get(field)==value or
            date=='2026-06-15' and fx._JUNE15_USD_VALUES.get(ticker,{}).get(field)==value)

def derive(row):
    debt,cash,net,cap,ebit=[number(row.get(f)) for f in ('Total Debt','Cash','Net Debt','Market Cap','Forward EBIT')]
    if debt is not None and cash is not None:net=debt-cash;row['Net Debt']=net
    if cap is not None and net is not None:
        ev=cap+net;row['Enterprise Value']=ev
        row['Forward EV/EBIT']=ev/ebit if ev>0 and ebit is not None and abs(ebit)>1e-9 else np.nan
    return row

def compare(frame,cache,fx):
    """Return paired rows, provenance and daily paired sums, without writing anything."""
    raw=frame.reset_index(drop=True).copy()
    base=fx.normalize_legacy_amounts(raw,extended_history=False)
    extended=fx.normalize_legacy_amounts(raw,extended_history=True)
    cand=extended.copy(); rates=fx._retained_fx_rates(); candidates=statement_candidates(cache)
    provenance=[]; daily={}; selected=0;changed={}
    for i,row in raw.iterrows():
        ticker=row.get('Ticker'); currency=fx.LEGACY_CURRENCIES.get(ticker)
        status=row.get('Financial Currency Status')
        if currency is None or (pd.notna(status) and str(status).strip()):continue
        archive=day(row.get('Date')); quote=day(row.get('Market Data Date'));selected+=1
        before=extended.loc[i].to_dict(); after=before.copy()
        for field in LABELS:
            value=number(row.get(field))
            if value is None or number(before.get(field)) is None or known_usd(fx,ticker,field,value,archive):continue
            if archive=='2026-06-15' and field in fx._JUNE15_UNVERIFIED.get(ticker,set()):continue
            matched=match_publication(candidates,ticker,field,value,quote,archive)
            if not matched:continue
            period,pub,url,basis=matched;rate=publication_rate(currency,pub,rates,fx)
            if rate is None:continue
            new=value*rate; after[field]=new
            provenance.append({'row':i,'ticker':ticker,'archive_date':archive,'market_date':quote,'field':field,'native_amount':value,'currency':currency,'matched_cache_period_end':period,'period_date_basis':'calendar_label_proxy' if ticker=='ATS' and period in {'2026-06-30','2026-09-30'} else 'matched_period_end','publication_date':pub,'publication_source':url,'basis':basis,'fx_observation_date':pub,'fx_source':H10[currency],'usd_per_native_unit':rate,'quote_date_usd':number(before[field]),'publication_date_usd':new})
            if abs(new-before[field])>0.00001:changed[field]=changed.get(field,0)+1
        derive(after)
        for field in ('Net Debt','Enterprise Value','Forward EV/EBIT',*LABELS):
            if field in cand and field in after:cand.at[i,field]=after[field]
        sums=daily.setdefault(archive,{})
        for field in ('Revenue','CapEx','Enterprise Value','Forward EBIT'):
            a,b=number(before.get(field)),number(after.get(field))
            if a is not None and b is not None:
                for key,v in [('quote_date',a),('publication_date',b)]:sums[key+' '+field]=sums.get(key+' '+field,0)+v
    count={'legacy_rows':selected,'matched_fields':len(provenance),'changed_fields':changed,'cutoff_recovered':0,'cutoff_lost':0,'cutoff_changed':0}
    for f in FIELDS:
        if f not in base:continue
        a=pd.to_numeric(base[f],errors='coerce');b=pd.to_numeric(extended[f],errors='coerce')
        count['cutoff_recovered']+=int((a.isna()&b.notna()).sum());count['cutoff_lost']+=int((a.notna()&b.isna()).sum());count['cutoff_changed']+=int((a.notna()&b.notna()&((a-b).abs()>1e-6)).sum())
    daily=pd.DataFrame.from_dict(daily,orient='index').sort_index().rename_axis('Date').reset_index()
    return {'baseline':base,'extended':extended,'candidate':cand,'provenance':pd.DataFrame(provenance),'daily':daily,'counts':count}

def main():
    sys.path.insert(0,str(ROOT))
    from helpers.streamlit_runtime_stub import install_streamlit_stub
    install_streamlit_stub()
    from loaders import market_currency as fx
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='Optional new directory outside the repository for comparison CSVs.')
    parser.add_argument('--verified-disclosures', action='store_true',
                        help='Compare using figures tied to dated issuer disclosures.')
    args = parser.parse_args()
    dest = args.output.expanduser().resolve() if args.output else None
    if dest and (dest == ROOT or ROOT in dest.parents):
        parser.error('Comparison output must be outside the repository.')
    raw=pd.read_csv(ROOT/'archive/yf_history.csv',low_memory=False)
    if args.verified_disclosures:
        from helpers.disclosure_fx import replay
        result = replay(raw, fx)
        matches = result['matches']
        print(f"{len(matches):,} archived amounts matched to "
              f"{len(matches[['ticker', 'field', 'period_end']].drop_duplicates()):,} disclosed figures.")
        if dest:
            dest.mkdir(parents=True, exist_ok=False)
            matches.to_csv(dest / 'disclosure_matches.csv', index=False)
            result['valuations'].to_csv(dest / 'valuation_matches.csv', index=False)
            result['daily'].to_csv(dest / 'daily_comparison.csv')
        return
    cache=json.loads((ROOT/'data/yahoo_statement_state.json').read_text())
    result=compare(raw,cache,fx); print(json.dumps(result['counts'],indent=2));print(result['daily'].tail(1).to_string(index=False))
    if dest:
        dest.mkdir(parents=True,exist_ok=False)
        result['provenance'].to_csv(dest/'field_comparison.csv',index=False);result['daily'].to_csv(dest/'daily_paired_sums.csv',index=False)
    if result['counts']['cutoff_lost']:raise SystemExit('Unexpected loss under extended FX history.')

if __name__=='__main__':main()
