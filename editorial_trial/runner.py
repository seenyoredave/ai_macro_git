"""Owner-run experimental Read circuit, deliberately outside publication.

Prepare uses no paid API. Generate requires explicit consent, one immutable
prepared packet and one request per output directory. The existing scheduler,
artifact store and dashboard never use this package.
"""
from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo
import argparse
import json
import shutil

import pandas as pd

from analytics.read_briefing import briefing_fact_ids, briefing_event_ids
from analytics.read_generation import _parse, _client, GenerationStageError
from analytics.read_models import GeneratedEditorialSynthesis, GeneratedMacroRead, GeneratedDomainRead
from pydantic import BaseModel
from analytics.read_prompts import EDITORIAL_INSTRUCTIONS, editorial_synthesis_input
from analytics.read_validation import validate_editorial_synthesis
from config.openai_config import load_openai_config
from config.current_context_policy import BLOCKED_SOURCE_NAMES, MANUAL_REVIEW_SOURCE_NAMES
from helpers.atomic_io import atomic_write_json, atomic_write_bytes
from loaders.current_context_discovery import refresh_current_context, evaluate_item, _DISCOVERY_POLICY
from loaders.current_context_news import DOMAIN_KEYS
from loaders.current_context_registry import _read_registry, _curated_events, DEFAULT_EVENT_PATH
from loaders.current_context_grounding import GROUNDING_VERSION
from editorial_trial import TRIAL_VERSION
from editorial_trial.briefing import build_trial_briefing, compact_input, decode_output, INSTRUCTIONS
from editorial_trial.news import TrialDiscoveryPolicy, event_signals, score_event
from editorial_trial.validation import validate_trial

ROOT = Path(__file__).resolve().parents[1]
TRIAL_REASONING_EFFORT = 'medium'
TRIAL_OUTPUT_BUDGET = 10000


class MacroFirstSynthesis(BaseModel):
    """Trial wire order: primary editorial product, then optional domain updates."""
    macro_read: GeneratedMacroRead
    domain_reads: list[GeneratedDomainRead]


def _trial_usage(metadata):
    usage = metadata.to_dict()
    raw = metadata.response_payload.get('usage') or {}
    details = raw.get('output_tokens_details') or {}
    reasoning = details.get('reasoning_tokens')
    if isinstance(reasoning, int) and 0 <= reasoning <= metadata.output_tokens:
        usage['reasoning_tokens'] = reasoning
        usage['non_reasoning_output_tokens'] = metadata.output_tokens - reasoning
    else:
        usage['reasoning_tokens'] = None
        usage['non_reasoning_output_tokens'] = None
    usage['cached_input_tokens'] = (raw.get('input_tokens_details') or {}).get('cached_tokens')
    return usage


def _json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _outside_root(path):
    p = Path(path).expanduser().resolve()
    if p == ROOT or ROOT in p.parents:
        raise ValueError('Trial output directory must be outside the application directory.')
    return p


def _csv(path, rows):
    pd.DataFrame(rows).to_csv(path, index=False)


def latest_attempt():
    for path in sorted((ROOT/'openai_artifacts'/'attempts').glob('*.json'), reverse=True):
        obj = _json(path)
        if obj.get('editorial_briefing') and obj.get('evidence_packets') and (obj.get('generated_output') or {}).get('editorial_synthesis'):
            return path
    raise ValueError('No archived structured editorial generation with evidence packets was found.')


def _archived_rows(briefing):
    # Historical snapshots can lose registry rows during later re-grounding.
    # Original briefing rows remain historically qualified inputs; do not
    # pretend that this reconstructs all of the older discovery pool.
    return [{'event_id':r['event_id'], 'event_date':r.get('date'), 'domain':r.get('domain'),
             'owner_domain':r.get('domain'), 'display':r.get('development'), 'source_name':r.get('source'),
             'source_label':r.get('source'), 'priority':r.get('priority',0),
             'verification_status':'reported', 'evidence_role':'archived qualified briefing'}
            for r in briefing.get('recent_developments',[]) if r.get('event_id')]


