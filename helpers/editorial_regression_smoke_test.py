"""Offline regression tests of the production editorial circuit. No provider calls."""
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
from loaders.current_context_significance import event_signals, score_event, select_editorial_news, is_podcast, exclusion_reason, select_grounded_events
from analytics.read_briefing import build_editorial_briefing, editorial_refresh_plan
from analytics.read_prompts import compact_input, reference_maps, decode_output
from analytics.read_validation import unsupported_numbers
from analytics.read_generation import generate_editorial_synthesis, GenerationStageError
from config.openai_config import (OpenAIConfig, load_openai_config, save_reasoning_effort,
                                 DEFAULT_REASONING_EFFORT, REASONING_EFFORTS)
from loaders.current_context_loader import load_current_context
import os


def build_briefing(attempt, rows):
    return build_editorial_briefing(attempt['evidence_packets'], current_context={'editorial_events': rows},
                                   materiality=attempt.get('materiality') or {}, prior_artifact={},
                                   candidate_domains=attempt.get('candidate_domains', []),
                                   bootstrap=bool(attempt.get('bootstrap')))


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


class EditorialRegressionTests(unittest.TestCase):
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
        new,audit=discovery.evaluate_item(item,**kwargs)
        self.assertIsNotNone(new); self.assertEqual(new['grounding_status'],'pending'); self.assertTrue(audit['event_nomination'])
        blocked,_=discovery.evaluate_item({**item,'source_name':'HuffPost','source_url':'https://www.huffpost.com','link':'https://www.huffpost.com/story'},**kwargs)
        self.assertIsNone(blocked)
        future,_=discovery.evaluate_item({**item,'published':pd.Timestamp('2026-12-06')},**kwargs);self.assertIsNone(future)
        unknown,_=discovery.evaluate_item({**item,'source_name':'Unknown','source_url':'https://unknown.example','link':'https://unknown.example/story'},**kwargs)
        self.assertTrue(unknown is None or unknown['requires_approved_evidence'])

    def test_all_grounded_events_retained(self):
        rows={d:[] for d in DOMAIN_KEYS}
        rows['compute']=[_event(i) for i in range(20)]
        selected,report=discovery._select_significant_events(rows)
        self.assertEqual(len(selected['compute']),20);self.assertEqual(report['selected_event_count'],20)

    def test_duplicate_copy_not_duplicate_new_information(self):
        e=_event(1,'Google invests $17 billion in a new Georgia data center campus.')
        duplicate={**e,'event_id':'copy','source_url':e['source_url']+'?utm_source=test','domain':'finance'}
        new=_event(2,'Google invests $18 billion in a new Georgia data center campus.')
        chosen,audit=select_editorial_news([e,duplicate,new])
        self.assertEqual(len(chosen),2);self.assertEqual(sum(x['included'] for x in audit),2)

    def test_podcasts_excluded(self):
        title = '[Podcast] TSMC opens new semiconductor fab'
        item = {'title': title, 'source_name': 'CNBC', 'source_url': 'https://www.cnbc.com',
                'link': 'https://www.cnbc.com/story', 'published': pd.Timestamp('2026-12-05')}
        kwargs = {'domain': 'compute', 'current': pd.Timestamp('2026-12-05'), 'provider': 'fixture'}
        candidate, audit = discovery.evaluate_item(item, **kwargs)
        self.assertIsNone(candidate)
        self.assertEqual(audit['reason'], 'podcast format excluded')
        candidate, audit = discovery.evaluate_item({**item, 'title': 'TSMC opens new semiconductor fab',
            'link': 'https://www.cnbc.com/podcasts/episode'}, **kwargs)
        self.assertIsNone(candidate)
        self.assertEqual(audit['reason'], 'podcast format excluded')
        candidate, audit = discovery.evaluate_item({**item, 'title': 'TSMC opens new semiconductor fab'}, **kwargs)
        self.assertIsNotNone(candidate)
        self.assertTrue(is_podcast({'title': 'Podcast: AI investment'}))
        self.assertTrue(is_podcast({'source_title': 'AI investment (Podcast)'}))
        self.assertFalse(is_podcast({'title': 'TSMC announces fab investment in podcast interview',
                                    'link': 'https://www.cnbc.com/news/tsmc-investment.html'}))
        rows = [_event(1, title), {**_event(2), 'source_url': 'https://www.cnbc.com/podcast/episode'}, _event(3)]
        chosen, audit = select_editorial_news(rows)
        self.assertEqual([e['event_id'] for e in chosen], ['e3'])
        self.assertEqual(sum(a.get('exclusion_reason') == 'podcast format excluded' for a in audit), 2)
        chosen, report = select_grounded_events({'compute': rows}, set())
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
        result = validate_editorial_synthesis(model, packets, **options)
        self.assertTrue(result['passed'])
        self.assertFalse(any(d['reason'] == 'semicolon' for d in result['diagnostics']))
        model.macro_read.paragraphs[0].text = 'Computer output growth was 99.9%; production expanded.'
        self.assertFalse(validate_editorial_synthesis(model, packets, **options)['passed'])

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

    def test_explicit_rounding_of_paraphrased_quantity(self):
        facts = {
            'power.large_load_capacity_mw': _fact('Published capacity associated with large-load campus records', 200986.658, '200,987 MW'),
            'power.planned_net_gw': _fact('Net planned generation additions through the pipeline horizon', 227.1207, '227.1 GW'),
        }
        text = 'Large-load campus records carry about 201 GW of published capacity, close in scale to 227.1 GW of net planned generation additions.'
        self.assertFalse(_number_errors(text, facts))
        self.assertTrue(_number_errors(text.replace('201 GW', '202 GW'), facts))
        self.assertTrue(_number_errors(text.replace('201 GW', '201 MW'), facts))
        self.assertTrue(_number_errors(text.replace('about 201', '201'), facts))
        self.assertTrue(_number_errors(text, {'power.planned_net_gw': facts['power.planned_net_gw']}))
        self.assertTrue(_number_errors('Net planned generation additions through the pipeline horizon are about 201 GW.', facts))
        self.assertTrue(_number_errors('About 227 GW is planned, while campus records carry 201 GW.', facts))
        self.assertTrue(_number_errors('Campus records carry about 201 GW.', {'x': {'label': 'Other metric', 'display': '5 GW', 'context': '200,987 MW'}}))

    def test_automated_run_currency_ratio_and_utilization_threshold(self):
        facts = {
            'compute.project_capex_b': _fact('Expected investment in announced U.S. compute-manufacturing projects',362.026,'$362.0B'),
            'compute.computer_utilization': _fact('Computer and peripheral equipment capacity utilization',80.5602,'80.6%'),
            'compute.semiconductor_utilization': _fact('Semiconductor capacity utilization',80.3482,'80.3%'),
            'compute.computer_output_growth': _fact('Computer and peripheral equipment output growth',22.9,'22.9%'),
            'compute.semiconductor_output_growth': _fact('Semiconductor and electronic component output growth',13.5,'13.5%'),
        }
        events = {'tsmc': {'date':'2026-12-04','development':'TSMC adds $100 billion to Arizona chipmaking buildout ahead of Trump speech.'}}
        compute = ('CNBC reported that TSMC added $100 billion to its Arizona chipmaking buildout. '
                   'That increment is about 28% of the $362 billion in expected investment represented by the existing registry of announced U.S. compute-manufacturing projects, '
                   'although announcements are not operating capacity and the datasets may overlap. Computer and peripheral-equipment output grew 22.9%, '
                   'semiconductor and electronic-component output rose 13.5%, and utilization exceeded 80% in both categories, showing that the manufacturing expansion is already visible beyond project announcements.')
        macro = ('The most consequential new commitment is in chip manufacturing. CNBC reported that TSMC added $100 billion to its Arizona buildout. '
                 'That increment alone is about 28% of the $362 billion in expected investment represented by the existing registry of announced U.S. compute-manufacturing projects, '
                 'although announcements are not operating capacity and the datasets may overlap. The industrial expansion is already visible in production: '
                 'computer and peripheral-equipment output grew 22.9%, semiconductor and electronic-component output rose 13.5%, and capacity utilization exceeded 80% in both categories.')
        for text in (compute, macro):
            self.assertFalse(_number_errors(text, facts, events))
            self.assertIn('29%', _number_errors(text.replace('28%', '29%'), facts, events))
            self.assertIn('28%', _number_errors(text.replace('about 28%', '28%'), facts, events))
            self.assertIn('28%', _number_errors(text, facts, {}))
            self.assertIn('28%', _number_errors(text.replace('$362 billion', '$348 billion'), facts, events))
            self.assertIn('81%', _number_errors(text.replace('exceeded 80%', 'exceeded 81%'), facts, events))
            bad = deepcopy(facts); bad['compute.semiconductor_utilization'].update(display='79.9%', value=79.9)
            self.assertIn('80%', _number_errors(text, bad, events))

    def test_automated_run_introductory_population_is_not_subset(self):
        facts = {
            'water.campuses_with_county_drought_data':_fact('Campuses with current county drought data',1490,'1,490'),
            'water.campuses_in_counties_with_d2_area':_fact('Campuses in counties with some D2-or-worse drought area',218),
            'water.campuses_in_counties_with_d2_share_pct':_fact('Share of campuses with county drought data in counties with some D2-or-worse drought area',.14630872483221477,'14.6%'),
            'water.campuses_in_counties_with_25pct_d2_area':_fact('Campuses in counties with at least 25% D2-or-worse drought area',114),
            'water.campuses_in_counties_with_25pct_d2_share_pct':_fact('Share of campuses with county drought data in counties with at least 25% D2-or-worse drought area',.077,'7.7%'),
            'water.direct_evidence_campuses':_fact('Campuses with direct water evidence',34),
            'water.direct_evidence_share_pct':_fact('Campuses with direct water evidence',.022,'2.2%'),
            'water.quantified_withdrawal_campuses':_fact('Campuses with quantified withdrawal records',0),
            'water.quantified_consumption_campuses':_fact('Campuses with quantified consumption records',0),
            'water.quantified_use_campuses':_fact('Campuses with quantified withdrawal or consumption records',0),
        }
        text = ('Among campuses with current county drought data, 218, or 14.6%, are in counties containing some D2-or-worse drought area. '
                'The stricter screen—counties with at least one-quarter of their area at D2 or worse—includes 114 campuses, or 7.7%. '
                'Yet only 34 campuses have direct water evidence, and none has a quantified withdrawal or consumption record in the dataset, preventing drought exposure from being translated into measured campus water demand.')
        self.assertFalse(_number_errors(text,facts))
        self.assertIn('219',_number_errors(text.replace('218','219'),facts))
        self.assertIn('1,490',_number_errors(text.replace('218','1,490'),facts))
        self.assertTrue(_number_errors('Campuses with current county drought data: 218.',facts))

    def test_automated_run_numbered_population_and_subset(self):
        facts = {
            'water.campuses_with_county_drought_data':_fact('Campuses with current county drought data',1490,'1,490'),
            'water.campuses_in_counties_with_d2_area':_fact('Campuses in counties with some D2-or-worse drought area',218),
            'water.campuses_in_counties_with_25pct_d2_area':_fact('Campuses in counties with at least 25% D2-or-worse drought area',114),
            'water.published_capacity_in_counties_with_25pct_d2_gw':_fact('Published data-center campus capacity in counties with at least 25% D2-or-worse drought',35.06158,'35.1 GW'),
            'water.quantified_withdrawal_campuses':_fact('Campuses with quantified withdrawal records',0),
            'water.quantified_consumption_campuses':_fact('Campuses with quantified consumption records',0),
            'water.quantified_use_campuses':_fact('Campuses with quantified withdrawal or consumption records',0),
        }
        text = ('Of the 1,490 campuses with current county drought data, 218 are in counties containing some D2-or-worse drought area and 114 are in counties where at least one-quarter of the area meets that threshold. '
                'Published campus capacity in those more extensively affected counties totals 35.1 GW. '
                'Yet none of the tracked campuses has a quantified withdrawal or consumption record, preventing a direct estimate of operational water demand.')
        self.assertFalse(_number_errors(text,facts))
        self.assertIn('219',_number_errors(text.replace('218','219'),facts))
        self.assertIn('1,490',_number_errors(text.replace('218','1,490'),facts))
        self.assertIn('218',_number_errors(text.replace('1,490','218'),facts))
        self.assertIn('218',_number_errors(text,{k:v for k,v in facts.items() if k!='water.campuses_in_counties_with_d2_area'}))
        self.assertIn('1,491',_number_errors(text.replace('1,490','1,491'),facts))

    def test_arithmetic_requires_identified_metrics(self):
        f={'a':_fact('Computer output growth',15.3,'15.3%'),'b':_fact('Semiconductor output growth',12,'12.0%')}
        good='Computer output growth was 15.3%, compared with semiconductor output growth of 12.0%, a gap of 3.3 percentage points.'
        self.assertFalse(_number_errors(good,f))
        self.assertTrue(_number_errors(good.replace('3.3','4.3'),f))
        self.assertTrue(_number_errors('The gap was 3.3 percentage points.',f))
        self.assertTrue(_number_errors('Computer output growth was 3.3 percentage points below semiconductor output growth.',f))

    def test_cross_domain_citations(self):
        packets={'compute':{'facts':[{'id':'compute.output',**_fact('Computer output growth',15.3,'15.3%')}]},'power':{'facts':[{'id':'power.demand',**_fact('Power demand',2.0,'2.0%')}]}}
        p={'text':'Computer output growth was 15.3%.','fact_ids':['compute.output'],'event_ids':[]}
        model=GeneratedEditorialSynthesis.model_validate({'domain_reads':[{'domain':'power','headline':p,'body':p}],'macro_read':{'headline':p,'paragraphs':[p,p]}})
        b={'findings':[{'facts':[{'fact_id':'compute.output'},{'fact_id':'power.demand'}]}],'recent_developments':[]}
        self.assertTrue(validate_editorial_synthesis(model,packets,briefing=b,candidate_domains=['power'])['passed'])
        self.assertFalse(validate_editorial_synthesis(model,packets,briefing={'findings':[]},candidate_domains=['power'])['passed'])

    def test_complete_briefing_and_lossless_wire(self):
        attempt={'editorial_briefing':{'candidate_domains':['compute'],'prior_publication':{}},'candidate_domains':['compute'],'evidence_packets':{'compute':{'facts':[{'id':f'compute.f{i}',**_fact(f'Fact {i}',i)} for i in range(20)]}},'materiality':{}}
        rows=[_event(i) for i in range(30)]
        b=build_briefing(attempt,rows)
        self.assertEqual(len(briefing_fact_ids(b)),20);self.assertEqual(len(briefing_event_ids(b)),30)
        wire=json.loads(compact_input(b))
        fm,nm=reference_maps(b)
        self.assertLess(list(wire).index('recent_developments'),list(wire).index('findings'))
        for old, compact in zip(b['findings'],wire['findings']):
            for f,r in zip(old['facts'],compact['facts']):
                self.assertEqual({**f,'fact_id':fm[f['fact_id']]},{k:v for k,v in zip(wire['fact_columns'],r) if v is not None})
        for e,r in zip(b['recent_developments'],wire['recent_developments']):
            self.assertEqual({**{k:v for k,v in e.items() if k in wire['news_columns']},'event_id':nm[e['event_id']]},{k:v for k,v in zip(wire['news_columns'],r) if v is not None})
            self.assertTrue(e.get('source_url'))
        self.assertEqual(compact_input(b),compact_input(json.loads(json.dumps(b,sort_keys=True))))
        self.assertIn('three or four',EDITORIAL_INSTRUCTIONS)
        self.assertIn('300–350 words',EDITORIAL_INSTRUCTIONS)
        self.assertIn('not a summary of every section',EDITORIAL_INSTRUCTIONS)
        self.assertIn('Write the Macro Read FIRST',EDITORIAL_INSTRUCTIONS)
        self.assertIn('Avoid conspicuous alliteration',EDITORIAL_INSTRUCTIONS)
        self.assertIn('even before its effects appear in the data',EDITORIAL_INSTRUCTIONS)
        self.assertIn('not a thesis to defend',EDITORIAL_INSTRUCTIONS)

    def test_unknown_short_references_fail_closed(self):
        attempt={'editorial_briefing':{},'candidate_domains':['compute'],'evidence_packets':{'compute':{'facts':[{'id':'compute.f',**_fact('Computer output growth',15.3,'15.3%')}]}},'materiality':{}}
        b=build_briefing(attempt,[])
        p={'text':'Computer output growth was 15.3%.','fact_ids':['F999'],'event_ids':['N999']}
        m=GeneratedEditorialSynthesis.model_validate({'macro_read':{'headline':p,'paragraphs':[p,p]},'domain_reads':[]})
        restored=decode_output(m,b)
        self.assertFalse(validate_editorial_synthesis(restored,attempt['evidence_packets'],briefing=b,candidate_domains=['compute'])['passed'])

    def test_production_generation_short_references_and_reasoning(self):
        attempt={'evidence_packets':{'compute':{'facts':[{'id':'compute.f',**_fact('Computer output growth',15.3,'15.3%')}]}},'candidate_domains':['compute']}
        b=build_briefing(attempt,[_event(1)])
        p={'text':'Computer output growth was 15.3%.','fact_ids':['F1'],'event_ids':['N1']}
        client=_Client({'macro_read':{'headline':p,'paragraphs':[p,p]},'domain_reads':[]})
        cfg=OpenAIConfig(api_key='test')
        result,meta=generate_editorial_synthesis(briefing=b,config=cfg,client=client)
        self.assertEqual(client.responses.calls,1)
        self.assertEqual(client.responses.request['reasoning'],{'effort':'medium'})
        self.assertNotIn('max_output_tokens',client.responses.request)
        self.assertEqual(list(client.responses.request['text_format'].model_json_schema()['properties']),['macro_read','domain_reads'])
        self.assertEqual(result.macro_read.headline.fact_ids,['compute.f'])
        self.assertEqual(result.macro_read.headline.event_ids,['e1'])
        self.assertEqual(meta.to_dict()['reasoning_tokens'],30)
        self.assertEqual(meta.to_dict()['non_reasoning_output_tokens'],15)
        self.assertEqual(meta.to_dict()['cached_input_tokens'],20)
        self.assertTrue(validate_editorial_synthesis(result,attempt['evidence_packets'],briefing=b,candidate_domains=['compute'])['passed'])

    def test_reasoning_controls_are_independent_without_output_limit(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {'AI_MACRO_EDITORIAL_SETTINGS_PATH':str(Path(directory)/'prefs.json'),'AI_MACRO_MODE':'developer','AI_MACRO_OPENAI_REASONING':'high','AI_MACRO_OPENAI_MAX_OUTPUT_TOKENS':'99999'}):
            self.assertEqual(load_openai_config().reasoning_effort,'medium')
            attempt={'evidence_packets':{'compute':{'facts':[{'id':'compute.f',**_fact('Computer output growth',15.3,'15.3%')}]}},'candidate_domains':['compute']}
            b=build_briefing(attempt,[_event(1)])
            p={'text':'Computer output growth was 15.3%.','fact_ids':['F1'],'event_ids':['N1']}
            for local_effort in REASONING_EFFORTS:
                save_reasoning_effort(local_effort)
                self.assertEqual(load_openai_config().reasoning_effort,local_effort)
                for workflow_effort in REASONING_EFFORTS:
                    with patch.dict(os.environ, {'AI_MACRO_MODE':'automation','AI_MACRO_OPENAI_REASONING':workflow_effort}):
                        cfg=load_openai_config()
                        self.assertEqual(cfg.reasoning_effort,workflow_effort)
                        client=_Client({'macro_read':{'headline':p,'paragraphs':[p,p]},'domain_reads':[]})
                        generate_editorial_synthesis(briefing=b,config=cfg,client=client)
                        self.assertEqual(client.responses.calls,1)
                        self.assertEqual(client.responses.request['reasoning'],{'effort':workflow_effort})
                        self.assertNotIn('max_output_tokens',client.responses.request)
                        with self.assertRaises(PermissionError):save_reasoning_effort('low')
                # Workflow execution never mutates the local saved selection.
                self.assertEqual(load_openai_config().reasoning_effort,local_effort)
                client=_Client({'macro_read':{'headline':p,'paragraphs':[p,p]},'domain_reads':[]})
                generate_editorial_synthesis(briefing=b,config=load_openai_config(),client=client)
                self.assertEqual(client.responses.request['reasoning'],{'effort':local_effort})
                self.assertNotIn('max_output_tokens',client.responses.request)
            for value in ('', 'med', 'invalid'):
                with patch.dict(os.environ, {'AI_MACRO_MODE':'automation','AI_MACRO_OPENAI_REASONING':value}):
                    self.assertEqual(load_openai_config().reasoning_effort,'medium')
            with self.assertRaises(ValueError):save_reasoning_effort('invalid')
            self.assertEqual(load_openai_config().reasoning_effort,'xhigh')
            save_reasoning_effort('medium')
            self.assertEqual(load_openai_config().reasoning_effort,'medium')

    def test_non_economic_memorial_not_news(self):
        title='Houston renames River Oaks park to honor 9-year-old killed in Camp Mystic floods'
        self.assertTrue(exclusion_reason({'title':title}))
        self.assertFalse(exclusion_reason({'title':'Floods damage power plant and interrupt data center operations'}))
        chosen,_=select_editorial_news([_event(1,title,domain='water'),_event(2)])
        self.assertEqual([e['event_id'] for e in chosen],['e2'])

    def test_bootstrap_and_cited_news_provenance(self):
        from analytics.read_service import _event_reference_index, _macro_public_read, _domain_public_read
        events=[_event(i) for i in range(8)]
        packets={'compute':{'facts':[{'id':'compute.output',**_fact('Computer output growth',15.3,'15.3%')}],
                            'references':[{'source_label':f'Metric {i}','source_url':f'https://example.com/{i}'} for i in range(6)]},
                 'power':{'facts':[], 'references':[{'source_label':'Power source','source_url':'https://example.com/power'}]}}
        context={'editorial_events':events,'events':events[:3]}
        b=build_editorial_briefing(packets,current_context=context,materiality={},prior_artifact={},candidate_domains=['compute','power'],bootstrap=True)
        self.assertTrue(json.loads(compact_input(b))['bootstrap'])
        self.assertEqual(len(b['recent_developments']),8)
        passage={'text':'Computer output growth was 15.3%.','fact_ids':['compute.output'],'event_ids':['e7']}
        model=GeneratedEditorialSynthesis.model_validate({'macro_read':{'headline':passage,'paragraphs':[passage,passage]},'domain_reads':[{'domain':'power','headline':passage,'body':passage}]})
        refs=_event_reference_index(context)
        macro=_macro_public_read(model.macro_read,packets,event_references=refs)
        self.assertEqual(len(macro['references']),7)
        self.assertTrue(any(r.get('source_url')==events[-1]['source_url'] for r in macro['references']))
        from rendering.read_markup import build_domain_read_html
        self.assertIn(events[-1]['source_url'], build_domain_read_html(macro,label='Macro Read',accent_color='#fff',macro=True))
        domain=_domain_public_read(model.domain_reads[0],packets['power'],packets=packets,event_references=refs)
        self.assertTrue(any(r.get('source_label')=='Metric 0' for r in domain['references']))

    def test_old_grounding_retained_only_as_current_discovery_lead(self):
        from loaders.current_context_registry import _curated_events, _automated_row_still_qualifies
        from loaders.current_context_grounding import GROUNDING_VERSION
        title='TSMC announces new semiconductor manufacturing investment in Arizona'
        now=pd.Timestamp('2026-12-06')
        event={**_event(1,title), 'verified_fact':title+'.', 'source_title':title,
               'source_type':'news','source_tier':'preferred','grounding_version':GROUNDING_VERSION,
               'grounding_status':'grounded','source_text_method':'trusted_publisher_headline',
               'source_text_chars':len(title),'source_evidence_hash':'fixturehash',
               'evidence_resolution_mode':'trusted_headline_metadata','qualification_tier':'A'}
        retrieved='2026-12-06T12:00:00+00:00'
        current=discovery._registry_row(event,retrieved_at=retrieved)
        old={**current,'event_id':'old','grounding_version':'older-fixture'}
        self.assertTrue(_automated_row_still_qualifies(old,grounding_version='older-fixture'))
        self.assertFalse(_automated_row_still_qualifies(old))
        expired={**old,'event_id':'expired','event_date':'2026-11-01'}
        invalid={**old,'event_id':'invalid','source_evidence_hash':''}
        with TemporaryDirectory() as directory:
            path=Path(directory)/'registry.csv'
            pd.DataFrame([old,expired,invalid]).to_csv(path,index=False)
            frame,count=discovery._merged_registry_frame({'compute':[event]},path=path,retrieved_at=retrieved,current=now)
            self.assertEqual(count,1)
            self.assertEqual(set(frame.event_id),{'old','e1'})
            frame['event_date']=pd.to_datetime(frame['event_date'])
            self.assertEqual({e['event_id'] for e in _curated_events(frame,now)},{'e1'})


if __name__=='__main__':unittest.main()
