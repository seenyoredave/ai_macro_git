"""Japanese annual consolidated filing facts. EDINET identity and units are checked
before converting the native observations at the filing-date exchange rate."""
from __future__ import annotations
from datetime import date,timedelta
from io import BytesIO
from zipfile import ZipFile
import xml.etree.ElementTree as ET
import json
import re
import pandas as pd
from loaders.free_api_transport import (SourceError,credential,request_json,request_bytes,finite,safe_error)
from loaders.acquisition_scope import acquire

BASE='https://api.edinet-fsa.go.jp/api/v2/documents'
JAPANESE_ISSUERS={'FANUY':('E01946','69540','0001446596'),'OMRNY':('E01755','66450','0000800954')}
# Issuer annual-report publication dates, verified from their IR archives.
FILING_HINTS={2026:date(2026,6,22)}
REVENUE=('RevenueIFRS','Revenue','NetSales','SalesRevenueNet','NetSalesUSGAAPSummaryOfBusinessResults','RevenuesUSGAAPSummaryOfBusinessResults','NetSalesSummaryOfBusinessResults')
CAPEX=('PurchaseOfPropertyPlantAndEquipmentInvCF','PaymentsToAcquirePropertyPlantAndEquipment','PurchaseOfPropertyPlantAndEquipment','PaymentsForPurchaseOfPropertyPlantAndEquipment','PurchaseOfPropertyPlantAndEquipmentIFRS','PaymentsForAcquisitionOfPropertyPlantAndEquipment')
XBRLI='{http://www.xbrl.org/2003/instance}'

def _local(tag):return tag.rsplit('}',1)[-1]
def _day(value):
    try:return date.fromisoformat(str(value)[:10])
    except (ValueError,TypeError):return None

def annual_index(day):
    def fetch():
        payload=request_json('EDINET',BASE+'.json',params={'date':day.isoformat(),'type':2,'Subscription-Key':credential('EDINET_API_KEY')})
        rows=payload.get('results');meta=payload.get('metadata',{})
        if not isinstance(rows,list) or str(meta.get('status','200'))!='200':raise SourceError('EDINET annual index unavailable')
        return rows
    return acquire(('EDINET','index',day.isoformat()),fetch)[0]

def matching_filings(rows,ticker,as_of):
    edinet,security,cik=JAPANESE_ISSUERS[ticker];out=[]
    for row in rows:
        end=_day(row.get('periodEnd'));start=_day(row.get('periodStart'));filed=_day(row.get('submitDateTime'))
        if (str(row.get('edinetCode'))!=edinet or str(row.get('secCode'))!=security or str(row.get('docTypeCode')) not in ('120','130') or str(row.get('xbrlFlag'))!='1' or not row.get('docID')):continue
        if not all((end,start,filed)) or not 300<=(end-start).days<=430 or not end<=filed<=as_of:continue
        if str(row.get('withdrawalStatus','0'))!='0':continue
        out.append(row)
    return sorted(out,key=lambda x:(x['periodEnd'],x['submitDateTime']),reverse=True)

def _contexts(root):
    out={}
    for ctx in root.findall(XBRLI+'context'):
        ident=ctx.get('id','');period=ctx.find(XBRLI+'period')
        if period is None or not ident:continue
        # Segment/dimension facts and parent-only accounts cannot replace consolidated facts.
        members=[str(e.text or '') for e in ctx.iter() if _local(e.tag) in ('explicitMember','typedMember')]
        if any('ConsolidatedMember' not in x or 'NonConsolidated' in x for x in members):continue
        if 'nonconsolidated' in ident.casefold():continue
        start=_day(period.findtext(XBRLI+'startDate'));end=_day(period.findtext(XBRLI+'endDate'))
        if start and end and 300<=(end-start).days<=430:out[ident]=(start,end)
    return out