def load_trial_events(registry, *, date, cutoff=None, grounding_version=None):
    frame = _read_registry(Path(registry))
    if cutoff is not None and not frame.empty:
        retrieved = pd.to_datetime(frame['retrieved_at'], errors='coerce', utc=True)
        frame = frame.loc[retrieved.notna() & (retrieved <= pd.Timestamp(cutoff))]
    return _curated_events(frame, pd.Timestamp(date).normalize(), grounding_version=grounding_version)


def replay_candidate_metadata(audit_path, date):
    """Re-evaluate archived headline metadata; never treat it as grounded news.

    Original discovery descriptions aren't stored in the candidate audit, so
    compare actual historical decision vs trial headline-only nomination. A
    new nomination is an opportunity to ground, not proof of a recovered event.
    """
    frame = pd.read_csv(audit_path, keep_default_na=False)
    frame = frame.loc[frame['as_of'].astype(str) == str(date)]
    rows = []
    token = _DISCOVERY_POLICY.set(TrialDiscoveryPolicy())
    try:
        for r in frame.to_dict('records'):
            domain = str(r.get('domain_query') or '')
            if domain not in DOMAIN_KEYS or not r.get('published'):
                continue
            published = pd.to_datetime(r['published'],errors='coerce')
            if pd.isna(published): continue
            item = {'title':r.get('title'),'link':r.get('article_url'),'source_url':r.get('publisher_url'),
                    'source_name':r.get('source_name'),'published':published,'description':''}
            candidate, trial = evaluate_item(item, domain=domain, current=pd.Timestamp(date), provider=str(r.get('provider') or ''))
            signals = event_signals(str(r.get('title') or ''),domain)
            ready = bool(candidate and not candidate.get('requires_approved_evidence') and candidate.get('qualification_tier') in {'A','B','C'})
            rows.append({'title':r.get('title'),'domain':domain,'source':r.get('source_name'),'url':r.get('article_url'),
                         'old_decision':r.get('decision'),'old_reason':r.get('reason'),'old_tier':r.get('qualification_tier'),
                         'old_rank_score':r.get('rank_score'),'old_selected':r.get('selected'),
                         'trial_decision':trial.get('decision'),'trial_reason':trial.get('reason'),'trial_tier':trial.get('qualification_tier'),
                         'trial_rank_score':trial.get('rank_score'),'trial_category':signals.category,'trial_event_nomination':trial.get('event_nomination'),
                         'trial_ready_for_grounding':ready,'comparison_scope':'headline-only metadata, not source grounding'})
    finally:
        _DISCOVERY_POLICY.reset(token)
    return rows


def _usage(attempt):
    return dict((attempt.get('generation') or {}).get('editorial_synthesis') or {})


def _size(instructions, briefing):
    return len(instructions) + len(editorial_synthesis_input(briefing=briefing))


def _model_config(attempt):
    # Keep the same model, but deliberately bound paid output for the trial.
    current = load_openai_config()
    existing_cap = attempt.get('max_output_tokens')
    limits = [TRIAL_OUTPUT_BUDGET] + [x for x in (existing_cap,current.max_output_tokens) if isinstance(x,int) and x>0]
    return {'model':attempt.get('model') or current.model,
            'reasoning_effort':TRIAL_REASONING_EFFORT,
            'max_output_tokens':min(limits)}


def _words(output):
    macro=(output or {}).get('macro_read') or {}
    return sum(len(str(p.get('text') or '').split()) for p in macro.get('paragraphs') or [])


