import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker, Outcome
from artorias_shared.cur.contracts import Capabilities, CurResult, Decision, Observation, Receipt, decision_schema
from artorias_shared.cur.model import ScriptedModel
from artorias_runtime.tools.schemas.work import UnitSpec
from test_cur_queue import job


class Driver:
    capabilities=Capabilities(surfaces=['browser'],actions=['open','click','observe','wait','scroll'],modes=['dom'])
    def __init__(self,*outcomes):
        self.calls=[]
        self.outcomes=iter(outcomes)

    async def execute(self,job,epoch,seq,action):
        self.calls.append(action.type)
        status,detail=next(self.outcomes,('returned',''))
        obs=Observation(surface_id='tab',observation_id=f'o{seq}',epoch=epoch,url='https://example.com')
        return Outcome(Receipt(action_id=f'a{seq}',execution=status,detail=detail,
                               observation=obs if status=='returned' else None))

    async def close(self,job):
        pass


def act(kind,**args):
    return dict(kind='act',reason='test',action=dict(type=kind,**args))


def assessed(decision):
    return dict(decision,assessment=dict(status='achieved',conclusion='observed'))


OPEN=act('open',url='https://example.com')
OBS=act('observe',surface_id='tab')
DONE=assessed(dict(kind='done',reason='observed'))
TARGET=dict(kind='element',element_ref='e1')


def setup(tmp_path,steps=256):
    q=DeviceQueue(tmp_path/'cur.sqlite')
    d=job()
    d.dispatch='execution_unit'
    d.call_id='unit-u'
    d.limits.decisions=steps
    q.submit(d)
    return q


def run(q,driver,decisions):
    model=ScriptedModel(decisions)
    asyncio.run(CurWorker(q,model,driver,lambda _:True).execute(*q.claim()))
    return model


def test_correct_bad_fields_and_json_locally(tmp_path):
    q=setup(tmp_path)
    driver=Driver()
    def bad_json(ctx):
        Decision.model_validate_json('{')
    def fix(ctx):
        assert ctx.pending_action_id=='a1' and ctx.observation.observation_id=='o1'
        assert ctx.recovery['action_type']=='scroll'
        assert 'target' not in ctx.recovery['allowed_fields']
        assert 'action.target' in ctx.correction
        return assessed(act('scroll',surface_id='tab',observation_id='o1',amount=80))
    model=run(q,driver,[OPEN,bad_json,act('scroll',surface_id='tab',observation_id='o1',amount='wrong'),
                         act('scroll',surface_id='tab',observation_id='o1',amount=20,target=TARGET),fix,DONE])
    assert driver.calls==['open','scroll']
    assert len(model.observations)==6
    assert CurResult.model_validate_json(q.get('d')['result']).status=='candidate_done'


def test_driver_refresh_then_replan(tmp_path):
    q=setup(tmp_path)
    driver=Driver(('returned',''),('not_executed','target_obscured; blocked by overlay'))
    def inspect(ctx):
        assert ctx.observation is None and ctx.recovery['error_type']=='target_obscured'
        return OBS
    run(q,driver,[OPEN,assessed(act('click',surface_id='tab',observation_id='o1',target=TARGET)),
                  inspect,DONE])
    assert driver.calls==['open','click','observe']
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_transient_provider_error_and_failed_read(tmp_path):
    q=setup(tmp_path)
    def limited(ctx):
        raise httpx.HTTPStatusError('limited', request=httpx.Request('POST','https://example.com'),
                                    response=httpx.Response(429))
    driver=Driver(('not_executed','browser_observation_failed; timeout'))
    run(q,driver,[limited,OBS,OBS,DONE])
    assert driver.calls==['observe','observe']
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_budget_resume_same_job_and_restore_progress(tmp_path):
    q=setup(tmp_path,2)
    driver=Driver()
    run(q,driver,[OPEN,assessed(OBS)])
    paused=q.paused('d')
    assert paused['reason']=='budget' and q.claim() is None
    q=DeviceQueue(q.path)
    q.recover()
    assert q.paused('d')==paused
    q.respond('d',paused['request_id'],True)
    with pytest.raises(ValueError):
        q.respond('d',paused['request_id'],True)
    def restored(ctx):
        assert ctx.observation is None and ctx.progress[-1]['type']=='observe'
        return OBS
    run(q,driver,[restored,DONE])
    assert driver.calls==['open','observe','observe']
    assert q.get('d')['decisions']==4 and q.get('d')['epoch']==2
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_crash_safe_reclaim_and_unknown_input_no_replay(tmp_path):
    q=setup(tmp_path)
    d,epoch=q.claim()
    q.reserve(d,epoch)
    q.recover()
    d,new=q.claim()
    assert new>epoch
    with pytest.raises(ValueError):
        q.reserve(d,epoch,action='click')
    q.reserve(d,new,action='click')
    q.recover()
    pause=q.paused('d')
    assert pause['reason']=='reconcile'
    q.respond('d',pause['request_id'],True)
    driver=Driver()
    run(q,driver,[OPEN,OBS,assessed(act('click',surface_id='tab',observation_id='o2',target=TARGET)),DONE])
    assert driver.calls==['observe']
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_handoff_parks_without_terminal_and_decline_cancels(tmp_path):
    q=setup(tmp_path)
    run(q,Driver(),[OPEN,assessed(dict(kind='handoff',reason='user needed'))])
    paused=q.paused('d')
    assert paused['reason']=='handoff' and q.get('d')['result'] is None
    q.respond('d',paused['request_id'],False)
    assert json.loads(q.get('d')['result'])['status']=='cancelled'


