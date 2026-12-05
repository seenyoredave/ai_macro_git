"""Parallel historical FX sensitivity and provider diagnostics; no production writes.
Output only to the explicitly supplied external audit directory.
"""
from __future__ import annotations
import argparse, json, math, shutil, sys, traceback
from pathlib import Path
from datetime import date
import numpy as np
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from helpers.streamlit_runtime_stub import install_streamlit_stub
install_streamlit_stub()
from loaders import market_currency as fx, edgar_facts as ef, edgar_archive as ea
from loaders.edgar_client import fetch_company_facts, load_ticker_cik_map, resolve_issuer_cik
from loaders.edgar_observations import reconcile_edgar_payload, number, day, provenance
from loaders.acquisition_scope import acquisition_scope


def json_safe(value):
    if isinstance(value,dict): return {str(k):json_safe(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)): return [json_safe(v) for v in value]
    if isinstance(value,(pd.Timestamp,date)): return value.isoformat()
    if value is pd.NA or value is pd.NaT: return None
    if isinstance(value,(np.integer,np.floating)): value=value.item()
    if isinstance(value,float) and not math.isfinite(value): return None
    return value


def write_json(path,data):
    path.write_text(json.dumps(json_safe(data),indent=2,sort_keys=True,allow_nan=False,default=str)+'\n')


def sec_match_index(company_facts):
    """Index explicit standardized native facts, not assumed statement dates.
    Same native amount is only a filing-date proxy for a Yahoo observation.
    Require unique period across eligible matches before using it.
    """
    matches={}
    for taxonomy, revenues, capex in [('us-gaap',ef.US_GAAP_REVENUE_CONCEPTS,ef.US_GAAP_CAPEX_CONCEPTS),('ifrs-full',ef.IFRS_REVENUE_CONCEPTS,ef.IFRS_CAPEX_CONCEPTS)]:
        tf=ef.get_taxonomy_facts(company_facts,taxonomy)
        for metric,concepts in [('Revenue',revenues),('CapEx',capex)]:
            for concept in concepts:
                for unit,rows in ef._all_monetary_unit_facts(tf,concept).items():
                    if unit not in fx.FX_SERIES: continue
                    for fact in rows:
                        value=number(fact.get('val')); period=day(fact.get('end')); filed=day(fact.get('filed'))
                        duration=ef._fact_period_days(fact)
                        if value is None or not period or not filed or filed<period or duration is None or not 300<=duration<=380:
                            continue
                        if metric=='CapEx': value=abs(value)
                        if str(fact.get('form','')).upper() not in ef.ANNUAL_FORMS: continue
                        matches.setdefault((metric,unit,round(value,2)),[]).append((period,filed,concept,str(fact.get('accn') or '')))
    return matches


def matching_filing(index,metric,currency,native,period,asof):
    options=[item for item in index.get((metric,currency,round(native,2)),[]) if item[1]<=asof and (period is None or item[0]==period)]
    if len({item[0] for item in options})!=1: return None
    return min(options,key=lambda item:item[1]) if options else None