def prepare(output_dir, *, attempt_path=None, registry_path=None, audit_path=None, manifest_path=None, live_news=False):
    out = _outside_root(output_dir)
    attempt_path = Path(attempt_path or latest_attempt()).resolve()
    attempt = _json(attempt_path)
    baseline = attempt['editorial_briefing']
    packets = attempt['evidence_packets']
    original = (attempt.get('generated_output') or {}).get('editorial_synthesis') or {}
    if not original:
        raise ValueError('Select an archived attempt containing a structured baseline response.')
    cutoff = pd.Timestamp(attempt['started_at'])
    if cutoff.tzinfo is None:
        cutoff = cutoff.tz_localize('UTC')
    as_of = cutoff.date().isoformat()
    registry = Path(registry_path or DEFAULT_EVENT_PATH).resolve()
    audit = Path(audit_path or ROOT/'data'/'current_context_candidate_audit.csv').resolve()
    manifest = Path(manifest_path or ROOT/'data'/'current_context_refresh_manifest.json').resolve()
    historical_version = None
    if manifest.exists():
        m = _json(manifest)
        if str(m.get('as_of') or '') == as_of and pd.Timestamp(m.get('retrieved_at')) <= cutoff:
            historical_version = str((m.get('grounding') or {}).get('version') or '') or None
    archived_events = load_trial_events(registry,date=as_of,cutoff=cutoff,grounding_version=historical_version)
    seen = {e['event_id'] for e in archived_events}
    missing = [e for e in _archived_rows(baseline) if e['event_id'] not in seen]
    historical_events = archived_events + missing
    # Reserve a new directory so an old test or production artifact cannot be overwritten.
    out.mkdir(parents=True,exist_ok=False)
    metadata_rows = replay_candidate_metadata(audit,as_of) if audit.exists() else []
    _csv(out/'candidate_metadata_comparison.csv', metadata_rows)
    news_date = as_of
    new_ids = []
    live_manifest = None
    if live_news:
        news_date = datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
        trial_registry = out/'trial_news_registry.csv'
        shutil.copyfile(registry,trial_registry)
        live_manifest=refresh_current_context(as_of=news_date, audit_path=out/'trial_news_candidate_audit.csv',
                    manifest_path=out/'trial_news_manifest.json', registry_path=trial_registry,
                    selection_policy=TrialDiscoveryPolicy())
        events = load_trial_events(trial_registry,date=news_date)
        new_ids = [e['event_id'] for e in events if e['event_id'] not in seen]
    else:
        events = historical_events
    trial, selection = build_trial_briefing(attempt,events,new_event_ids=new_ids)
    old_ids = briefing_event_ids(baseline)
    new_news_ids = briefing_event_ids(trial)
    for row in selection:
        row['in_original_briefing'] = row['event_id'] in old_ids
    _csv(out/'news_selection_comparison.csv',selection)
    source_hashes = {str(path):_digest(path) for path in (attempt_path,registry,audit,manifest) if path.exists()}
    wire = compact_input(trial)
    old_chars = _size(EDITORIAL_INSTRUCTIONS,baseline); trial_chars = len(INSTRUCTIONS) + len(wire)
    actual_baseline_usage = _usage(attempt)
    try:
        parsed = GeneratedEditorialSynthesis.model_validate(original)
        baseline_current = validate_editorial_synthesis(parsed,packets,briefing=baseline,
                       candidate_domains=attempt.get('candidate_domains') or baseline.get('candidate_domains') or [],bootstrap=bool(attempt.get('bootstrap')))
        baseline_trial_validator = validate_trial(parsed,packets,briefing=baseline,
                       candidate_domains=attempt.get('candidate_domains') or baseline.get('candidate_domains') or [],bootstrap=bool(attempt.get('bootstrap')))
    except Exception as exc:
        baseline_current=baseline_trial_validator={'error':str(exc)}
    report = {'trial_version':TRIAL_VERSION,'prepared_at':_now(),'baseline_attempt_id':attempt.get('attempt_id'),
              'baseline_status':attempt.get('status'),'evidence_snapshot_id':attempt.get('evidence_snapshot_id'),
              'facts_as_of':as_of,'news_as_of':news_date,'news_mode':'live_trial_discovery' if live_news else 'retained_replay',
              'archive_grounding_version':historical_version or GROUNDING_VERSION,
              'historical_registry_events':len(archived_events),'original_briefing_only_events':len(missing),
              'archived_news_pool_limitations':'Current-state registry cannot reconstruct rows overwritten by later refreshes. Archived original briefing rows are included in retained replay only. Metadata candidates are never inserted as grounded evidence.',
              'baseline_facts':len(briefing_fact_ids(baseline)), 'trial_facts':len(briefing_fact_ids(trial)),
              'baseline_news':len(old_ids),'trial_news':len(new_news_ids),'news_added_to_briefing':len(new_news_ids-old_ids),
              'baseline_news_not_in_trial':sorted(old_ids-new_news_ids),
              'baseline_request_chars':old_chars,'trial_request_chars':trial_chars,'added_request_chars':trial_chars-old_chars,
              'estimated_added_input_tokens_4chars':round((trial_chars-old_chars)/4),
              'token_estimate_note':'Approximation only. Character counts include prompt and compact JSON; exclude response schema/transport overhead. Actual API usage, including reasoning when reported, is saved by generate.',
              'baseline_usage':actual_baseline_usage,'baseline_macro_words':_words(original),
              'candidate_metadata_rows':len(metadata_rows), 'new_metadata_ready_rows':sum(r['trial_ready_for_grounding'] and str(r['old_decision'])=='rejected' for r in metadata_rows),
              'source_policy':{'unchanged':True,'blocked_names':sorted(BLOCKED_SOURCE_NAMES),'manual_review_names':sorted(MANUAL_REVIEW_SOURCE_NAMES)},
              'source_hashes':source_hashes,'requested_config':_model_config(attempt),
              'generation_contract':'macro_first_then_domain_updates; short references restored before validation; no automatic retries',
              'live_discovery_manifest':str(out/'trial_news_manifest.json') if live_manifest is not None else None,
              'paid_calls_made':0,'publication_enabled':False}
    packet = {'report':report,'evidence_packets':packets,'bootstrap':bool(attempt.get('bootstrap')),
              'baseline':{'instructions':EDITORIAL_INSTRUCTIONS,'briefing':baseline,'output':original,'historical_validation':attempt.get('validation'),
                          'current_validation':baseline_current,'trial_validator_replay':baseline_trial_validator},
              'trial':{'instructions':INSTRUCTIONS,'briefing':trial,'serialized_input':wire}}
    atomic_write_json(packet,out/'prepared.json')
    atomic_write_json(report,out/'summary.json')
    render_comparison(out,packet)
    print(json.dumps(report,indent=2,ensure_ascii=False))
    return report


