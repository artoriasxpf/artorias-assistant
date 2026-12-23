import pytest

from artorias_shared.cur.contracts import Action, Decision, Observation, Receipt
from artorias_shared.cur.history import History


def append(history, kind, text, assessment=None):
    seq = str(len(history.turns)+1)
    decision = Decision(kind='act', action={'type':kind,'surface_id':'window'},
                        reason='inspect',assessment=assessment)
    history.assess(decision)
    obs = Observation(observation_id='o'+seq,surface_id='window',epoch=1,url='',text=text)
    history.append(decision, Receipt(action_id=seq,execution='returned',observation=obs))


def test_waits_keep_original_action():
    h = History()
    append(h, 'observe', 'original')
    for _ in range(5):
        append(h, 'wait', 'loading')
    assert h.pending_id == '1'
    with pytest.raises(ValueError, match='Missing'):
        append(h, 'observe', 'x')
    append(h, 'observe', 'latest', dict(status='achieved', conclusion='ready'))
    assert h.pending_id == '7'
    assert h.turns[0].assessed_after == '6'
    assert h.turns[0].assessment.status == 'achieved'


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
