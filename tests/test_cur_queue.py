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
                         {'kind':'act','reason':'bad','action':{'type':'click','surface_id':'tab','observation_id':'unknown','target':{'kind':'element','element_ref':'e1'}}}])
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