def historical(out,company_facts):
    raw=pd.read_csv(ROOT/'archive/yf_history.csv',low_memory=False)
    baseline=fx.normalize_legacy_amounts(raw)
    indexes={ticker:sec_match_index(payload) for ticker,payload in company_facts.items()}
    rates={}
    retained=fx._legacy_rates()
    for code,(series,invert) in fx.FX_SERIES.items():
        if series not in retained: continue
        rows=fx._fx_rows(retained[series].rename('Value').reset_index(),'Federal Reserve H.10 retained')
        if invert: rows['value']=1./rows['value']
        rates[code]=rows.sort_values('date')
    # Reuse fresh official full histories only when explicitly doing live audit.
    if company_facts:
        for code in set(fx.LEGACY_CURRENCIES.values()):
            try:
                rows,_=fx._fx_history(code)
                if not rows.empty: rates[code]=rows
            except Exception: pass
    records=[]
    rate_cache={}
    fields=('Revenue','CapEx','Operating Income','Operating Cash Flow','Free Cash Flow','Net Income','EBITDA','Total Debt','Cash','Net Debt','Forward Revenue','Forward EBIT')
    foreign=raw.loc[raw['Ticker'].isin(fx.LEGACY_NON_USD)]
    for i,row in foreign.iterrows():
        normalized=baseline.loc[i]; ticker=row['Ticker']; asof=day(row.get('Date')); quote=day(row.get('Market Data Date'))
        if not asof or not quote or quote>asof: continue
        entries=fx._read_fx_provenance(row)
        status=row.get('Financial Currency Status'); legacy=pd.isna(status) or str(status).strip()==''
        for metric in fields:
            if metric not in raw: continue
            before=number(normalized.get(metric)); entry=entries.get(metric) or {}; currency=entry.get('native_currency') or fx.LEGACY_CURRENCIES[ticker]
            native=number(entry.get('native_amount')); period=day(entry.get('period_end')); basis=str(entry.get('date_basis') or '')
            target=day(entry.get('target_date'))
            native_source='recorded field provenance' if native is not None else ''
            old=number(row.get(metric)); rate=number(normalized.get('Financial USD Rate'))
            if native is None and legacy and old is not None:
                # Identify the existing explicitly verified USD substitutions by
                # the actual normalized value, never re-convert them.
                if before is not None and math.isclose(old,before,rel_tol=1e-12,abs_tol=1e-8) and rate is not None and not math.isclose(rate,1.):
                    records.append({'Date':asof,'Ticker':ticker,'Market Data Date':quote,'Field':metric,'Native Currency':'USD','Native Amount':old,'Baseline USD':before,'Candidate USD':before,'Date Basis':'existing_verified_USD_identity','Native Source':'legacy verified USD substitution','FX Date':None,'Target Date':None,'FX Rate':1.})
                    continue
                if before is not None and rate is not None and math.isclose(old*rate,before,rel_tol=1e-9,abs_tol=1e-6):
                    native=old; native_source='legacy raw amount verified against existing normalization'
                # Legacy NaN may reflect known unit ambiguity; do not guess.
            if native is None:
                if before is not None or old is not None:
                    records.append({'Date':asof,'Ticker':ticker,'Market Data Date':quote,'Field':metric,'Baseline USD':before,'Candidate USD':before,'Date Basis':'native_amount_or_unit_not_verified','Native Currency':currency,'Native Amount':None,'Native Source':None})
                continue
            if metric.startswith('Forward'):
                target=quote; basis='forecast_snapshot_as_of'
            elif basis not in ('document_publication_date','SEC_filing_publication_date','matched_SEC_filing_proxy'):
                match=matching_filing(indexes.get(ticker,{}),metric,currency,native,period,asof)
                if match:
                    period,target,concept,accession=match; basis='matched_SEC_native_fact_proxy'
                elif period:
                    target=period; basis='fiscal_period_end_proxy'
                else:
                    target=quote; basis='quote_date_proxy_no_publication_metadata'
            if target is None or target>asof:
                target=quote; basis='quote_date_proxy_no_publication_metadata'
            selected=None
            if currency=='USD': selected={'rate':1.,'fx_date':None,'fx_source':'USD identity'}
            elif currency in rates:
                # Historical comparisons use no information dated after the
                # archive observation. No extrapolation from a future snapshot.
                key=(currency,target,asof)
                if key not in rate_cache: rate_cache[key]=fx._select_fx(rates[currency],target,asof)
                selected=rate_cache[key]
            value=native*selected['rate'] if selected else before
            if not selected: basis='retained_baseline_no_eligible_rate'
            records.append({'Date':asof,'Ticker':ticker,'Market Data Date':quote,'Field':metric,'Native Currency':currency,'Native Amount':native,'Baseline USD':before,'Candidate USD':value,'Date Basis':basis,'Native Source':native_source,'Target Date':target,'Period End':period,'FX Rate':selected['rate'] if selected else None,'FX Date':selected.get('fx_date') if selected else None,'FX Source':selected.get('fx_source') if selected else None,'FX Match':selected.get('fx_match') if selected else None,'FX Offset Days':selected.get('fx_offset_days') if selected else None})
    frame=pd.DataFrame(records)
    if not frame.empty:
        frame['USD Difference']=frame['Candidate USD']-frame['Baseline USD']
        frame.to_csv(out/'historical_fx_parallel.csv',index=False)
        paired=frame.dropna(subset=['Baseline USD','Candidate USD'])
        summary=paired.groupby(['Date','Field']).agg(paired_observations=('Ticker','size'),baseline_usd=('Baseline USD','sum'),candidate_usd=('Candidate USD','sum'),usd_difference=('USD Difference','sum')).reset_index()
        summary['pct_difference']=np.where(summary['baseline_usd'].abs()>0,summary['usd_difference']/summary['baseline_usd']*100,np.nan)
        summary.to_csv(out/'historical_fx_daily_comparison.csv',index=False)
        basis_counts=frame['Date Basis'].value_counts().to_dict()
        print('Historical parallel observations:',len(frame),'date basis counts:',basis_counts,flush=True)
        print('Publication-date coverage is limited by original archive provenance; quote-date proxies are explicitly labelled.',flush=True)
    else: basis_counts={}
    returns=[]
    for left,right in [('2026-12-03','2026-12-04'),('2026-12-04','2026-12-05')]:
        a=raw.loc[raw.Date.eq(left)].drop_duplicates('Ticker',keep='last').set_index('Ticker')['1Y Return'].dropna()
        b=raw.loc[raw.Date.eq(right)].drop_duplicates('Ticker',keep='last').set_index('Ticker')['1Y Return'].dropna()
        common=a.index.intersection(b.index)
        result={'start':left,'end':right,'before_count':len(a),'after_count':len(b),'full_change_pp':100*(b.mean()-a.mean()),'matched_change_pp':100*(b.loc[common].mean()-a.loc[common].mean()),'removed':sorted(set(a.index)-set(b.index)),'added':sorted(set(b.index)-set(a.index))}
        returns.append(result)
        contribution=pd.DataFrame({'before':a.loc[common],'after':b.loc[common]}); contribution['contribution_pp']=(contribution['after']-contribution['before'])*100/max(len(common),1)
        contribution.sort_values('contribution_pp').to_csv(out/f'return_contributions_{left}_{right}.csv')
        print('Return reconciliation:',result,flush=True)
    return {'historical_fx_rows':len(frame),'date_basis_counts':basis_counts,'return_changes':returns}


