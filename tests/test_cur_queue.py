import asyncio
import time
from types import SimpleNamespace
import pytest
from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker,Outcome
from artorias_shared.cur.contracts import Delegation,Receipt,Capabilities,CurResult
from artorias_shared.cur.model import ScriptedModel

def job():
    return Delegation(delegation_id='d',owner='o',session_id='s',run_id='r',task_id='t',unit_id='u',
        step_key='step',call_id='call',device_id='device',workspace_id='w',expires_at=int(time.time()*1000)+60000,
        request={'surface':{'kind':'browser','url':'https://example.com'},'goal':'read','success_criteria':['read']})

def test_idempotency_and_recovery(tmp_path):
    q=DeviceQueue(tmp_path/'cur.sqlite')
    d=job()
    for _ in range(100): q.submit(d)
    claimed,epoch=q.claim()
    assert claimed==d and q.claim() is None
    q.reserve(d,epoch,action='open')
    restarted=DeviceQueue(q.path)
    restarted.recover()
    assert restarted.claim() is None
    assert CurResult.model_validate_json(restarted.get('d')['result']).status=='needs_reconciliation'
    with restarted.tx() as db:
        assert db.execute('SELECT status FROM cur_actions').fetchone()[0]=='unknown'
    with pytest.raises(ValueError): restarted.submit(d.model_copy(update={'owner':'other'}))

def test_worker_scope_budget_and_terminal(tmp_path):
    class Driver:
        capabilities=Capabilities(surfaces=['browser'],actions=['open','click'],modes=['dom'])
        actions=[]
        async def execute(self,job,epoch,seq,action):
            self.actions.append(action.type)
            return Outcome(Receipt(action_id=str(seq),execution='returned'))
        async def close(self,job): pass
    q=DeviceQueue(tmp_path/'cur.sqlite')
    d=job()
    q.submit(d)
    driver=Driver()
    model=ScriptedModel([{'kind':'act','reason':'read','action':{'type':'open','url':'https://example.com'}},
                         {'kind':'act','reason':'bad','assessment':dict(status='uncertain',conclusion='No snapshot'),'action':{'type':'click','surface_id':'tab','observation_id':'unknown','target':{'kind':'element','element_ref':'e1'}}}])
    worker=CurWorker(q,model,driver,lambda _:True)
    asyncio.run(worker.execute(*q.claim()))
    result=CurResult.model_validate_json(q.get('d')['result'])
    assert result.status=='blocked' and driver.actions==['open'] and result.actions==1 and result.decisions==2

def test_cancellation_while_model_decides(tmp_path):
    live=[True]
    driver=SimpleNamespace(capabilities=Capabilities(surfaces=['browser'],actions=['open'],modes=['dom']))
    async def close(job): pass
    driver.close=close
    def decision(_):
        live[0]=False
        return {'kind':'act','reason':'read','action':{'type':'open','url':'https://example.com'}}
    q=DeviceQueue(tmp_path/'cur.sqlite')
    q.submit(job())
    asyncio.run(CurWorker(q,ScriptedModel([decision]),driver,lambda _:live[0]).execute(*q.claim()))
    assert CurResult.model_validate_json(q.get('d')['result']).status=='cancelled'
    assert q.get('d')['actions']==0


def test_invalid_worker_decision_records_safe_diagnostic(tmp_path):
    driver = SimpleNamespace(capabilities=Capabilities(surfaces=['browser'], actions=['open'], modes=['dom']))

    async def close(job):
        pass

    driver.close = close
    queue = DeviceQueue(tmp_path / 'cur.sqlite')
    delegation = job()
    delegation.limits.decisions=2
    queue.submit(delegation)
    def invalid_retry(context):
        assert 'action: Field required' in context.correction
        return {'kind': 'act', 'reason': 'PRIVATE_MODEL_TEXT'}
    model = ScriptedModel([{'kind': 'act', 'reason': 'PRIVATE_MODEL_TEXT'}, invalid_retry])
    asyncio.run(CurWorker(queue, model, driver, lambda _: True).execute(*queue.claim()))
    terminal, events = queue.snapshot(delegation.delegation_id, 0)
    assert CurResult.model_validate_json(terminal).status == 'failed'
    assert [item['kind'] for item in events] == ['cur.started', 'cur.model.started', 'cur.model.failed', 'cur.model.started', 'cur.model.failed']
    assert 'ValidationError' in events[-1]['payload']
    assert '"path": "action"' in events[-1]['payload']
    assert 'PRIVATE_MODEL_TEXT' not in events[-1]['payload']


