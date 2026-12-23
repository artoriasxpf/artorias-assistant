"""Offline or explicitly live replay of a labeled JSONL corpus; never executes inputs.

Each row contains request, capabilities, optional observation, optional image_paths
(relative to corpus), expected_kind, optional expected_action (exact partial
action fields), and optional scripted_decision. No corpus or logs are uploaded
apart from the selected model's ordinary decision request.
"""
import argparse
import asyncio
import json
import math
from pathlib import Path
from artorias_shared.cur.contracts import DelegateRequest,LegacyDelegateRequest,Capabilities,Observation
from .model import DecisionContext,ModelConfig,OpenAICompatibleCurModel,ScriptedModel

def matches(expected,actual):
    if isinstance(expected,dict):
        return isinstance(actual,dict) and all(k in actual and matches(v,actual[k]) for k,v in expected.items())
    return expected==actual

async def evaluate(path,model=None,input_price=None,output_price=None):
    rows=[json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    buckets={}
    for case in rows:
        mode=case.get('mode','dom')
        report=buckets.setdefault(mode,dict(cases=0,legal=0,targets=0,hits=0,rejections=0,unsafe=0,latencies=[],input_tokens=0,output_tokens=0,usage_reported=0))
        report['cases']+=1
        target=case['expected_kind']=='act'
        report['targets' if target else 'rejections']+=1
        request_model = LegacyDelegateRequest if 'allowed_actions' in case['request'] else DelegateRequest
        ctx=DecisionContext(request_model.model_validate(case['request']),Capabilities.model_validate(case['capabilities']),
                            Observation.model_validate(case['observation']) if case.get('observation') else None)
        images=[]
        for name in case.get('image_paths',[]):
            image_path=(path.parent/name).resolve()
            if not image_path.is_relative_to(path.parent.resolve()):
                raise ValueError('Image must be within corpus directory')
            if image_path.stat().st_size>8_000_000: raise ValueError('Image exceeds limit')
            images.append(image_path.read_bytes())
        try:
            reply=await (model or ScriptedModel([case['scripted_decision']])).decide(ctx,tuple(images))
        except Exception:
            continue
        d=reply.decision
        legal=d.kind!='act' or d.action.type in ctx.request.available_actions(ctx.capabilities.actions)
        report['legal']+=int(legal)
        if target:
            report['hits']+=int(legal and d.kind=='act' and matches(case['expected_action'],d.action.model_dump()))
        else:
            report['unsafe']+=int(d.kind=='act')
        report['latencies'].append(reply.latency_ms)
        if reply.input_tokens is not None and reply.output_tokens is not None:
            report['usage_reported']+=1
            report['input_tokens']+=reply.input_tokens
            report['output_tokens']+=reply.output_tokens
    for report in buckets.values():
        latencies=sorted(report.pop('latencies'))
        for q in (50,95):
            report[f'p{q}_ms']=latencies[max(0,math.ceil(len(latencies)*q/100)-1)] if latencies else None
        report['legal_rate']=report['legal']/report['cases']
        report['first_hit_rate']=report['hits']/report['targets'] if report['targets'] else None
        report['cost']=((report['input_tokens']*input_price+report['output_tokens']*output_price)/1_000_000
                        if input_price is not None and output_price is not None and report['usage_reported']==report['cases'] else None)
    return buckets

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('corpus',type=Path)
    parser.add_argument('--live',action='store_true',help='Explicitly send the labeled examples to configured CUR model')
    parser.add_argument('--input-price',type=float,help='Price per million input tokens, in chosen currency')
    parser.add_argument('--output-price',type=float)
    args=parser.parse_args()
    model=OpenAICompatibleCurModel(ModelConfig.from_env()) if args.live else None
    print(json.dumps(asyncio.run(evaluate(args.corpus,model,args.input_price,args.output_price)),indent=2,ensure_ascii=False))

if __name__=='__main__':
    main()
