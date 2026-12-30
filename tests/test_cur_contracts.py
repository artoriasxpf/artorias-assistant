from types import SimpleNamespace
import pytest
from pydantic import ValidationError
from artorias_shared.cur.contracts import Action, Decision, DelegateRequest, LegacyDelegateRequest
from artorias_runtime.tools.policy import step_tools


def click():
    return dict(type='click',surface_id='tab',observation_id='obs',target={'kind':'element','element_ref':'e1'})


def test_decision_single_action_and_scope():
    assert Decision(kind='act',action=click(),reason='read').action.target.element_ref=='e1'
    for data in [dict(kind='act',action=[click()],reason='bad'),
                 dict(kind='done',action=click(),reason='bad'),
                 dict(kind='act',action=click(),reason='bad',owner='spoof')]:
        with pytest.raises(ValidationError):
            Decision.model_validate(data)
    for args in [dict(click(),url='https://evil.test'),dict(click(),observation_id=None),
                 dict(click(),target={'kind':'point','x':1001,'y':0})]:
        with pytest.raises(ValidationError):
            Action.model_validate(args)


def test_delegate_file_scope_and_groups():
    args=dict(surface={'kind':'browser','url':'https://example.com'},goal='read',success_criteria=['title'])
    request = DelegateRequest(**args, capture_paths=['frame.png'])
    driver_actions = ['list_surfaces', 'observe', 'click', 'capture', 'download']
    assert request.available_actions(driver_actions) == ['list_surfaces', 'observe', 'click', 'capture']
    legacy = LegacyDelegateRequest(**args, allowed_actions=['observe'])
    assert legacy.available_actions(driver_actions) == ['observe']
    assert 'allowed_actions' not in DelegateRequest.model_json_schema()['properties']
    with pytest.raises(ValidationError):
        DelegateRequest(**args,owner='alice')
    with pytest.raises(ValidationError):
        DelegateRequest(**args,allowed_actions=['upload'])
    with pytest.raises(ValidationError):
        DelegateRequest(**args,download_paths=['../secret'])
    tools=[SimpleNamespace(name=n) for n in ('delegate_computer_use','browser_open','project_read')]
    assert [t.name for t in step_tools(tools,['computer_use'])]==['delegate_computer_use']
    assert [t.name for t in step_tools(tools,['project_read'])]==['project_read']
