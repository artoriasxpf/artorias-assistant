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
    args={'surface':{'kind':'browser','url':url},'goal':'Change fixture state','success_criteria':['changed']}
    if publish_capture:
        args['capture_paths']=['fixture.png']
    invalid = dict(args, capture_paths=['../fixture.png'])
    main=Model(disable_streaming=True,messages=iter([
        call('delegate_computer_use', invalid, 'invalid-cur'),
        call('delegate_computer_use',args,'cur'),finish_message('done'),
    ]))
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
        async def resume_cur(self,*args,**kwargs): return None
        async def park_cur(self,scope): pass
        async def close(self): pass
    driver=browser(tmp_path/'browser',url) if real else FakeDriver()
    service=BrowserService(store,driver)
    config=ModelConfig('https://example.com','stub','unused',True)
    adapter=BrowserCurDriver(service,factory,True)
    auth=BrowserCurAuthorization(service,factory,config,adapter.capabilities)
    queue=DeviceQueue(tmp_path/'cur.sqlite')
    cur=CurService(store,queue,'local-device',auth,auth.live)
    adapter.live=cur.live
    def assessment(ctx):
        return dict(status='achieved',conclusion='Fixture state confirmed') if ctx.pending_action_id else None
    def action(kind,ctx,**kwargs):
        return {'kind':'act','assessment':assessment(ctx),'reason':'fixture','action':{'type':kind,'surface_id':ctx.observation.surface_id,**kwargs}}
    def click(ctx):
        cur.tick()
        progress = store.query("SELECT kind,payload FROM events WHERE kind LIKE 'cur.%' ORDER BY seq")
        assert [row['kind'] for row in progress[-2:]] == ['cur.action.finished', 'cur.model.started']
        assert json.loads(progress[-2]['payload'])['action'] == 'observe'
        assert json.loads(progress[-2]['payload'])['call_id'] == 'cur'
        cur.tick()
        assert len(store.query("SELECT seq FROM events WHERE kind LIKE 'cur.%'")) == len(progress)
        assert ctx.observation.media_refs and len(ctx.observation.media_refs)==2
        if real:
            # The real browser test exercises screenshot-based clicks through the CUR adapter.
            x, y, width, height = ctx.observation.elements[0]['bounds_css_px']
            page = driver.sessions[(sid,rid,store.query('SELECT id FROM execution_units')[0]['id'])].tabs[ctx.observation.surface_id].page
            viewport = page.viewport_size
            target = {'kind':'point', 'x':round((x+width/2)*1000/viewport['width']),
                      'y':round((y+height/2)*1000/viewport['height'])}
            assert ctx.capabilities.coordinate_click
        else:
            target = {'kind':'element','element_ref':ctx.observation.elements[0]['ref']}
        return action('click',ctx,observation_id=ctx.observation.observation_id,target=target)
    def done(ctx):
        if publish_capture:
            assert ctx.pending_action_id is None
            assert ctx.history[-1].receipt.artifact_ids
            assert ctx.history[-1].assessment.status == 'achieved'
        assert 'changed' in ctx.observation.text
        return {'kind':'done','assessment':assessment(ctx),'reason':'Observed changed state','facts':['changed']}
    decisions=[{'kind':'act','reason':'open','action':{'type':'open','url':url}},
         lambda ctx:action('observe',ctx,mode='temporal'),click]
    def wait(ctx):
        assert ctx.pending_action_id.endswith('-3')
        return {'kind':'act','reason':'Wait for change','action':dict(type='wait',surface_id=ctx.observation.surface_id,duration_ms=100)}
    decisions.extend([wait, wait])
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
            assert 'list_surfaces' in item['target']['allowed_actions']
            assert ('capture' in item['target']['allowed_actions']) == publish_capture
            assert 'upload' not in item['target']['allowed_actions']
            assert not store.query('SELECT * FROM cur_delegations')
            errors = [json.loads(row['payload']) for row in store.query("SELECT payload FROM events WHERE kind='tool.result'")]
            assert any(p.get('call_id') == 'invalid-cur' and 'Use workspace-relative file paths' in p['content'] for p in errors)
            store.decide(rid,{item['request_id']:'approve'},approval['seq'])
            await drive()
            assert store.query('SELECT kind FROM wait_conditions')[0]['kind']=='cur'
            assert store.query('SELECT status FROM execution_units')[0]['status']=='timer_waiting'
            from artorias_runtime.scheduler.waits import now_ms, park_condition, wake_conditions

            waiting, = store.query('SELECT * FROM wait_conditions')
            with store.tx() as db:
                wake_conditions(db, now_ms() + 60_000)
            assert store.query('SELECT status FROM execution_units')[0]['status'] == 'timer_waiting'
            assert not store.query("SELECT seq FROM events WHERE kind='condition.resumed'")
            assert len(store.query("SELECT seq FROM events WHERE kind='condition.waiting'")) == 1
            cur.tick()
            claim=queue.claim()
            assert claim
            await worker.execute(*claim)
            if real:
                job, epoch = claim
                scope = adapter.scope(job)
                existing = driver.sessions[scope]
                assert not existing.cur_attached
                resumed = await adapter.resume(job, epoch+1)
                assert resumed is not None and 'changed' in resumed.text
                assert driver.sessions[scope] is existing
                assert resumed.observation_id != stub.observations[-1][0].observation.observation_id
                await adapter.release(job, retain=True)
                assert not existing.cur_attached
            cur.tick()
            result=json.loads(store.query('SELECT result FROM cur_delegations')[0]['result'])
            assert result['status']=='candidate_done',result
            progress = store.query("SELECT kind,payload FROM events WHERE kind LIKE 'cur.%' ORDER BY seq")
            assert progress[-1]['kind'] == 'cur.result'
            reasons = [json.loads(row['payload'])['reason'] for row in progress if row['kind'] == 'cur.model.finished']
            assert reasons[0] == 'open' and reasons[-1] == 'Observed changed state'
            actions = [json.loads(row['payload']) for row in progress if row['kind'] == 'cur.action.finished']
            assert [row['action'] for row in actions] == ['open', 'observe', 'click','wait','wait'] + (['capture'] if publish_capture else [])
            assessed = [json.loads(row['payload'])['assessment'] for row in progress if row['kind']=='cur.model.finished']
            assert assessed[3:5] == [None,None]
            assert assessed[5]['action_id'] == actions[2]['action_id']
            assert all('observation' not in row and 'detail' not in row for row in actions)
            started = [json.loads(row['payload']) for row in progress if row['kind'] == 'cur.action.started']
            assert next(row for row in started if row['action'] == 'observe')['mode'] == 'temporal'
            if not real:
                assert next(row for row in started if row['action'] == 'click')['element_ref'].startswith('e')
            assert all('value' not in row and 'url' not in row for row in started)
            assert len(result['evidence_refs'])==5+int(publish_capture) and result['actions']==5+int(publish_capture)
            assert result['media_bytes']>0
            if publish_capture:
                from artorias_runtime.workspace.artifacts import read
                ref,=result['artifact_ids']
                assert read(store,registry,sid,ref)['content']==b'\x89PNG\r\n\x1a\nfixture'
            else:
                assert not result['artifact_ids']
            # If CUR finishes before the wait is parked, parking must keep it ready to wake.
            with store.tx() as db:
                park_condition(db, {'unit_id': waiting['unit_id'], 'id': rid}, waiting)
            assert store.query('SELECT due_ms FROM wait_conditions')[0]['due_ms'] == 0
            await drive()
            assert store.query('SELECT status FROM runs')[0]['status']=='completed',store.query("SELECT payload FROM events WHERE kind='run.failed'")
            assert len(store.query('SELECT * FROM cur_delegations'))==1
            assert len(store.query("SELECT seq FROM events WHERE kind='condition.resumed'")) == 1
            assert not store.query('SELECT * FROM browser_captures')
            if real:
                supervisor = asyncio.create_task(service.supervise())
                try:
                    for _ in range(20):
                        if scope not in driver.sessions:
                            break
                        await asyncio.sleep(.1)
                    assert scope not in driver.sessions
                finally:
                    supervisor.cancel()
                    await asyncio.gather(supervisor, return_exceptions=True)
        finally:
            await driver.close()
    asyncio.run(run())