def extract_native_facts(blob,period_end):
    """Prefer explicit standardized consolidated annual facts; no scaling guesses."""
    with ZipFile(BytesIO(blob)) as z:
        paths=[i for i in z.infolist() if '/PublicDoc/' in '/'+i.filename and i.filename.lower().endswith('.xbrl')]
        if not paths or sum(i.file_size for i in paths)>80_000_000:raise SourceError('EDINET: missing or oversized XBRL instance')
        facts={}
        for path in paths:
            raw=z.read(path)
            if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():raise SourceError('EDINET: unexpected XML declaration')
            root=ET.fromstring(raw);contexts=_contexts(root)
            units={u.get('id') for u in root.findall(XBRLI+'unit') if any(str(m.text).split(':')[-1]=='JPY' for m in u.findall(XBRLI+'measure')) and u.find(XBRLI+'divide') is None}
            for e in root:
                concept=_local(e.tag);ctx=contexts.get(e.get('contextRef'))
                if concept not in REVENUE+CAPEX or ctx is None or e.get('unitRef') not in units:continue
                v=finite(e.text)
                if v is None:continue
                if concept in CAPEX:v=abs(v)
                key=(concept,ctx[1]);facts.setdefault(key,set()).add(v)
    result={}
    for metric,concepts in [('Revenue',REVENUE),('CapEx',CAPEX)]:
        for concept in concepts:
            values=facts.get((concept,period_end),set())
            if len(values)!=1:continue
            value=next(iter(values));prior=[(day,next(iter(vals))) for (c,day),vals in facts.items() if c==concept and len(vals)==1 and 300<=(period_end-day).days<=430]
            prior.sort(reverse=True);growth=value/prior[0][1]-1 if prior and prior[0][1]!=0 else None
            result[metric]={'native_amount':value,'concept':concept,'growth':growth,'prior_period_end':prior[0][0].isoformat() if prior else None};break
    if not result:raise SourceError('EDINET: no recognized consolidated JPY annual facts')
    return result

# A published, independently verified immutable observation, not an estimate.
# OMRON consolidated cash-flow statement, May 13 2026, PDF page 21 (printed p.18).
# EDINET S100YG81, June 22 2026, consolidated cash flows, row 3, corroborates it.
# Values are JPY millions; the statement explicitly includes discontinued operations.
OMRON_CAPEX_VERIFIED = {
    'S100YG81': {'period': date(2026,3,31), 'published': date(2026,5,13),
                 'filed': date(2026,6,22), 'prior': 48993, 'current': 53105,
                 'source_url': 'https://www.omron.com/global/en/assets/file/ir/irlib/20260513_financial_results.pdf#page=21'},
}

def extract_omron_cashflow_capex(first_page, pages, period):
    """Strict issuer-specific published table contract (amounts in millions of yen)."""
    header = ' '.join(first_page.split())
    current = f'March 31, {period.year}'
    prior = f'March 31, {period.year-1}'
    if ('OMRON Corporation (6645)' not in header or
        f'Consolidated Financial Results for the Year Ended {current}' not in header or
        'May 13, 2026' not in header or period != date(2026,3,31)):
        raise SourceError('OMRON IR: annual document identity mismatch')
    results = set()
    for page in pages:
        flat = ' '.join(page.split())
        if not all(x in flat for x in ('Consolidated Statements of Cash Flows','Millions of yen','Investing Activities','Net cash used in investing activities')):
            continue
        # In this issuer document the prior fiscal-year column precedes current.
        if prior not in flat or current not in flat or flat.index(prior) > flat.index(current):
            continue
        # Layout extraction retains same-row values. Do not match commentary,
        # a segment total, or any of the adjacent investment rows.
        pattern = r'(?im)^\s*(?:3\.\s*)?Capital expenditures\s+\(([0-9][0-9,]*)\)\s+\(([0-9][0-9,]*)\)\s*$'
        for a,b in re.findall(pattern,page):
            results.add((int(a.replace(',',''))*1_000_000,int(b.replace(',',''))*1_000_000))
    if len(results)!=1:
        raise SourceError('OMRON IR: annual cash-flow CapEx row missing or ambiguous')
    old,new=next(iter(results))
    return {'native_amount':float(new),'concept':'Capital expenditures (consolidated cash flows)',
            'growth':new/old-1 if old else None,'prior_period_end':date(period.year-1,3,31).isoformat(),
            'source':'OMRON IR','accounting_basis':'US GAAP; cash flows include discontinued operations'}

def _compact(text):
    import unicodedata
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC',str(text or '')))


