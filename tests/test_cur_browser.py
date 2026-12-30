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
from artorias_local_app.browser_service import BrowserService
from artorias_runtime.workspace.factory import WorkspaceFactory
from artorias_local_app.cur_browser import BrowserCurAuthorization
from artorias_device.cur.browser import BrowserCurDriver
from artorias_local_app.cur_service import LocalComputerUse
from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker
from artorias_device.cur.model import ModelConfig,ScriptedModel

@pytest.mark.parametrize('real,publish_capture,explicit_path',
    [(False,False,False),(False,True,True),(False,True,False),(True,False,False)],
    ids=['simulated-driver','explicit-capture','managed-capture','chromium'])
def test_main_cur_browser_roundtrip(tmp_path,website,monkeypatch,real,publish_capture,explicit_path):
    monkeypatch.delenv('ARTORIAS_CUR_ENABLED',raising=False)
    url,other,hits=website
    store=Store(tmp_path/'app.sqlite')
    sid=store.session()
    rid=store.submit(sid,'Inspect page','request')['id']
    args={'surface':{'kind':'browser','url':url},'goal':'Change fixture state','success_criteria':['changed']}
    if explicit_path:
        args['capture_paths']=['fixture.png']
    if publish_capture:
        args['goal'] += ' and save a screenshot as fixture.png.'
    scope_args={k:v for k,v in args.items() if k not in ('goal','success_criteria')}
    proposal=dict(units=[dict(key='browse',executor_type='computer_use',computer_use=scope_args,
                             goal=args['goal'],output='changed')],combine='Report the result')
    replies=[]
    if not publish_capture and not real:
        proposal['units'].append(dict(key='analyze',goal='Analyze the observed result',output='Summary',
                                      depends_on=['browse'],tool_groups=['project_read']))
        replies.append(call('finish_work_unit',dict(result='Summary based on changed state'),'analysis'))
    if publish_capture:
        # Discover the need at execution time and hand off once through the plan.
        replies.append(call('propose_work_plan',proposal,'expand'))
    bound=[]
    class Main(Model):
        def bind_tools(self,tools,**kwargs):
            bound.append([t.name if hasattr(t,'name') else str(t) for t in tools])
            return self
    main=Main(disable_streaming=True,messages=iter([*replies,finish_message('done')]))
    registry=build_registry(store)
    factory=WorkspaceFactory(store,registry)
    class FakeDriver:
        state='initial'
        count=0
        async def initial_cur(self,*args):
            return dict(self.obs(),url='about:blank',text='',elements=[]),()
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
    cur=LocalComputerUse(store,queue,'local-device',auth,auth.live)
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
        assert json.loads(progress[-2]['payload'])['call_id'].startswith('unit-')
        cur.tick()
        assert len(store.query("SELECT seq FROM events WHERE kind LIKE 'cur.%'")) == len(progress)
        assert ctx.observation.media_refs and len(ctx.observation.media_refs)==2
        if real:
            # The real browser test exercises screenshot-based clicks through the CUR adapter.
            x, y, width, height = ctx.observation.elements[0]['bounds_css_px']
            page = driver.sessions[(sid,rid,store.query("SELECT id FROM execution_units WHERE name='browse'")[0]['id'])].tabs[ctx.observation.surface_id].page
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
        destination = {'path' if explicit_path else 'filename': 'fixture.png'}
        decisions.append(lambda ctx:action('capture',ctx,observation_id=ctx.observation.observation_id,**destination))
    stub=ScriptedModel([*decisions,done])
    worker=CurWorker(queue,stub,adapter,cur.live)
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('a','Change fixture',allowed_tool_groups=['computer_use'],work_proposal=None if publish_capture else proposal)])
    engine=create_engine(tmp_path,store,model_factory=lambda:main,workspace_factory=factory,computer_use=cur)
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
            assert item['tool']=='computer_use'
            assert 'list_surfaces' in item['target']['allowed_actions']
            assert 'capture' in item['target']['allowed_actions']
            assert item['target']['capture_paths'] == (['fixture.png'] if explicit_path else [])
            assert 'upload' in item['target']['allowed_actions']
            assert not queue.query('SELECT * FROM cur_delegations')
            assert not any('delegate_computer_use' in tools for tools in bound)
            assert len(bound)==int(publish_capture)
            store.decide(rid,{item['request_id']:'approve'},approval['seq'])
            await drive()
            assert store.query('SELECT kind FROM wait_conditions')[0]['kind']=='cur'
            assert store.query("SELECT status FROM execution_units WHERE name='browse'")[0]['status']=='timer_waiting'
            from artorias_runtime.scheduler.waits import now_ms, park_condition, wake_conditions

            waiting, = store.query('SELECT * FROM wait_conditions')
            with store.tx() as db:
                wake_conditions(db, now_ms() + 60_000)
            assert store.query("SELECT status FROM execution_units WHERE name='browse'")[0]['status'] == 'timer_waiting'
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
            result=json.loads(queue.query('SELECT result FROM cur_delegations')[0]['result'])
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
            assert len(result['evidence_refs'])==6+int(publish_capture) and result['actions']==5+int(publish_capture)
            assert result['media_bytes']>0
            if publish_capture:
                from artorias_runtime.workspace.artifacts import read
                ref,=result['artifact_ids']
                receipt = read(store,registry,sid,ref)
                assert receipt['content']==b'\x89PNG\r\n\x1a\nfixture'
                if explicit_path:
                    assert receipt['path']=='fixture.png'
                else:
                    assert receipt['path'].startswith('.artorias/cur/')
                    assert receipt['path'].endswith('/fixture.png')
            else:
                assert not result['artifact_ids']
            # If CUR finishes before the wait is parked, parking must keep it ready to wake.
            with store.tx() as db:
                park_condition(db, {'unit_id': waiting['unit_id'], 'id': rid}, waiting)
            assert store.query('SELECT due_ms FROM wait_conditions')[0]['due_ms'] == 0
            await drive()
            assert store.query('SELECT status FROM runs')[0]['status']=='completed',store.query("SELECT payload FROM events WHERE kind='run.failed'")
            assert len(queue.query('SELECT * FROM cur_delegations'))==1
            handoff = json.loads(store.query("SELECT result FROM execution_units WHERE name='browse'")[0]['result'])
            assert handoff['artifact_ids'] == result['artifact_ids']
            assert 'evidence_refs' not in handoff
            assert len(store.query("SELECT seq FROM events WHERE kind='condition.resumed'")) == 1
            assert not service.state.query('SELECT * FROM browser_captures')
            if not real and not publish_capture:
                units={r['name']:r for r in store.query('SELECT * FROM execution_units')}
                assert json.loads(units['analyze']['dependencies'])==['browse']
                assert units['analyze']['result']=='Summary based on changed state'
            assert not any('delegate_computer_use' in tools for tools in bound)
            assert not store.query("SELECT * FROM execution_runs WHERE unit_id=? AND calls>0",(claim[0].unit_id,))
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


