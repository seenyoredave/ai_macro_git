"""Reporting-period Yahoo statement reuse, separate from live quotes/estimates."""
from datetime import date
from io import StringIO
from pathlib import Path
import json
import math
import pandas as pd
from helpers.atomic_io import atomic_write_json
from config.deployment import automation_mode, repository_writes_enabled

PATH = Path(__file__).resolve().parents[1] / 'data' / 'yahoo_statement_state.json'
ATTRS = frozenset({'quarterly_cashflow','cashflow','quarterly_income_stmt','income_stmt','balance_sheet','quarterly_balance_sheet'})
MAX_AGE_DAYS = 7
SCHEMA = 1


def _read():
    try:
        payload = json.loads(PATH.read_text())
        if payload.get('schema') == SCHEMA and isinstance(payload.get('tickers'),dict):
            return payload['tickers']
    except (OSError,ValueError,TypeError,AttributeError):
        pass
    return {}


def quote_period(info):
    # The reporting period can advance in Yahoo before an SEC filing appears.
    try:
        quarter = float(info.get('mostRecentQuarter'))
        if not math.isfinite(quarter) or quarter <= 0 or not quarter.is_integer():
            return None
        return str(int(quarter))
    except (TypeError,ValueError,AttributeError):
        return None


def _decode(record, fingerprint, quarter, today):
    try:
        age = (today-date.fromisoformat(record['retrieved'])).days
        if not (fingerprint and quarter and record['fingerprint']==fingerprint and record['quarter']==quarter and 0 <= age < MAX_AGE_DAYS):
            return None
        frame = pd.read_json(StringIO(record['frame']), orient='split', convert_dates=False, precise_float=True)
        if frame.empty or frame.index.has_duplicates or frame.columns.has_duplicates:
            return None
        # Yahoo statement periods are timestamp columns. Preserve their order
        # and label semantics, not merely the numeric cells.
        if record.get("date_columns"):
            frame.columns = pd.to_datetime(frame.columns, errors="raise")
        if not frame.notna().any().any():
            return None
        return frame
    except (ValueError,TypeError,KeyError,OverflowError,AttributeError):
        return None


class StatementView:
    def __init__(self,ticker,records,*,fingerprint,quarter,today,force=False):
        self.ticker=ticker
        self.records=records if isinstance(records,dict) else {}
        self.fingerprint=fingerprint
        self.quarter=quarter
        self.today=today
        self.force=force
        self.pending={}
        self.reused=0
        self.fetched=0
        self.failed=0
        self.failures=[]

    def __getattr__(self,attr):
        if attr not in ATTRS:
            return getattr(self.ticker,attr)
        if not self.force:
            cached=_decode(self.records.get(attr,{}),self.fingerprint,self.quarter,self.today)
            if cached is not None:
                self.reused+=1
                return cached
        self.fetched+=1
        try:
            frame=getattr(self.ticker,attr)
            if isinstance(frame,pd.DataFrame) and not frame.empty and not frame.index.has_duplicates and not frame.columns.has_duplicates and frame.notna().any().any():
                if self.fingerprint and self.quarter:
                    # Store successful statement bodies only. Empty/error
                    # responses must not advance the acquisition boundary.
                    try:
                        encoded=frame.to_json(orient='split',date_format='iso',double_precision=15)
                        self.pending[attr]={'fingerprint':self.fingerprint,'quarter':self.quarter,'retrieved':self.today.isoformat(),'frame':encoded,'date_columns':isinstance(frame.columns,pd.DatetimeIndex)}
                    except (ValueError,TypeError,OverflowError):
                        # A serialization failure cannot erase usable live data.
                        pass
            else:
                self.failed+=1
                reason=('empty statement' if isinstance(frame,pd.DataFrame) and frame.empty else
                        'invalid or unusable statement')
                self.failures.append({'statement':attr,'reason':reason})
            return frame
        except Exception as exc:
            self.failed+=1
            self.failures.append({'statement':attr,'reason':type(exc).__name__})
            raise


class StatementPlan:
    def __init__(self,cik_map,*,force=False,today=None):
        self.cik_map=cik_map
        self.force=force
        self.today=today or date.today()
        self.old=_read()
        self.updated={}

    def view(self,symbol,ticker,info):
        # Both provider legs use the same acquisition scope; the SEC submission
        # request is coalesced with EDGAR, even when the legs overlap.
        from loaders.edgar_client import fetch_submissions, resolve_issuer_cik
        from loaders.edgar_loader import _filing_fingerprint
        cik=resolve_issuer_cik(symbol,self.cik_map)
        fingerprint=None
        submissions=None
        if cik:
            try:
                submissions=fetch_submissions(cik)
                fingerprint=_filing_fingerprint(submissions,cik)
            except Exception:
                pass
        view = StatementView(ticker,(self.updated.get(symbol,{}) if self.force else self.old.get(symbol,{})),fingerprint=fingerprint,
                             quarter=quote_period(info),today=self.today,force=self.force and symbol not in self.updated)
        view.fx_submissions = submissions
        return view

    def accept(self,symbol,view):
        if view.pending:
            self.updated[symbol]={**(self.updated.get(symbol,{}) if self.force else self.old.get(symbol,{})),**view.pending}
            # Reuse successful statements on a price-only retry in this run.
            self.old[symbol]=self.updated[symbol]

    def persist(self,accepted):
        if not (automation_mode() and repository_writes_enabled()):
            return
        updates={symbol:record for symbol,record in self.updated.items() if symbol in accepted}
        if updates:
            # Reload the original file, not the in-memory retry candidates;
            # unaccepted market rows cannot commit their provisional cache.
            atomic_write_json({'schema':SCHEMA,'tickers':{**_read(),**updates}},PATH)