def extract_edinet_cashflow_capex(blob, period):
    """Read annual consolidated investing cash-flow table in the existing PublicDoc ZIP.

    Require explicit period order, JPY millions, cash-flow subtotals and exact
    row label; reject segment tables, nonconsolidated and ambiguous amounts.
    """
    from bs4 import BeautifulSoup
    if period.month!=3 or period.day!=31:raise SourceError('EDINET: unsupported cash-flow fiscal boundary')
    current=f'{period.year}年3月31日';prior=f'{period.year-1}年3月31日'
    candidates=set()
    with ZipFile(BytesIO(blob)) as z:
        paths=[i for i in z.infolist() if '/PublicDoc/' in '/'+i.filename and i.filename.lower().endswith(('.htm','.html','.xhtml'))]
        for item in paths:
            if item.file_size>20_000_000:continue
            soup=BeautifulSoup(z.read(item),'html.parser')
            for row in soup.find_all('tr'):
                cells=row.find_all(['td','th'],recursive=False)
                if not cells:continue
                label=_compact(cells[0].get_text())
                if not re.fullmatch(r'(?:[0-9]+[.、)]?)?資本的支出',label):continue
                table=row.find_parent('table')
                if table is None:continue
                text=_compact(table.get_text())
                if not all(x in text for x in ('投資活動によるキャッシュ・フロー','営業活動によるキャッシュ・フロー','百万円',current,prior)):continue
                # Section context: nearest preceding consolidated cash-flow heading,
                # not merely a capex label in segment information or narrative.
                preceding=table.find_previous(string=lambda x: bool(x and 'キャッシュ' in x and '計算書' in x))
                if preceding is None or '連結キャッシュ・フロー計算書' not in _compact(preceding) or '非連結' in _compact(preceding):continue
                amounts=[]
                for cell in cells[1:]:
                    val=_compact(cell.get_text()).replace(',','')
                    if re.fullmatch(r'[△▲−–-]\d+|\(\d+\)|\d+',val):
                        amounts.append(int(re.sub(r'[^0-9]','',val)))
                if len(amounts)!=2:continue
                if text.index(prior)<text.index(current):old,new=amounts
                else:new,old=amounts
                candidates.add((old,new))
    if len(candidates)!=1:raise SourceError('EDINET: consolidated annual cash-flow row missing or ambiguous')
    old,new=next(iter(candidates))
    return {'native_amount':new*1_000_000,'concept':'Capital expenditures (consolidated cash flows)',
            'growth':new/old-1 if old else None,'prior_period_end':date(period.year-1,3,31).isoformat(),
            'source':'EDINET','acquisition_method':'filed_consolidated_cashflow_html',
            'currency_source':'EDINET consolidated cash-flow statement (JPY millions)'}


def omron_capex_fallback(period,as_of,*,filing=None,blob=None):
    # Never substitute an observation from a different document or period.
    if not filing or _day(filing.get('periodEnd'))!=period or not matching_filings([filing],'OMRNY',as_of):
        raise SourceError('OMRON: unmatched annual filing identity')
    filed=_day(filing.get('submitDateTime'));doc=filing.get('docID')
    verified=OMRON_CAPEX_VERIFIED.get(doc)
    source_attempt='EDINET: no PublicDoc HTML provided'
    if blob is not None:
        try:
            fact=extract_edinet_cashflow_capex(blob,period)
            # The known original filing is cross-checked against the actual
            # published figures. Do not treat a discrepant parse as authoritative.
            if verified and (fact['native_amount']!=verified['current']*1_000_000 or abs(fact['growth']-(verified['current']/verified['prior']-1))>1e-12):
                raise SourceError('EDINET: extracted amount differs from verified filed statement')
            if verified:
                fact['publication_date']=verified['published'].isoformat()
                fact['accounting_basis']='US GAAP; cash flows include discontinued operations'
            return fact
        except Exception as exc:
            source_attempt=safe_error(exc)  # independently verified matching observation follows
    if verified and verified['period']==period and verified['filed']==filed and verified['published']<=as_of:
        return {'native_amount':verified['current']*1_000_000,'concept':'Capital expenditures (consolidated cash flows)',
                'growth':verified['current']/verified['prior']-1,'prior_period_end':date(period.year-1,3,31).isoformat(),
                'source':'OMRON IR','acquisition_method':'verified_primary_statement_retained','source_attempt':source_attempt,
                'currency_source':'issuer consolidated cash-flow statement (JPY millions)',
                'source_url':verified['source_url'],'publication_date':verified['published'].isoformat(),
                'accounting_basis':'US GAAP; cash flows include discontinued operations'}
    raise SourceError('OMRON: no matched consolidated annual cash-flow observation')

def fetch_annual_filing(ticker,as_of):
    target_year=as_of.year if as_of.month>=6 else as_of.year-1
    # EDINET daily catalog is a free public endpoint. Use known primary-source
    # release first; after the next annual filing window, search business days.
    days=[];hint=FILING_HINTS.get(target_year)
    if hint and hint<=as_of:days.append(hint)
    start=date(target_year,6,1);end=min(as_of,date(target_year,7,15))
    days.extend(d for i in range(max(0,(end-start).days+1)) if (d:=end-timedelta(days=i)).weekday()<5 and d not in days)
    errors=[]
    for day in days:
        try:matches=matching_filings(annual_index(day),ticker,as_of)
        except Exception as exc:
            message=safe_error(exc)
            if any(x in message for x in ('HTTP 401','HTTP 403','HTTP 429','not configured')):raise SourceError(message) from None
            errors.append(message);continue
        for filing in matches:
            try:
                blob=acquire(('EDINET','document',filing['docID']),lambda:request_bytes('EDINET',BASE+'/'+filing['docID'],params={'type':1,'Subscription-Key':credential('EDINET_API_KEY')},limit=60_000_000))[0]
                period=_day(filing['periodEnd'])
                facts=extract_native_facts(blob,period)
                if ticker=='OMRNY' and 'CapEx' not in facts:
                    try:facts['CapEx']=omron_capex_fallback(period,as_of,filing=filing,blob=blob)
                    except Exception as exc:
                        # Preserve independently valid EDINET revenue. Failure is
                        # recorded on the available fact rather than erasing it.
                        if 'Revenue' in facts:facts['Revenue']['capex_fallback_error']=safe_error(exc)
                return filing,facts
            except Exception as exc:errors.append(safe_error(exc))
    raise SourceError('EDINET: annual filing not resolved'+(' ('+errors[0]+')' if errors else ''))