def live_sec():
    results={}; payloads={}
    tickers=sorted(set(fx.LEGACY_NON_USD)|{'RTX','UCTT'})
    try: mapping=load_ticker_cik_map()
    except Exception as exc:
        print('SEC mapping unavailable:',type(exc).__name__,flush=True); return results,payloads
    try: retained=ea.edgar_archive_rows_to_dict(ea.read_latest_edgar_archive(tickers),source_label='Archive Fallback')
    except Exception as exc:
        print('Retained SEC read failed:',type(exc).__name__,flush=True); retained={}
    for ticker in tickers:
        cik=resolve_issuer_cik(ticker,mapping)
        if not cik:
            results[ticker]={'error':'CIK unavailable'}; continue
        try:
            payload=fetch_company_facts(cik); payloads[ticker]=payload
            metrics=ef.extract_company_metrics(payload); metrics.update({'CIK':cik,'EDGAR Source':'SEC Live'})
            merged,actions,count=reconcile_edgar_payload(metrics,retained.get(ticker))
            results[ticker]={'live':metrics,'reconciled':merged,'actions':actions,'accepted_live_amounts':count}
            print('SEC',ticker,merged.get('EDGAR Status'), 'Revenue',merged.get('Revenue'),'CapEx',merged.get('CapEx'),'reconciled',actions,flush=True)
        except Exception as exc:
            results[ticker]={'error_type':type(exc).__name__,'http_status':getattr(getattr(exc,'response',None),'status_code',None)}
            print('SEC',ticker,results[ticker],flush=True)
    return results,payloads


def live_news(out):
    from loaders import current_context_discovery as discovery
    source=ROOT/'data/weekly_context_events.csv'; registry=out/'news_registry_input.csv'
    if source.exists(): shutil.copyfile(source,registry)
    # Isolated full grounding/selection run. It cannot write the production
    # registry, manifest or audit. Source adapters may be unavailable.
    report=discovery.refresh_current_context(audit_path=out/'news_candidate_audit.csv',manifest_path=out/'news_candidate_manifest.json',registry_path=registry,merge_registry=False)
    before={}
    try: before=json.loads((ROOT/'data/current_context_refresh_manifest.json').read_text())
    except (ValueError,OSError): pass
    result={'previous_as_of':before.get('as_of'),'previous_qualified':before.get('qualified_count'),'candidate_as_of':report.get('as_of'),'candidate_qualified':report.get('qualified_count'),'candidate_unique_qualified_by_provider':report.get('grounding',{}).get('qualified_developments_by_discovery_provider',{}),'provider_errors':[{k:x.get(k) for k in ('provider','query','status','error')} for x in report.get('fetch_status',[]) if x.get('status')=='error']}
    print('News: deduplicated qualified developments by discovery provider:',result['candidate_unique_qualified_by_provider'],flush=True)
    print('Historical vs current manifest counts are descriptive, not a controlled same-input experiment.',flush=True)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--live',action='store_true');parser.add_argument('--news',action='store_true');args=parser.parse_args()
    out=args.output.expanduser().resolve()
    if out==ROOT or ROOT in out.parents: parser.error('audit output must be outside the Git working tree')
    out.mkdir(parents=True,exist_ok=True)
    report={}; payloads={}
    with acquisition_scope():
        if args.live:
            report['SEC'],payloads=live_sec()
        report['historical']=historical(out,payloads)
    if args.news:
        try: report['news']=live_news(out)
        except Exception as exc:
            report['news']={'error_type':type(exc).__name__}; print('Isolated news audit incomplete:',type(exc).__name__,flush=True)
    write_json(out/'release_3093_audit.json',report)
    print('Audit files:',out,flush=True)

if __name__=='__main__': main()