def generate(output_dir, *, execute=False, client=None):
    if not execute:
        raise ValueError('No paid request made. Pass --execute explicitly after reviewing summary.json.')
    out = _outside_root(output_dir)
    prepared = _json(out/'prepared.json')
    report = prepared['report']; trial=prepared['trial']
    if report['trial_version'] != TRIAL_VERSION or report.get('publication_enabled') is not False:
        raise ValueError('Invalid trial plan.')
    if compact_input(trial['briefing']) != trial['serialized_input']:
        raise ValueError('Prepared model-facing input no longer matches its evidence briefing.')
    cfg=load_openai_config()
    cfg=replace(cfg,**report['requested_config'])
    if cfg.reasoning_effort != TRIAL_REASONING_EFFORT or not isinstance(cfg.max_output_tokens,int) or not 0 < cfg.max_output_tokens <= TRIAL_OUTPUT_BUDGET:
        raise ValueError('Prepared request exceeds the trial reasoning/output budget. No call made.')
    if trial['instructions'] != INSTRUCTIONS:
        raise ValueError('Prepared instructions do not match this trial version. No call made.')
    if client is None and not cfg.configured:
        raise RuntimeError('OPENAI_API_KEY is not configured. No call made.')
    marker=out/'request_started.json'
    # Exclusive marker BEFORE submission. Even transport failure cannot lead to
    # a silent retry, and concurrent local invocations cannot both submit.
    with marker.open('x',encoding='utf-8') as f:
        json.dump({'started_at':_now(),'prepared_sha256':_digest(out/'prepared.json'),'requested_config':report['requested_config'],'maximum_new_requests':1},f,indent=2)
    try:
        wire_model, metadata = _parse(api=_client(cfg,client),config=cfg,
                                     instructions=trial['instructions'],input_payload=trial['serialized_input'],
                                     text_format=MacroFirstSynthesis,empty_error='OpenAI returned no parsed Macro-first synthesis.')
        model=decode_output(wire_model,trial['briefing'])
        result={'status':'generated_not_published','generated_at':_now(),'output':model.model_dump(mode='json'),
                'usage':_trial_usage(metadata),'raw_response':metadata.response_payload}
        try:
            result['validation']=validate_trial(model,prepared['evidence_packets'],briefing=trial['briefing'],
                               candidate_domains=trial['briefing']['candidate_domains'],bootstrap=prepared['bootstrap'])
            # Preserve the production pipeline's deterministic local percentage
            # repair; no retry and no new model call. Always retain raw output.
            if not result['validation']['passed']:
                from analytics.editorial_numeric_claims import repair_failed_passages
                from analytics.read_evidence import evidence_fact_index
                repaired, journal=repair_failed_passages(model,evidence_fact_index(prepared['evidence_packets']),result['validation'])
                if repaired is not None:
                    repaired_validation=validate_trial(repaired,prepared['evidence_packets'],briefing=trial['briefing'],
                               candidate_domains=trial['briefing']['candidate_domains'],bootstrap=prepared['bootstrap'])
                    result['local_repair']={'initial_validation':result['validation'],'journal':journal,'repaired_output':repaired.model_dump(mode='json'),'validation':repaired_validation}
                    if repaired_validation['passed']:
                        result['raw_generated_output']=result['output'];result['output']=repaired.model_dump(mode='json');result['validation']=repaired_validation
        except Exception as exc:
            result['validation']={'passed':False,'error':f'{type(exc).__name__}: {exc}'}
        result['macro_words']=_words(result['output'])
    except Exception as exc:
        result={'status':'generation_or_validation_error','error':f'{type(exc).__name__}: {exc}', 'finished_at':_now()}
        if isinstance(exc,GenerationStageError):
            result['raw_response']=exc.response_payload
            if exc.metadata:result['usage']=_trial_usage(exc.metadata)
    atomic_write_json(result,out/'trial_result.json')
    atomic_write_json({**report,'trial_status':result['status'],'paid_request_attempts':1,
                       'paid_calls_made':1 if (result.get('usage') or {}).get('response_id') else None,
                       'trial_usage':result.get('usage'),'trial_macro_words':result.get('macro_words'),
                       'trial_validation':result.get('validation')},out/'summary.json')
    render_comparison(out,prepared,result)
    print(json.dumps({k:v for k,v in result.items() if k not in {'output','raw_response'}},indent=2,ensure_ascii=False))
    if result['status']!='generated_not_published':
        raise RuntimeError(result['error'])
    return result


