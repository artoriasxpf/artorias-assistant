import json

import pytest

from artorias_shared.cur.contracts import Action, Decision, Observation, Receipt
from artorias_shared.cur.history import ContextTooLarge, History, render


def append(history, kind, text, assessment=None):
    seq = str(len(history.turns)+1)
    decision = Decision(kind='act', action={'type':kind,'surface_id':'window'},
                        reason='inspect',assessment=assessment)
    history.assess(decision)
    obs = Observation(observation_id='o'+seq,surface_id='window',epoch=1,url='',text=text)
    history.append(decision, Receipt(action_id=seq,execution='returned',observation=obs))


def payload(history, limit):
    request = {'messages':[{}, {'content':[{}]}]}
    data = {'observation':history.turns[-1].receipt.observation.model_dump()}
    render(data, history.turns, request, limit)
    return json.loads(request['messages'][1]['content'][0]['text'])


def test_waits_keep_original_action_and_reduction_only_changes_wire():
    h = History()
    append(h,'observe','原始'*2000)
    for _ in range(5):
        append(h,'wait','loading'*2000)
    assert h.pending_id == '1'
    with pytest.raises(ContextTooLarge):
        payload(h,5000)
    with pytest.raises(ValueError,match='Missing'):
        append(h,'observe','x')
    append(h,'observe','latest',dict(status='achieved',conclusion='ready'))
    assert h.pending_id == '7'
    full = payload(h,100_000)
    assert len(full['history']) == 7
    assert full['history'][0]['assessed_after'] == '6'
    assert full['history'][1]['observation']['text'] == 'loading'*2000
    assert payload(h,20000)['history'][0]['observation']['text'] == '原始'*2000
    small = payload(h,5000)
    first, marker, last = small['history']
    assert first['observation'] == {'truncated':True,'observation_id':'o1'}
    assert first['assessment'] == dict(action_id='1', status='achieved', conclusion='ready')
    assert marker == {'truncated':'waits','count':5,'after':'1'}
    assert last['observation']['ref'] == 'observation' and small['observation']['text']=='latest'
    assert payload(h,100_000)==full


def test_duration_only_for_wait_and_legacy_check_is_optional():
    assert Action(type='wait',surface_id='window',value='ready').duration_ms is None
    for duration in [100,10000]:
        assert Action(type='wait',surface_id='window',duration_ms=duration)
    for duration in [99,10001,False,0.5]:
        with pytest.raises(ValueError):
            Action(type='wait',surface_id='window',duration_ms=duration)
    for kind in ['type_text','select']:
        with pytest.raises(ValueError):
            Action(type=kind,surface_id='window',observation_id='o1',target={'kind':'element','element_ref':'e1'})
    with pytest.raises(ValueError):
        Action(type='observe',surface_id='window',duration_ms=250)


def test_qwen_window_and_visual_reserve():
    from artorias_shared.cur.history import INPUT_TOKENS
    assert INPUT_TOKENS == 848_928
    h = History()
    append(h,'observe','中'*450_000)
    append(h,'observe','current',dict(status='achieved',conclusion='ready'))
    request = {'messages':[{}, {'content':[{}]}]}
    data = {'observation':h.turns[-1].receipt.observation.model_dump()}
    render(data,h.turns,request)
    assert '中'*450_000 in request['messages'][1]['content'][0]['text']
    render(data,h.turns,request,image_count=1)
    assert json.loads(request['messages'][1]['content'][0]['text'])['history'][0]['observation']['truncated']
    # Protected evidence may exceed the high watermark but never the hard cap.
    append(h,'wait','中'*500_000)
    assert payload(h,INPUT_TOKENS)['observation']['text']=='中'*500_000
    append(h,'wait','中'*100_000)
    with pytest.raises(ContextTooLarge,match='tokens'):
        payload(h,INPUT_TOKENS)