def test_schema_projection_and_executor_boundaries():
    schema=decision_schema(['click','scroll','download','observe'],['dom'])
    defs=schema['$defs']
    assert set(defs['Scroll']['properties'])=={'type','surface_id','observation_id','amount'}
    assert defs['Scroll']['additionalProperties'] is False
    assert 'PointTarget' not in defs and 'Wait' not in defs
    assert defs['Transfer']['properties']['type']['enum']==['download']
    assert 'PointTarget' in decision_schema(['click'],['hybrid'],points=True)['$defs']
    args=dict(key='browser',goal='collect',output='facts')
    scope=dict(surface=dict(kind='browser',url='https://example.com'))
    with pytest.raises(ValidationError):
        UnitSpec(**args,computer_use=scope)
    with pytest.raises(ValidationError):
        UnitSpec(**args,executor_type='computer_use',computer_use=scope,tool_groups=['execution'])
    assert UnitSpec(**args,executor_type='computer_use',computer_use=scope).tool_groups==['computer_use']


def test_draft_compiles_mixed_browser_and_analysis():
    from artorias_runtime.tasks.plan_draft import PlanDraft
    step=dict(key='s',step_spec=dict(goal='collect and analyze',constraints=[],criteria=[],
              local_reviews=[],criterion_refs=[],wait_for=[]),depends_on=[],input_locations=[],
              allowed_tool_groups=['computer_use','project_read'],
              work_proposal=dict(units=[
                  dict(key='collect',goal='Inspect site',output='Facts',executor_type='computer_use',
                       computer_use=dict(surface=dict(kind='browser',url='https://example.com'))),
                  dict(key='report',goal='Analyze',output='Summary',depends_on=['collect'])],combine='Report'))
    draft=PlanDraft(kind='tasks',question='',tasks=[dict(relation='new',steps=[step],
                    initial_requirements=dict(goal='collect and analyze',constraints=[],criteria=[]))])
    units=draft.compile().items[0].work_proposal.units
    assert [unit.executor_type for unit in units]==['computer_use','main_agent']
    assert units[1].depends_on==['collect']


def test_old_evidence_cannot_finish_resumed_job(tmp_path):
    q=setup(tmp_path)
    driver=Driver()
    run(q,driver,[OPEN,assessed(dict(kind='handoff',reason='login'))])
    q.respond('d',q.paused('d')['request_id'],True)
    model=run(q,driver,[DONE,OBS,DONE])
    assert 'fresh observation' in model.observations[1][0].correction
    assert driver.calls==['open','observe']
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_bad_observation_receipt_recovered(tmp_path):
    class BrokenRead(Driver):
        async def execute(self,*args):
            if not self.calls:
                self.calls.append('invalid')
                return None
            return await super().execute(*args)
    driver=BrokenRead()
    q=setup(tmp_path)
    run(q,driver,[OBS,OBS,DONE])
    assert driver.calls==['invalid','observe']
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_unknown_write_forces_readonly_even_after_repair(tmp_path):
    q=setup(tmp_path)
    driver=Driver(('returned',''),('unknown','timeout'))
    click=act('click',surface_id='tab',observation_id='o1',target=TARGET)
    run(q,driver,[OPEN,assessed(click)])
    pause=q.paused('d')
    assert pause['reason']=='reconcile'
    q.respond('d',pause['request_id'],True)
    def inspect(ctx):
        assert 'click' not in ctx.actions() and 'open' not in ctx.actions()
        return OBS
    run(q,driver,[DONE,act('wait',target=TARGET),inspect,DONE])
    assert driver.calls==['open','click','observe','observe']
    assert json.loads(q.get('d')['result'])['status']=='candidate_done'


def test_sensitive_field_pauses_in_place(tmp_path):
    q=setup(tmp_path)
    driver=Driver(('returned',''),('not_executed','sensitive_element; use browser_handoff'))
    run(q,driver,[OPEN,assessed(act('click',surface_id='tab',observation_id='o1',target=TARGET))])
    assert q.paused('d')['reason']=='handoff'
    assert q.get('d')['result'] is None
