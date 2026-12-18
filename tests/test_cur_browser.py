"""Local Main Agent -> durable CUR queue -> real Chromium -> Main Agent."""
import asyncio
import json
import pytest
from test_browser_use import browser,website
from test_general_execution import Model,call
from task_fixtures import plan_item,finish_message
from artorias_runtime.tasks.models import Plan
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_local_app.bootstrap import create_engine,build_registry
from artorias_runtime.tools.browser import BrowserService
from artorias_runtime.workspace.factory import WorkspaceFactory
from artorias_local_app.cur_browser import BrowserCurAuthorization,BrowserCurDriver
from artorias_runtime.cur.service import CurService
from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker
from artorias_shared.cur.model import ModelConfig,ScriptedModel

@pytest.mark.parametrize('real,publish_capture',[(False,False),(False,True),(True,False)],ids=['simulated-driver','explicit-capture','chromium'])
def test_main_cur_browser_roundtrip(tmp_path,website,monkeypatch,real,publish_capture):
    monkeypatch.delenv('ARTORIAS_CUR_ENABLED',raising=False)
    url,other,hits=website
    store=Store(tmp_path/'app.sqlite')
    sid=store.session()
    rid=store.submit(sid,'Inspect page','request')['id']
    args={'surface':{'kind':'browser','url':url},'goal':'Change fixture state','success_criteria':['changed'],
          'allowed_actions':['open','observe','click','wait']}
    if publish_capture:
        args['allowed_actions'].append('capture')
        args['capture_paths']=['fixture.png']
    main=Model(disable_streaming=True,messages=iter([call('delegate_computer_use',args,'cur'),finish_message('done')]))
    registry=build_registry(store)
    factory=WorkspaceFactory(store,registry)
    class FakeDriver:
        state='initial'
        count=0
        async def navigation_approval(self,scope,url): return None
        def obs(self):
            self.count+=1
            return dict(tab_id='tab',observation_id=f'obs{self.count}',url=url,title='Fixture',text=self.state,
                elements=[{'ref':'e1','name':'Change'}])
        async def open(self,scope,url,**kwargs):
            assert kwargs['site_allowed'](url)
            return self.obs()
        async def observe(self,*args): return self.obs()
        async def screenshot(self,*args): return b'\x89PNG\r\n\x1a\nfixture'
        async def act(self,scope,operation,tab,obs,ref,**kwargs):
            assert operation=='click' and ref=='e1'
            self.state='changed'
            return {'observation':self.obs(),'execution_status':'succeeded'}
        async def close_scope(self,scope): pass
        async def close(self): pass
    driver=browser(tmp_path/'browser',url) if real else FakeDriver()
    service=BrowserService(store,driver)
    config=ModelConfig('https://example.com','stub','unused',True)
    auth=BrowserCurAuthorization(service,factory,config)
    queue=DeviceQueue(tmp_path/'cur.sqlite')
    cur=CurService(store,queue,'local-device',auth,auth.live)
    adapter=BrowserCurDriver(service,factory,True)
    adapter.live=cur.live
    def action(kind,ctx,**kwargs):
        return {'kind':'act','reason':'fixture','action':{'type':kind,'surface_id':ctx.observation.surface_id,**kwargs}}
    def click(ctx):
        assert ctx.observation.media_refs and len(ctx.observation.media_refs)==2
        ref=ctx.observation.elements[0]['ref']
        return action('click',ctx,observation_id=ctx.observation.observation_id,target={'kind':'element','element_ref':ref})
    def done(ctx):
        assert 'changed' in ctx.observation.text
        return {'kind':'done','reason':'Observed changed state','facts':['changed']}
    decisions=[{'kind':'act','reason':'open','action':{'type':'open','url':url}},
         lambda ctx:action('observe',ctx,mode='temporal'),click]
    if publish_capture:
        decisions.append(lambda ctx:action('capture',ctx,observation_id=ctx.observation.observation_id,path='fixture.png'))
    stub=ScriptedModel([*decisions,done])
    worker=CurWorker(queue,stub,adapter,cur.live)
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('a','Change fixture',allowed_tool_groups=['computer_use'])])
    engine=create_engine(tmp_path,store,model_factory=lambda:main,browser_service=service,workspace_factory=factory,cur_service=cur)
    scheduler=Scheduler(store,TaskRuntime(tmp_path,store,engine,planner))
    async def drive():
        for _ in range(12):
            claimed=store.claim()
            if not claimed: break
            await scheduler.execute(claimed)
    async def run():
        try:
            await drive()
            approval,=store.query("SELECT seq,payload FROM events WHERE kind='approval.requested'")
            item,=json.loads(approval['payload'])['requests']
            assert item['tool']=='delegate_computer_use'
            assert not store.query('SELECT * FROM cur_delegations')
            store.decide(rid,{item['request_id']:'approve'},approval['seq'])
            await drive()
            assert store.query('SELECT kind FROM wait_conditions')[0]['kind']=='cur'
            assert store.query('SELECT status FROM execution_units')[0]['status']=='timer_waiting'
            cur.tick()
            claim=queue.claim()
            assert claim
            await worker.execute(*claim)
            cur.tick()
            result=json.loads(store.query('SELECT result FROM cur_delegations')[0]['result'])
            assert result['status']=='candidate_done',result
            assert len(result['evidence_refs'])==3+int(publish_capture) and result['actions']==3+int(publish_capture)
            assert result['media_bytes']>0
            if publish_capture:
                from artorias_runtime.workspace.artifacts import read
                ref,=result['artifact_ids']
                assert read(store,registry,sid,ref)['content']==b'\x89PNG\r\n\x1a\nfixture'
            else:
                assert not result['artifact_ids']
            await drive()
            assert store.query('SELECT status FROM runs')[0]['status']=='completed',store.query("SELECT payload FROM events WHERE kind='run.failed'")
            assert len(store.query('SELECT * FROM cur_delegations'))==1
            assert not store.query('SELECT * FROM browser_captures')
        finally:
            await driver.close()
    asyncio.run(run())