def load_japanese_annual_metrics(ticker,as_of,retained=None,force=False):
    from loaders.market_currency import normalize_financial_amounts
    from loaders.edgar_observations import provenance
    retained=retained or {};old=provenance(retained)
    expected_year=as_of.year if as_of>=date(as_of.year,7,15) else as_of.year-1
    # A completed annual period is not stale merely because the acquisition date is old.
    if not force and all(old.get(m,{}).get('source') in {'EDINET','OMRON IR'} and (_day(old[m].get('period_end')) or date.min).year>=expected_year for m in ('Revenue','CapEx')):
        return {**retained,'EDGAR Source':'EDINET Retained'}
    # Keep verified partial facts without repeating a large filing download daily.
    archive_day=_day(retained.get('EDGAR Archive Date'))
    if (ticker!='OMRNY' or expected_year!=2026) and not force and archive_day and 0<=(as_of-archive_day).days<7 and any(old.get(m,{}).get('source') in {'EDINET','OMRON IR'} and (_day(old[m].get('period_end')) or date.min).year>=expected_year for m in ('Revenue','CapEx')):
        return {**retained,'EDGAR Source':'EDINET Retained'}
    filing,facts=fetch_annual_filing(ticker,as_of);period=_day(filing['periodEnd']);filed=_day(filing['submitDateTime'])
    out={'CIK':JAPANESE_ISSUERS[ticker][2],'EDGAR Source':'EDINET Live','EDGAR Archive Date':None,'EDGAR Taxonomy':'EDINET consolidated XBRL'};entries={}
    for metric in ('Revenue','CapEx'):
        out.update({metric:float('nan'),metric+' Growth':float('nan'),metric+' FY':None,metric+' Period End':None,metric+' Concept':None})
        if metric not in facts:continue
        f=facts[metric]
        published=_day(f.get('publication_date')) or filed
        normalized=normalize_financial_amounts({metric:f['native_amount']},{'currency':'USD','financialCurrency':'JPY'},as_of,periods={metric:period},publication_dates={metric:published})
        try:entry=json.loads(normalized.get('Financial FX Provenance') or '{}').get(metric,{})
        except (ValueError,TypeError):entry={}
        value=finite(normalized.get(metric));entries[metric]={**entry,'source':f.get('source','EDINET'),'document_id':filing['docID'],'source_url':f.get('source_url',BASE+'/'+filing['docID']),'currency_source':f.get('currency_source','EDINET XBRL JPY unit'),'publication_date':published.isoformat(),'native_currency':'JPY','native_amount':f['native_amount'],'period_end':period.isoformat(),'filing_date':filed.isoformat(),'concept':f['concept'],'growth':{'status':'exact' if f['growth'] is not None else 'unavailable','basis':'same_native_consolidated_annual_cashflow_row' if f.get('acquisition_method') else 'same_native_consolidated_annual_concept','prior_period_end':f['prior_period_end']},'prior_period_end':f['prior_period_end']}
        if f.get('acquisition_method'):entries[metric]['acquisition_method']=f['acquisition_method']
        if f.get('source_attempt'):entries[metric]['source_attempt']=f['source_attempt']
        if f.get('accounting_basis'):entries[metric]['accounting_basis']=f['accounting_basis']
        if f.get('capex_fallback_error'):entries[metric]['capex_fallback_error']=f['capex_fallback_error']
        if value is not None:out.update({metric:value,metric+' Growth':f['growth'] if f['growth'] is not None else float('nan'),metric+' FY':period.year,metric+' Period End':period.isoformat(),metric+' Concept':f['concept']})
    count=sum(finite(out[m]) is not None for m in ('Revenue','CapEx'))
    if not count:raise SourceError('EDINET: native facts found but USD translation unavailable')
    out['EDGAR Status']='OK' if count==2 else 'Partial: EDINET annual metric coverage';out['EDGAR Field Provenance']=json.dumps(entries,allow_nan=False)
    return out
