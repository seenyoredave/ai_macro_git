"""Offline tests of the opt-in experimental Read circuit. No provider calls."""
from __future__ import annotations
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import hashlib
import json
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import pandas as pd
from analytics.read_briefing import briefing_fact_ids,briefing_event_ids
from analytics.read_models import GeneratedEditorialSynthesis, SupportedPassage
from analytics.read_prompts import EDITORIAL_INSTRUCTIONS
from analytics.read_validation import validate_editorial_synthesis
from loaders import current_context_discovery as discovery
from loaders.current_context_news import DOMAIN_KEYS
from editorial_trial.news import TrialDiscoveryPolicy, event_signals, score_event, select_editorial_news, is_podcast
from editorial_trial.briefing import build_trial_briefing,compact_input,reference_maps,decode_output,INSTRUCTIONS
from editorial_trial.validation import unsupported_numbers, validate_trial
from editorial_trial.runner import prepare,generate,latest_attempt,MacroFirstSynthesis,TRIAL_OUTPUT_BUDGET,TRIAL_REASONING_EFFORT


def _fact(label, value, display=None):
    return {'label':label,'value':value,'display':str(value) if display is None else display,'context':''}


def _number_errors(text,facts,events=None):
    events=events or {}
    return unsupported_numbers(SupportedPassage(text=text,fact_ids=list(facts),event_ids=list(events)),facts,events,set(facts),set(events))


def _event(i, text=None, domain='compute'):
    return {'event_id':f'e{i}','event_date':'2026-12-05','domain':domain,'display':text or f'TSMC opens semiconductor fab {i}.','source_name':'CNBC','source_url':f'https://www.cnbc.com/2026/12/05/fab-{i}.html','verification_status':'reported','evidence_role':'secondary','priority':100,'qualification_tier':'A'}


class _Responses:
    def __init__(self,output):self.output=output;self.calls=0;self.request=None
    def parse(self,**kwargs):
        self.calls+=1;self.request=kwargs
        parsed=kwargs["text_format"].model_validate(self.output)
        class Response:
            id='resp_offline_fixture';status='completed';model='fixture';output_parsed=parsed
            output_text=parsed.model_dump_json();usage={'input_tokens':123,'output_tokens':45,'total_tokens':168,'output_tokens_details':{'reasoning_tokens':30},'input_tokens_details':{'cached_tokens':20}}
            def model_dump(self,**kw):return {'id':self.id,'status':self.status,'output_text':self.output_text,'usage':self.usage}
        return Response()
    def retrieve(self,*args,**kwargs):raise AssertionError('Fixture is already completed')


class _Client:
    def __init__(self,output):self.responses=_Responses(output)