@pytest.mark.parametrize('decline',[False,True])
def test_child_discovers_browser_and_resumes_after_budget_pause(tmp_path,monkeypatch,decline):
    monkeypatch.delenv('ARTORIAS_CUR_ENABLED',raising=False)
    monkeypatch.setenv('ARTORIAS_CUR_STEPS','2')
    from test_cur_recovery import Driver, OPEN, OBS, DONE, assessed
    store=Store(tmp_path/'app.sqlite')
    rid=store.submit(store.session(),'Prepare and analyze','mixed')['id']
    proposal=dict(units=[
        dict(key='prepare',goal='Locate source',output='Source'),
        dict(key='analyze',goal='Analyze source',output='Findings',depends_on=['prepare'])],
        combine='Summarize findings')
    addition=dict(units=[dict(key='read',goal='Inspect page',output='Page title',executor_type='computer_use',
                  computer_use={'surface':dict(kind='browser',url='https://example.com')})],combine='Continue analysis')
    model=Model(disable_streaming=True,messages=iter([
        call('finish_work_unit',dict(result='Source A'),'a'),
        call('propose_work_plan',addition,'discover'),
        *([] if decline else [call('finish_work_unit',dict(result='Report from CUR'),'report')]),
        finish_message('blocked' if decline else 'done')]))
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('s','Prepare and analyze',work_proposal=proposal,
                                                  allowed_tool_groups=['project_read','computer_use'])])
    def auth(run,ws,request,*,ask):
        return ask(dict(kind='browser_action',tool='computer_use',notice='authorize',allow_remember=False))=='approve'
    queue=DeviceQueue(tmp_path/'cur.sqlite')
    service=LocalComputerUse(store,queue,'device',auth,lambda _:True)
    engine=create_engine(tmp_path,store,model_factory=lambda:model,computer_use=service)
    scheduler=Scheduler(store,TaskRuntime(tmp_path,store,engine,planner))
    driver=Driver()
    stub=ScriptedModel([OPEN,assessed(OBS),OBS,DONE])
    worker=CurWorker(queue,stub,driver,service.live)
    async def drive():
        for _ in range(20):
            claimed=store.claim()
            if not claimed: return
            await scheduler.execute(claimed)
        raise AssertionError('Scheduler did not park')
    async def run():
        await drive()
        for index,kind in enumerate(['browser_action','browser_handoff']):
            approvals=store.query("SELECT seq,payload FROM events WHERE kind='approval.requested' ORDER BY seq")
            assert len(approvals)==index+1,store.query("SELECT payload FROM events WHERE kind='work.unit.failed'")
            item,=json.loads(approvals[-1]['payload'])['requests']
            assert item['kind']==kind
            if decline:
                store.decide(rid,{item['request_id']:'reject'},approvals[-1]['seq'])
                await drive()
                assert not queue.query('SELECT * FROM cur_delegations')
                assert 'No action taken' in store.query("SELECT result FROM execution_units WHERE name='analyze'")[0]['result']
                assert not driver.calls
                return
            store.decide(rid,{item['request_id']:'approve'},approvals[-1]['seq'])
            await drive()
            service.tick()
            claim=queue.claim()
            assert claim and claim[0].dependencies==[dict(name='prepare',result='Source A')]
            await worker.execute(*claim)
            service.tick()
            await drive()
        assert store.query('SELECT status FROM runs')[0]['status']=='completed'
        assert len(queue.query('SELECT * FROM cur_delegations'))==1
        assert store.query("SELECT result FROM execution_units WHERE name='analyze'")[0]['result']=='Report from CUR'
        assert driver.calls==['open','observe','observe']
    asyncio.run(run())