def render_comparison(out,prepared,result=None):
    r=prepared['report']; baseline=prepared['baseline']; trial=prepared['trial']
    def e(value):return escape(str(value or ''))
    def macro(data):
        m=(data or {}).get('macro_read') or {}
        return '<h2>'+e((m.get('headline') or {}).get('text'))+'</h2>'+''.join('<p>'+e(p.get('text'))+'</p>' for p in m.get('paragraphs') or [])
    def domain(data):
        return ''.join('<details><summary>'+e(d.get('domain'))+'</summary><h3>'+e((d.get('headline') or {}).get('text'))+'</h3><p>'+e((d.get('body') or {}).get('text'))+'</p></details>' for d in (data or {}).get('domain_reads') or [])
    def news(b,used):
        return ''.join('<li>'+e(n.get('development'))+' <small>('+e(n.get('source'))+', '+e(n.get('date'))+(' · cited' if n.get('event_id') in used else '')+')</small></li>' for n in b.get('recent_developments') or [])
    def used(data):
        m=(data or {}).get('macro_read') or {}
        return {v for p in [m.get('headline') or {},*(m.get('paragraphs') or [])] for v in p.get('event_ids') or []}
    trial_output=(result or {}).get('output') or {}
    status = (result or {}).get('status','Not generated — offline preparation only')
    baseline_output=baseline['output']; bu=r.get('baseline_usage') or {};tu=(result or {}).get('usage') or {}
    def verdict(v): return 'Pass' if v.get('passed') is True else 'Reject' if v.get('passed') is False else 'Unavailable'
    style='''body{font:16px/1.65 system-ui,sans-serif;background:#f6f7f8;color:#20252a;margin:0;padding:28px}main{max-width:1260px;margin:auto}h1{font-size:30px;line-height:1.2}h2{font-size:22px;line-height:1.35}h3{font-size:17px}small{color:#58616b}table{border-collapse:collapse;width:100%;background:white}td,th{text-align:left;padding:8px 12px;border-bottom:1px solid #e1e4e8}th{font-size:13px;text-transform:uppercase;letter-spacing:.04em}.columns{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin:20px 0}.panel{background:white;border:1px solid #dfe3e7;border-radius:10px;padding:20px;min-width:0}summary{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere}li{margin:.45em 0}label{font-weight:600}@media(max-width:780px){body{padding:12px}.columns{grid-template-columns:1fr}}'''
    lines=[f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AI Macro Read Trial</title><style>{style}</style><main>',
           '<h1>AI Macro | Parallel Read trial</h1><p>Experimental output only. Nothing on this page is published to the application.</p>',
           f'<p>Baseline attempt: {e(r["baseline_attempt_id"])} · {e(r["baseline_status"])}<br>Fact date: {e(r["facts_as_of"])} · news date: {e(r["news_as_of"])} · {e(r["news_mode"])}<br>Trial: {e(status)}</p>',
           '<table><thead><tr><th>Measure</th><th>Original</th><th>Trial</th></tr></thead><tbody>']
    rows=[('Facts supplied',r['baseline_facts'],r['trial_facts']),('News supplied',r['baseline_news'],r['trial_news']),
          ('Prompt + briefing characters',r['baseline_request_chars'],r['trial_request_chars']),('Input tokens (actual)',bu.get('input_tokens','—'),tu.get('input_tokens','—')),
          ('Output tokens (actual)',bu.get('output_tokens','—'),tu.get('output_tokens','—')),('Trial reasoning tokens (actual)','—',tu.get('reasoning_tokens','—')),('Trial output cap','—',r['requested_config']['max_output_tokens']),('Macro words',r['baseline_macro_words'],(result or {}).get('macro_words','—')),
          ('Validation (current respective rules)',verdict(baseline.get('current_validation') or {}),verdict((result or {}).get('validation') or {}))]
    lines.extend('<tr><td>'+e(a)+'</td><td>'+escape(str(b))+'</td><td>'+escape(str(c))+'</td></tr>' for a,b,c in rows)
    lines.append('</tbody></table><div class="columns"><section class="panel"><label>Original archived draft</label>'+macro(baseline_output)+domain(baseline_output)+'</section>')
    lines.append('<section class="panel"><label>Trial draft</label>'+(macro(trial_output)+domain(trial_output) if trial_output else '<p>No trial output yet.</p>')+'</section></div>')
    lines.append('<div class="columns"><section class="panel"><h2>Original supplied news</h2><ol>'+news(baseline['briefing'],used(baseline_output))+'</ol></section><section class="panel"><h2>Trial supplied news</h2><ol>'+news(trial['briefing'],used(trial_output))+'</ol></section></div>')
    lines.append('<details class="panel"><summary>Validation details and input limitations</summary><pre>'+e(json.dumps({'baseline_current':baseline['current_validation'],'baseline_under_trial_validator':baseline['trial_validator_replay'],'trial':(result or {}).get('validation'),'report':r},indent=2,ensure_ascii=False))+'</pre></details></main></html>')
    atomic_write_bytes('\n'.join(lines).encode('utf-8'),out/'comparison.html')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='action',required=True)
    a=sub.add_parser('prepare',help='Offline replay by default; no paid OpenAI request.')
    a.add_argument('--output-dir',required=True); a.add_argument('--attempt');a.add_argument('--registry');a.add_argument('--audit');a.add_argument('--manifest')
    a.add_argument('--live-news',action='store_true',help='Explicitly run isolated live news discovery before preparation.')
    b=sub.add_parser('generate',help='One explicit paid request; never publish.')
    b.add_argument('--output-dir',required=True);b.add_argument('--execute',action='store_true')
    args=p.parse_args()
    if args.action=='prepare':
        prepare(args.output_dir,attempt_path=args.attempt,registry_path=args.registry,audit_path=args.audit,manifest_path=args.manifest,live_news=args.live_news)
    else:
        generate(args.output_dir,execute=args.execute)

if __name__=='__main__':
    main()