class TrialTests(unittest.TestCase):
    def test_event_first_ranking(self):
        policy='US House passes bill to overhaul federal permitting and make data centers cover generation and transmission costs'
        explainer='Designing Automotive SoCs For The AI-Defined Vehicle'
        self.assertGreater(score_event(policy,'power',source_score=80),score_event(explainer,'compute',source_score=100))
        self.assertEqual(event_signals(explainer,'compute').category,'analysis_or_opinion')
        self.assertEqual(event_signals('Data Center Cooling Market Size to Reach $54 billion by 2034, growing at 12% CAGR','water').category,'market_size_forecast')
        a='TSMC opens new semiconductor fab'
        self.assertEqual(score_event(a,'compute'),score_event(a,'compute',description='AI compute semiconductor chip fabrication '*100))
        self.assertGreater(score_event(a,'compute'),score_event('TSMC proposes new semiconductor fab','compute'))
        self.assertEqual(event_signals('Nvidia CEO testimony shows national security commitment','market').category,'unclassified')

    def test_lexical_rescue_preserves_source_and_date_checks(self):
        title='TSMC adds $100 billion to Arizona chipmaking buildout ahead of Trump speech'
        item={'title':title,'source_name':'CNBC','source_url':'https://www.cnbc.com','link':'https://www.cnbc.com/story','published':pd.Timestamp('2026-12-05')}
        kwargs={'domain':'compute','current':pd.Timestamp('2026-12-05'),'provider':'fixture'}
        old,_=discovery.evaluate_item(item,**kwargs)
        self.assertIsNone(old)
        token=discovery._DISCOVERY_POLICY.set(TrialDiscoveryPolicy())
        try:
            new,audit=discovery.evaluate_item(item,**kwargs)
            self.assertIsNotNone(new);self.assertEqual(new['grounding_status'],'pending');self.assertTrue(audit['event_nomination'])
            blocked,_=discovery.evaluate_item({**item,'source_name':'HuffPost','source_url':'https://www.huffpost.com','link':'https://www.huffpost.com/story'},**kwargs)
            self.assertIsNone(blocked)
            future,_=discovery.evaluate_item({**item,'published':pd.Timestamp('2026-12-06')},**kwargs);self.assertIsNone(future)
            unknown,_=discovery.evaluate_item({**item,'source_name':'Unknown','source_url':'https://unknown.example','link':'https://unknown.example/story'},**kwargs)
            self.assertTrue(unknown is None or unknown['requires_approved_evidence'])
        finally:discovery._DISCOVERY_POLICY.reset(token)
        self.assertEqual(discovery.evaluate_item(item,**kwargs)[0],old)

    def test_trial_refresh_scope_and_output_guard(self):
        policy=TrialDiscoveryPolicy()
        with self.assertRaises(ValueError): discovery.refresh_current_context(selection_policy=policy)
        with TemporaryDirectory() as directory:
            p=Path(directory)
            def fake(**kwargs):
                self.assertIs(discovery._DISCOVERY_POLICY.get(),policy)
                raise RuntimeError('fixture')
            with patch.object(discovery,'_refresh_current_context',side_effect=fake):
                with self.assertRaisesRegex(RuntimeError,'fixture'):
                    discovery.refresh_current_context(registry_path=p/'a',audit_path=p/'b',manifest_path=p/'c',selection_policy=policy)
        self.assertIsNone(discovery._DISCOVERY_POLICY.get())

    def test_all_grounded_events_retained(self):
        rows={d:[] for d in DOMAIN_KEYS}
        rows['compute']=[_event(i) for i in range(20)]
        old,_=discovery._select_significant_events(rows)
        self.assertLess(len(old['compute']),20)
        token=discovery._DISCOVERY_POLICY.set(TrialDiscoveryPolicy())
        try:
            selected,report=discovery._select_significant_events(rows)
            self.assertEqual(len(selected['compute']),20);self.assertEqual(report['selected_event_count'],20)
        finally:discovery._DISCOVERY_POLICY.reset(token)

    def test_duplicate_copy_not_duplicate_new_information(self):
        e=_event(1,'Google invests $17 billion in a new Georgia data center campus.')
        duplicate={**e,'event_id':'copy','source_url':e['source_url']+'?utm_source=test','domain':'finance'}
        new=_event(2,'Google invests $18 billion in a new Georgia data center campus.')
        chosen,audit=select_editorial_news([e,duplicate,new])
        self.assertEqual(len(chosen),2);self.assertEqual(sum(x['included'] for x in audit),2)

    def test_podcasts_excluded_only_in_trial(self):
        title = '[Podcast] TSMC opens new semiconductor fab'
        item = {'title': title, 'source_name': 'CNBC', 'source_url': 'https://www.cnbc.com',
                'link': 'https://www.cnbc.com/story', 'published': pd.Timestamp('2026-12-05')}
        kwargs = {'domain': 'compute', 'current': pd.Timestamp('2026-12-05'), 'provider': 'fixture'}
        original, original_audit = discovery.evaluate_item(item, **kwargs)
        token = discovery._DISCOVERY_POLICY.set(TrialDiscoveryPolicy())
        try:
            candidate, audit = discovery.evaluate_item(item, **kwargs)
            self.assertIsNone(candidate)
            self.assertEqual(audit['reason'], 'podcast format excluded from trial')
            candidate, audit = discovery.evaluate_item({**item, 'title': 'TSMC opens new semiconductor fab',
                'link': 'https://www.cnbc.com/podcasts/episode'}, **kwargs)
            self.assertIsNone(candidate)
            self.assertEqual(audit['reason'], 'podcast format excluded from trial')
            candidate, audit = discovery.evaluate_item({**item, 'title': 'TSMC opens new semiconductor fab'}, **kwargs)
            self.assertIsNotNone(candidate)
        finally:
            discovery._DISCOVERY_POLICY.reset(token)
        self.assertEqual(discovery.evaluate_item(item, **kwargs), (original, original_audit))
        self.assertTrue(is_podcast({'title': 'Podcast: AI investment'}))
        self.assertTrue(is_podcast({'source_title': 'AI investment (Podcast)'}))
        self.assertFalse(is_podcast({'title': 'TSMC announces fab investment in podcast interview',
                                    'link': 'https://www.cnbc.com/news/tsmc-investment.html'}))
        rows = [_event(1, title), {**_event(2), 'source_url': 'https://www.cnbc.com/podcast/episode'}, _event(3)]
        chosen, audit = select_editorial_news(rows)
        self.assertEqual([e['event_id'] for e in chosen], ['e3'])
        self.assertEqual(sum(a.get('exclusion_reason') == 'podcast format excluded from trial' for a in audit), 2)
        chosen, report = TrialDiscoveryPolicy.select({'compute': rows}, set())
        self.assertEqual([e['event_id'] for e in chosen['compute']], ['e3'])

    def test_semicolon_diagnostic_removed_without_weakening_hard_validation(self):
        fact = {'id':'compute.output', **_fact('Computer output growth', 15.3, '15.3%')}
        packets = {'compute': {'facts':[fact]}}
        passage = {'text':'Computer output growth was 15.3%; production expanded.',
                   'fact_ids':['compute.output'], 'event_ids':[]}
        model = GeneratedEditorialSynthesis.model_validate({'domain_reads':[],
            'macro_read':{'headline':passage,'paragraphs':[passage,passage]}})
        briefing = {'findings':[{'facts':[{'fact_id':'compute.output'}]}], 'recent_developments':[]}
        options = {'briefing':briefing,'candidate_domains':[]}
        baseline = validate_editorial_synthesis(model, packets, **options)
        self.assertTrue(any(d['reason'] == 'semicolon' for d in baseline['diagnostics']))
        trial = validate_trial(model, packets, **options)
        self.assertTrue(trial['passed'])
        self.assertFalse(any(d['reason'] == 'semicolon' for d in trial['diagnostics']))
        self.assertEqual(trial['diagnostics'], [d for d in baseline['diagnostics'] if d['reason'] != 'semicolon'])
        model.macro_read.paragraphs[0].text = 'Computer output growth was 99.9%; production expanded.'
        self.assertFalse(validate_trial(model, packets, **options)['passed'])

    def test_metric_associations(self):
        facts={'finance.borrower':_fact('Borrower strain',25.8),'finance.lender':_fact('Lender strain',17.6)}
        self.assertEqual(_number_errors('Borrower strain was 25.8 and lender strain was 17.6.',facts),[])
        self.assertEqual(_number_errors('Borrower strain was 17.6 and lender strain was 25.8.',facts),['17.6','25.8'])
        self.assertTrue(_number_errors('Borrower strain was 25.8%.',facts))

    def test_unit_equivalence_and_wrong_unit(self):
        events={'e1':{'date':'2026-12-05','development':'A $24 Bil project was announced, with 960-MW capacity.'}}
        self.assertFalse(_number_errors('The announced $24 billion project has 960 MW of capacity.',{},events))
        self.assertFalse(_number_errors('The announced $24bn project has 0.96 GW of capacity.',{},events))
        self.assertTrue(_number_errors('The project costs $24 million.',{},events))
        self.assertTrue(_number_errors('The project has 960 GW capacity.',{},events))
        facts={'grid.queue':_fact('Active interconnection queue',2061,'2061 GW')}
        self.assertFalse(_number_errors('The 2,061-GW queue remains active.',facts))

    def test_arithmetic_requires_identified_metrics(self):
        f={'a':_fact('Computer output growth',15.3,'15.3%'),'b':_fact('Semiconductor output growth',12,'12.0%')}
        good='Computer output growth was 15.3%, compared with semiconductor output growth of 12.0%, a gap of 3.3 percentage points.'
        self.assertFalse(_number_errors(good,f))
        self.assertTrue(_number_errors(good.replace('3.3','4.3'),f))
        self.assertTrue(_number_errors('The gap was 3.3 percentage points.',f))
        self.assertTrue(_number_errors('Computer output growth was 3.3 percentage points below semiconductor output growth.',f))

    def test_cross_domain_citations_only_in_trial(self):
        packets={'compute':{'facts':[{'id':'compute.output',**_fact('Computer output growth',15.3,'15.3%')}]},'power':{'facts':[{'id':'power.demand',**_fact('Power demand',2.0,'2.0%')}]}}
        p={'text':'Computer output growth was 15.3%.','fact_ids':['compute.output'],'event_ids':[]}
        model=GeneratedEditorialSynthesis.model_validate({'domain_reads':[{'domain':'power','headline':p,'body':p}],'macro_read':{'headline':p,'paragraphs':[p,p]}})
        b={'findings':[{'facts':[{'fact_id':'compute.output'},{'fact_id':'power.demand'}]}],'recent_developments':[]}
        self.assertFalse(validate_editorial_synthesis(model,packets,briefing=b,candidate_domains=['power'])['passed'])
        self.assertTrue(validate_trial(model,packets,briefing=b,candidate_domains=['power'])['passed'])
        self.assertFalse(validate_trial(model,packets,briefing={'findings':[]},candidate_domains=['power'])['passed'])

    def test_complete_briefing_and_lossless_wire(self):
        attempt={'editorial_briefing':{'candidate_domains':['compute'],'prior_publication':{}},'candidate_domains':['compute'],'evidence_packets':{'compute':{'facts':[{'id':f'compute.f{i}',**_fact(f'Fact {i}',i)} for i in range(20)]}},'materiality':{}}
        rows=[_event(i) for i in range(30)]
        b,_=build_trial_briefing(attempt,rows)
        self.assertEqual(len(briefing_fact_ids(b)),20);self.assertEqual(len(briefing_event_ids(b)),30)
        wire=json.loads(compact_input(b))
        fm,nm=reference_maps(b)
        self.assertLess(list(wire).index('recent_developments'),list(wire).index('findings'))
        for old, compact in zip(b['findings'],wire['findings']):
            for f,r in zip(old['facts'],compact['facts']):
                self.assertEqual({**f,'fact_id':fm[f['fact_id']]},{k:v for k,v in zip(wire['fact_columns'],r) if v is not None})
        for e,r in zip(b['recent_developments'],wire['recent_developments']):
            self.assertEqual({**e,'event_id':nm[e['event_id']]},{k:v for k,v in zip(wire['news_columns'],r) if v is not None})
        self.assertEqual(compact_input(b),compact_input(json.loads(json.dumps(b,sort_keys=True))))
        self.assertIn('three or four',INSTRUCTIONS)
        self.assertIn('300–350 words',INSTRUCTIONS)
        self.assertIn('not a summary of every section',INSTRUCTIONS)
        self.assertIn('Write the Macro Read FIRST',INSTRUCTIONS)
        self.assertIn('Avoid conspicuous alliteration',INSTRUCTIONS)
        self.assertIn('even before its effects appear in the data',INSTRUCTIONS)
        self.assertIn('not a thesis to defend',INSTRUCTIONS)

    def test_unknown_short_references_fail_closed(self):
        attempt={'editorial_briefing':{},'candidate_domains':['compute'],'evidence_packets':{'compute':{'facts':[{'id':'compute.f',**_fact('Computer output growth',15.3,'15.3%')}]}},'materiality':{}}
        b,_=build_trial_briefing(attempt,[])
        p={'text':'Computer output growth was 15.3%.','fact_ids':['F999'],'event_ids':['N999']}
        m=MacroFirstSynthesis.model_validate({'macro_read':{'headline':p,'paragraphs':[p,p]},'domain_reads':[]})
        restored=decode_output(m,b)
        self.assertFalse(validate_trial(restored,attempt['evidence_packets'],briefing=b,candidate_domains=['compute'])['passed'])

    def test_end_to_end_archived_replay_one_explicit_request(self):
        src=latest_attempt();baseline=json.loads(src.read_text());paths=[src,ROOT/'data'/'weekly_context_events.csv',ROOT/'openai_artifacts'/'current.json']
        hashes={p:hashlib.sha256(p.read_bytes()).digest() for p in paths}
        with TemporaryDirectory() as directory:
            out=Path(directory)/'trial'
            with patch('builtins.print'):
                report=prepare(out,attempt_path=src)
            prepared=json.loads((out/'prepared.json').read_text())
            all_ids={f['id'] for p in baseline['evidence_packets'].values() for f in p.get('facts',[]) if f.get('id')}
            self.assertEqual(briefing_fact_ids(prepared['trial']['briefing']),all_ids)
            self.assertEqual(report['paid_calls_made'],0);self.assertFalse(report['publication_enabled'])
            self.assertEqual(prepared['baseline']['instructions'],EDITORIAL_INSTRUCTIONS)
            original=deepcopy(prepared['baseline']['output'])
            wire_output=deepcopy(original)
            fm,nm=reference_maps(prepared['trial']['briefing'])
            passages=[wire_output['macro_read']['headline'],*wire_output['macro_read']['paragraphs']]
            for d in wire_output['domain_reads']:passages.extend((d['headline'],d['body']))
            for p in passages:
                p['fact_ids']=[fm[f] for f in p['fact_ids']]
                p['event_ids']=[nm[e] for e in p['event_ids']]
            self.assertEqual(decode_output(MacroFirstSynthesis.model_validate(wire_output),prepared['trial']['briefing']).model_dump(mode='json'),GeneratedEditorialSynthesis.model_validate(original).model_dump(mode='json'))
            client=_Client(wire_output)
            self.assertEqual(report['requested_config']['reasoning_effort'],TRIAL_REASONING_EFFORT)
            self.assertGreater(report['requested_config']['max_output_tokens'],0)
            self.assertLessEqual(report['requested_config']['max_output_tokens'],TRIAL_OUTPUT_BUDGET)
            tampered=deepcopy(prepared);tampered['report']['requested_config']['max_output_tokens']=TRIAL_OUTPUT_BUDGET+1
            (out/'prepared.json').write_text(json.dumps(tampered))
            with self.assertRaisesRegex(ValueError,'budget'):generate(out,execute=True,client=client)
            self.assertEqual(client.responses.calls,0)
            self.assertFalse((out/'request_started.json').exists())
            (out/'prepared.json').write_text(json.dumps(prepared))
            with self.assertRaises(ValueError):generate(out,client=client)
            self.assertEqual(client.responses.calls,0)
            with patch('builtins.print'):
                result=generate(out,execute=True,client=client)
            self.assertEqual(client.responses.calls,1);self.assertEqual(result['usage']['input_tokens'],123)
            self.assertEqual(client.responses.request['reasoning'],{'effort':'medium'})
            self.assertEqual(client.responses.request['max_output_tokens'],report['requested_config']['max_output_tokens'])
            self.assertEqual(list(client.responses.request['text_format'].model_json_schema()['properties']),['macro_read','domain_reads'])
            self.assertEqual(result['usage']['reasoning_tokens'],30)
            self.assertEqual(result['usage']['non_reasoning_output_tokens'],15)
            self.assertEqual(result['usage']['cached_input_tokens'],20)
            self.assertEqual(client.responses.request['input'],prepared['trial']['serialized_input']);self.assertEqual(client.responses.request['instructions'],INSTRUCTIONS)
            with self.assertRaises(FileExistsError):generate(out,execute=True,client=client)
            self.assertEqual(client.responses.calls,1);self.assertTrue((out/'comparison.html').is_file())
            self.assertEqual(json.loads((out/'summary.json').read_text())['paid_request_attempts'],1)
        self.assertEqual(hashes,{p:hashlib.sha256(p.read_bytes()).digest() for p in paths})


if __name__=='__main__':unittest.main()
