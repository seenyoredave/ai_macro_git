"""Japanese annual consolidated filing facts. EDINET identity and units are checked
before converting the native observations at the filing-date exchange rate."""
from __future__ import annotations
from datetime import date,timedelta
from io import BytesIO
from zipfile import ZipFile
import xml.etree.ElementTree as ET
import json
import pandas as pd
from loaders.free_api_transport import (SourceError,credential,request_json,request_bytes,finite,safe_error)
from loaders.acquisition_scope import acquire

BASE='https://api.edinet-fsa.go.jp/api/v2/documents'
JAPANESE_ISSUERS={'FANUY':('E01946','69540','0001446596'),'OMRNY':('E01755','66450','0000800954')}
# Issuer annual-report publication dates, verified from their IR archives.
FILING_HINTS={2026:date(2026,6,22)}
REVENUE=('RevenueIFRS','Revenue','NetSales','SalesRevenueNet','NetSalesUSGAAPSummaryOfBusinessResults','NetSalesSummaryOfBusinessResults')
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
                facts=extract_native_facts(blob,_day(filing['periodEnd']))
                return filing,facts
            except Exception as exc:errors.append(safe_error(exc))
    raise SourceError('EDINET: annual filing not resolved'+(' ('+errors[0]+')' if errors else ''))

def load_japanese_annual_metrics(ticker,as_of,retained=None,force=False):
    from loaders.market_currency import normalize_financial_amounts
    from loaders.edgar_observations import provenance
    retained=retained or {};old=provenance(retained)
    expected_year=as_of.year if as_of>=date(as_of.year,7,15) else as_of.year-1
    # A completed annual period is not stale merely because the acquisition date is old.
    if not force and all(old.get(m,{}).get('source')=='EDINET' and (_day(old[m].get('period_end')) or date.min).year>=expected_year for m in ('Revenue','CapEx')):
        return {**retained,'EDGAR Source':'EDINET Retained'}
    # Keep verified partial facts without repeating a large filing download daily.
    archive_day=_day(retained.get('EDGAR Archive Date'))
    if not force and archive_day and 0<=(as_of-archive_day).days<7 and any(old.get(m,{}).get('source')=='EDINET' and (_day(old[m].get('period_end')) or date.min).year>=expected_year for m in ('Revenue','CapEx')):
        return {**retained,'EDGAR Source':'EDINET Retained'}
    filing,facts=fetch_annual_filing(ticker,as_of);period=_day(filing['periodEnd']);filed=_day(filing['submitDateTime'])
    out={'CIK':JAPANESE_ISSUERS[ticker][2],'EDGAR Source':'EDINET Live','EDGAR Archive Date':None,'EDGAR Taxonomy':'EDINET consolidated XBRL'};entries={}
    for metric in ('Revenue','CapEx'):
        out.update({metric:float('nan'),metric+' Growth':float('nan'),metric+' FY':None,metric+' Period End':None,metric+' Concept':None})
        if metric not in facts:continue
        f=facts[metric]
        normalized=normalize_financial_amounts({metric:f['native_amount']},{'currency':'USD','financialCurrency':'JPY'},as_of,periods={metric:period},publication_dates={metric:filed})
        try:entry=json.loads(normalized.get('Financial FX Provenance') or '{}').get(metric,{})
        except (ValueError,TypeError):entry={}
        value=finite(normalized.get(metric));entries[metric]={**entry,'source':'EDINET','document_id':filing['docID'],'source_url':BASE+'/'+filing['docID'],'currency_source':'EDINET XBRL JPY unit','native_currency':'JPY','native_amount':f['native_amount'],'period_end':period.isoformat(),'filing_date':filed.isoformat(),'concept':f['concept'],'growth':{'status':'exact' if f['growth'] is not None else 'unavailable','basis':'same_native_consolidated_annual_concept','prior_period_end':f['prior_period_end']},'prior_period_end':f['prior_period_end']}
        if value is not None:out.update({metric:value,metric+' Growth':f['growth'] if f['growth'] is not None else float('nan'),metric+' FY':period.year,metric+' Period End':period.isoformat(),metric+' Concept':f['concept']})
    count=sum(finite(out[m]) is not None for m in ('Revenue','CapEx'))
    if not count:raise SourceError('EDINET: native facts found but USD translation unavailable')
    out['EDGAR Status']='OK' if count==2 else 'Partial: EDINET annual metric coverage';out['EDGAR Field Provenance']=json.dumps(entries,allow_nan=False)
    return out
