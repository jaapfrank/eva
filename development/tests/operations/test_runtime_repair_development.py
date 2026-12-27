"""Finite host handoff state machine; synthetic work receipts, no model or install."""
from copy import deepcopy
import hashlib
from types import SimpleNamespace

import pytest

from eva.contracts.canonical_json import canonical_sha256
from eva.operations.runtime_repair_development import RuntimeRepairDevelopment
from eva.operations.runtime_repair_target import RuntimeRepairTargets, repair_services

BASELINE='def example(value):\n    return value.strip()\n'
CANDIDATE="def example(value):\n    return '' if value is None else value.strip()\n"
PATH='application/example.py'


@pytest.fixture
def flow(tmp_path,request):
    repair_role=getattr(request,'param',None)
    source_sha=hashlib.sha256(BASELINE.encode()).hexdigest()
    binding={'contract':'EvaCurrentRepairBinding/v1','incident_id':'self-repair:'+'a'*64,
        'incident_event_sha256':'b'*64,'scope_sha256':'c'*64,'mandate_sha256':'d'*64,
        'source_sha256':'e'*64,'intent_id':'personal-interest:'+'f'*64,
        'observation':{'error_type_sha256':hashlib.sha256(b'builtins.AttributeError').hexdigest(),
            'frames':[{'path':PATH,'function':'example:2','source_sha256':source_sha}]}}
    primary='work:eva-initiative:'+'f'*64
    meta={'contract':'EvaRuntimeRepairWorkMetadata/v1','incident_id':binding['incident_id'],
        'task_id':primary,'state':'call_started','role':None,'work_succeeded':False,'usage_measured':False}
    calls=[];metadata={primary:meta};inputs={};published=[];holder={};seeded=[]
    class Runtime:
        def repair_call(self,action,*,incident_id,**kwargs):
            calls.append((action,deepcopy(kwargs)))
            assert incident_id==binding['incident_id']
            if action=='binding':return deepcopy(binding)
            if action in {'work_metadata','stage_metadata'}:return deepcopy(metadata[kwargs['task_id']])
            if action=='record_waiting':return {'state':'waiting_for_repair','installed':False}
            if action=='admit_assessment':
                key=('1' if kwargs['role']=='original_behavior_oracle' else '2')*64
                task='work:eva-initiative:'+key
                metadata.setdefault(task,{**meta,'task_id':task,'role':kwargs['role'],
                    'target_id':kwargs['target_id'],'candidate_sha256':kwargs['candidate_sha256'],
                    'comparison_sha256':kwargs['comparison_sha256']})
                return {'status':'adopted','intent_id':'personal-interest:'+key}
            raise AssertionError(action)
    runtime=Runtime()
    config_hash=('9'*64 if repair_role is None else canonical_sha256({
        'top':{'volumes':{'retained':{'name':'unchanged-retained'}}},
        'service':{'volumes':[{'type':'volume','source':'retained','target':'/data'}]}}))
    targets=RuntimeRepairTargets(tmp_path/'targets',binding=lambda _:deepcopy(binding),
        installation=lambda:{role:{'image':'sha256:'+str(i)*64,'configuration_sha256':config_hash}
            for i,role in enumerate(('core','delegated-work-worker'),1)},
        source=lambda image,_:BASELINE.encode() if repair_role is None or image=='sha256:'+
            ('1' if repair_role=='core' else '2')*64 else None,
        criteria=lambda scope:holder['controller'].criteria(scope))
    target=targets.resolve(binding['incident_id']);identity=target['target_id']
    candidate={'contract':'EvaRuntimeRepairCandidate/v1','target_id':identity,'diagnosis':'Missing optional input',
        'files':[{'path':PATH,'baseline_sha256':source_sha,'candidate_sha256':hashlib.sha256(CANDIDATE.encode()).hexdigest(),
            'candidate_content':CANDIDATE}]}
    oracle={'contract':'EvaIndependentRuntimeRepairCases/v1','target_id':identity,'original_case_id':'original',
        'cases':[{'id':'original','driver_source':'from eva.application.example import example\ndef run(): return example(None)\n','expected':{'kind':'value','value':''}},
                 {'id':'normal','driver_source':'from eva.application.example import example\ndef run(): return example(" x ")\n','expected':{'kind':'value','value':'x'}}]}
    review={'contract':'EvaIndependentRuntimeRepairReview/v1','target_id':identity,
        'candidate_sha256':canonical_sha256(candidate),'comparison_sha256':None,
        'decision':'reject','behavioral_reason':'The synthetic fixture does not prove original behavior.','findings':[]}
    class Artifacts:
        def seed_sources(self,meta,target,*,source):
            assert set(target['sources'])=={PATH}
            image=target['installation'][repair_services(target)[0]]['image']
            assert hashlib.sha256(source(image,PATH)).hexdigest()==target['sources'][PATH]
            seeded.append(meta['task_id'])
        def read(self,meta,name,**kwargs):return deepcopy({'candidate.json':candidate,'oracle.json':oracle,'review.json':review}[name])
        def seed_review(self,meta,offered):inputs[meta['task_id']]=deepcopy(offered)
    class Evaluator:
        def evaluate(self,identity,offered):
            assert offered==candidate
            return {'contract':'EvaRuntimeRepairComparison/v1','target_id':identity,
                'candidate_sha256':canonical_sha256(candidate),'criteria_sha256':targets.current(identity)['criteria']['sha256'],
                'state':'awaiting_independent_review','expected_outcomes_outside_candidate':True,
                'installed':False,'semantic_improvement_verified':False,
                **({'services':{repair_role:{}}} if repair_role is not None else {})}
    class Publisher:
        def publish_repair(self,*args):published.append(args);raise AssertionError('rejected review cannot publish')
    controller=RuntimeRepairDevelopment(tmp_path/'handoffs',runtime=runtime,targets=targets,
        evaluator=Evaluator(),artifacts=Artifacts(),publisher=Publisher(),applications=SimpleNamespace(),
        scope_sha256=binding['scope_sha256'],start=False)
    holder['controller']=controller
    request={'incident_id':binding['incident_id'],'task_id':primary,'request_id':'8'*64,'scope_sha256':binding['scope_sha256']}
    yield SimpleNamespace(**locals())
    controller.close()