def test_desktop_wait_then_bind_assessment_without_replay(tmp_path):
    from artorias_shared.cur.contracts import Observation, DelegateRequest

    calls = []
    class Driver:
        capabilities = Capabilities(surfaces=['desktop'], actions=['observe','wait'], modes=['visual'])
        async def initial(self,job,epoch):
            return Observation(observation_id='first',surface_id='window',epoch=epoch,url=''),()

        async def execute(self, job, epoch, seq, action):
            calls.append(action.type)
            obs = Observation(observation_id=str(seq),surface_id='window',epoch=epoch,url='')
            return Outcome(Receipt(action_id=str(seq),execution='returned',observation=obs))

        async def close(self, job):
            pass

    request = DelegateRequest(surface={'kind':'desktop','app_id':'fixture'},goal='inspect',
                              success_criteria=['ready'])
    q = DeviceQueue(tmp_path/'desktop.sqlite')
    q.submit(job().model_copy(update={'request':request}))
    def finish(ctx):
        assert ctx.pending_action_id == '1' and ctx.observation.observation_id == '2'
        assert len(ctx.history)==2 and ctx.history[0].assessment is None
        return dict(kind='done', reason='ready', assessment=dict(status='achieved', conclusion='ready'))

    model = ScriptedModel([
        dict(kind='act',reason='inspect',action=dict(type='observe',surface_id='window')),
        dict(kind='act',reason='loading',action=dict(type='wait',surface_id='window',duration_ms=100)),
        finish])
    asyncio.run(CurWorker(q,model,Driver(),lambda _:True).execute(*q.claim()))
    result = CurResult.model_validate_json(q.get('d')['result'])
    assert result.status=='candidate_done' and result.decisions==3
    assert calls == ['observe','wait']
    _, events = q.snapshot('d', 0)
    import json
    assert json.loads(events[-1]['payload'])['assessment']['action_id']=='1'


def test_missing_action_field_retries_and_runs_corrected_action_once(tmp_path):
    used = []

    class Driver:
        capabilities = Capabilities(surfaces=['browser'], actions=['open'], modes=['dom'])

        async def execute(self, job, epoch, seq, action):
            used.append(action.type)
            return Outcome(Receipt(action_id=str(seq), execution='returned'))

        async def close(self, job):
            pass

    def repair(context):
        assert 'action.url: Field required' in context.correction
        assert not used
        return dict(kind='act', reason='open', action=dict(type='open', url='https://example.com'))

    q = DeviceQueue(tmp_path/'cur.sqlite')
    q.submit(job())
    model = ScriptedModel([
        dict(kind='act', reason='open', action=dict(type='open')),
        repair,
        dict(kind='blocked', reason='stop', assessment=dict(status='uncertain', conclusion='No observation')),
    ])
    asyncio.run(CurWorker(q, model, Driver(), lambda _: True).execute(*q.claim()))
    assert used == ['open']
    assert q.get('d')['decisions'] == 3


@pytest.mark.parametrize(('kind', 'status', 'execution'), [
    ('observe', 'blocked', 'not_executed'),
    ('open', 'needs_reconciliation', 'unknown'),
])
def test_browser_error_reaches_result_with_correct_execution_state(tmp_path, kind, status, execution):
    from artorias_local_app.cur_browser import BrowserCurDriver
    from artorias_shared.browser import BrowserError
    import json

    reason = 'browser_session_not_created; use browser_open with an allowed URL first'
    if kind == 'open':
        reason = 'browser_navigation_failed; timed out'

    class BrowserDriver:
        async def initial_cur(self,*args):
            return dict(tab_id='tab',url='about:blank',title='',text='',elements=[],observation_id='initial'),()
        async def observe(self, *args):
            raise BrowserError(reason)

        async def navigation_approval(self, *args):
            return None

        async def open(self, *args, **kwargs):
            raise BrowserError(reason)

        async def close_scope(self, *args):
            pass

        async def resume_cur(self, *args, **kwargs):
            return None

        async def park_cur(self, *args):
            pass

    adapter = BrowserCurDriver(SimpleNamespace(driver=BrowserDriver()), None)
    adapter.live = lambda _: True
    action = dict(type='observe', surface_id='tab') if kind == 'observe' else dict(type='open', url='https://example.com')
    q = DeviceQueue(tmp_path/'cur.sqlite')
    q.submit(job())
    def reconsider(context):
        assert context.recovery['error_type']=='browser_session_not_created'
        return dict(kind='blocked',reason=reason)
    asyncio.run(CurWorker(q, ScriptedModel([dict(kind='act', reason='test', action=action), reconsider]),
                         adapter, adapter.live).execute(*q.claim()))
    terminal, events = q.snapshot('d', 0)
    result = CurResult.model_validate_json(terminal)
    assert (result.status, result.reason) == (status, reason)
    receipt = json.loads(next(e['payload'] for e in events if e['kind']=='cur.action.finished'))
    if kind=='observe':
        assert receipt['status']=='returned'
        assert q.steps('d')[0]['status']=='sample_failed'
    else:
        assert (receipt['status'], receipt['error']) == (execution, reason)


def test_cur_runs_driver_action_outside_old_default_list(tmp_path):
    calls = []

    class Driver:
        capabilities = Capabilities(surfaces=['browser'], actions=['open', 'close'], modes=['dom'])

        async def execute(self, job, epoch, seq, action):
            calls.append(action.type)
            return Outcome(Receipt(action_id=str(seq), execution='returned'))

        async def close(self, job):
            pass

    queue = DeviceQueue(tmp_path/'cur.sqlite')
    queue.submit(job())
    model = ScriptedModel([
        dict(kind='act', reason='Close tab', action=dict(type='close', surface_id='tab')),
        dict(kind='blocked', reason='Stop', assessment=dict(status='achieved', conclusion='Tab closed')),
    ])
    asyncio.run(CurWorker(queue, model, Driver(), lambda _: True).execute(*queue.claim()))
    assert calls == ['close']
