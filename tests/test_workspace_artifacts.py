import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from artorias_api.app import create_http_app
from artorias_local_app.bootstrap import build_registry, create_workspace
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.models import FinishStep
from artorias_runtime.tasks.verification import resolve
from artorias_runtime.tools.artifacts import artifact_tool
from artorias_runtime.tools.browser import BrowserService
from artorias_runtime.tools.execution_service import ExecutionService
from artorias_runtime.tools.workspace_execution import workspace_execution
from artorias_runtime.workspace.artifacts import read, attach_deliveries
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_shared.execution.models import PythonRequest

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2Y0AAAAASUVORK5CYII=')


def step_data(key='k'):
    return {'key':key,'task':'task','scope':json.dumps({'step_spec':{'local_reviews':{},'criterion_refs':[]}}),
            'effective_requirements':json.dumps({'criteria':{}})}


@pytest.mark.parametrize('cloud',[False,True])
def test_screenshot_delivery_and_read_after_switch(tmp_path,cloud):
    store=Store(tmp_path/'runtime.sqlite')
    sid=store.session()
    from artorias_runtime.tasks.repository import TaskRepository
    TaskRepository(store)
    registry=build_registry(store)
    catalog=WorkspaceCatalog(store)
    local=catalog.current(sid)
    remote=catalog.register('cloud','screens','cloud_storage')
    if cloud:
        catalog.select(sid,remote['id'])
    ws=create_workspace(store,sid,'r',registry=registry,step_key='k')
    ws.task='task'
    run=dict(session=sid,id='r',unit_id='u',task_id='task',task_step_id='k')
    service=BrowserService(store,Mock(screenshot=AsyncMock(return_value=PNG)))
    service.assert_live=Mock()
    capture=next(t for t in service.tools(run,ws,Mock()) if t.name=='browser_screenshot')
    result=asyncio.run(capture.ainvoke(dict(tab_id='tab',observation_id='obs')))
    aid=result['artifact_id']
    assert aid==result['change_id']==result['screenshot_ref']
    assert ws.read_bytes(result['path'])==PNG
    assert not store.query("select 1 from sqlite_master where name='browser_screenshots'")
    assert store.query('select id from browser_captures')==[{'id':aid}]
    tool=artifact_tool(ws)
    assert tool.invoke(dict(artifact_id=aid))['width']==1
    assert base64.b64decode(tool.invoke(dict(artifact_id=aid,format='base64'))['base64'])==PNG
    with pytest.raises(KeyError):
        read(store,registry,store.session(),aid)
    # Working copy changes must not alter the immutable delivery.
    ws.write(result['path'],'replacement')
    catalog.select(sid,local['id'] if cloud else remote['id'])
    submission=FinishStep(step_outcome='completed',final_text='ok',deliveries=[dict(artifact_id=aid,role='preview')])
    evidence,_,_=resolve(store,run,step_data(),submission,registry=registry)
    assert evidence[aid]['version']==result['sha256']
    with pytest.raises(ValidationError):
        resolve(store,run,step_data('other'),submission,registry=registry)
    with store.tx() as db:
        db.execute('INSERT INTO task_steps(run,key,task,status,scope,result_json,base_revision,applied_revision,baseline_requirements,task_patch,effective_requirements) VALUES(?,?,?,?,?,?,0,1,?,?,?)',
                   ('r','k','task','delivered','{}',json.dumps({'verified_deliveries':evidence}),'{}','{}','{}'))
    assert f'(artifact:{aid})' in attach_deliveries(store,run,'ok')
    app=create_http_app(tmp_path,store,None,workspace_registry=registry)
    with TestClient(app) as client:
        token=client.get('/bootstrap').json()['token']
        headers={'x-artorias-token':token}
        assert client.get(result['url']).status_code==401
        response=client.get(result['url'],headers=headers)
        assert response.content==PNG and response.headers['content-type']=='image/png'
        assert client.get(f'/api/sessions/{store.session()}/artifacts/{aid}',headers=headers).status_code==404
    from pathlib import Path
    (Path(ws.workspace['blob_root'])/result['sha256']).write_bytes(b'tampered')
    with pytest.raises(ValueError):
        resolve(store,run,step_data(),submission,registry=registry)


def test_script_outputs(tmp_path):
    store=Store(tmp_path/'runtime.sqlite')
    sid=store.session()
    from artorias_runtime.tasks.repository import TaskRepository
    TaskRepository(store)
    ws=create_workspace(store,sid,'r',step_key='k')
    ws.task='task'
    runner=Mock()
    runner.supports_local_background=False
    runner.prepare=AsyncMock(return_value=dict(mode='workspace_rw',directory='.',read_roots=[],write_roots=[],
                                               sandbox={},plan_hash='test',script_sha256='test'))
    async def execute(*args):
        ws.write('report.csv','中文报告')
        return dict(execution_status='succeeded',exit_code=0)
    runner.start=AsyncMock(side_effect=execute)
    runner.status=AsyncMock(return_value={'execution_status':'prepared'})
    service=ExecutionService(tmp_path,store,{('device_fs',ws.workspace['location_id']):runner})
    req=PythonRequest(code='pass',mode='workspace_rw',artifact_paths=['report.csv','missing'])
    out=asyncio.run(workspace_execution(service,ws,'run',req,lambda card:'approve',Mock(),'run_python'))
    assert out['publication_errors'][0]['path']=='missing'
    aid=out['published'][0]['artifact_id']
    assert artifact_tool(ws).invoke(dict(artifact_id=aid))['text']=='中文报告'
    assert out['artifacts'][0]['id']==aid
    with pytest.raises(ValueError):
        PythonRequest(code='pass',mode='workspace_rw',artifact_paths=['../secret'])


def test_browser_only_unit_verifies_and_links_capture(tmp_path):
    from test_general_execution import Model, call
    from task_fixtures import plan_item, submission
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.tasks.models import Plan
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime

    store=Store(tmp_path/'runtime.sqlite')
    sid=store.session()
    store.submit(sid,'保存截图','req')
    service=BrowserService(store,Mock(screenshot=AsyncMock(return_value=PNG)))
    def decisions():
        yield call('browser_screenshot',dict(tab_id='tab',observation_id='obs'),'capture')
        ref=store.query('SELECT id FROM browser_captures')[0]['id']
        yield call('artifact_read',dict(artifact_id=ref,format='metadata'),'read')
        data=submission('已生成截图').model_dump()
        data['deliveries']=[{'artifact_id':ref,'role':'screenshot'}]
        yield call('finish_step',data,'deliver')
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('a','保存截图',allowed_tool_groups=['browser'])])
    model=Model(disable_streaming=True,messages=decisions())
    engine=create_engine(tmp_path,store,model_factory=lambda:model,browser_service=service)
    scheduler=Scheduler(store,TaskRuntime(tmp_path,store,engine,planner))
    async def drive():
        for _ in range(8):
            job=store.claim()
            if job is None:
                break
            await scheduler.execute(job)
    asyncio.run(drive())
    assert store.query('SELECT status FROM runs')[0]['status']=='completed',store.query("select payload from events where kind='run.failed'")
    ref=store.query('SELECT id FROM browser_captures')[0]['id']
    messages=store.query("SELECT content FROM messages WHERE role='assistant'")
    assert f'(artifact:{ref})' in messages[-1]['content']
    reads=[json.loads(row['payload']) for row in store.query("SELECT payload FROM events WHERE kind='tool.result'")]
    result=next(item for item in reads if item.get('name')=='artifact_read')
    assert json.loads(result['content'])['verified']


def test_legacy_screenshot_requires_original_binding(tmp_path):
    from hashlib import sha256
    from artorias_runtime.tasks.repository import TaskRepository

    store=Store(tmp_path/'runtime.sqlite')
    TaskRepository(store)
    sid=store.session()
    ws=create_workspace(store,sid,'r')
    with store.tx() as db:
        db.execute('CREATE TABLE browser_screenshots(id TEXT,session_id TEXT,run_id TEXT,unit_id TEXT,sha256 TEXT,png BLOB)')
        db.execute("INSERT INTO browser_screenshots(id,session_id,run_id,unit_id,sha256,png) VALUES('old',?,'r','u',?,?)",
                   (sid,sha256(PNG).hexdigest(), PNG))
        db.execute("INSERT INTO execution_steps(id,origin_run,step_key) VALUES('step','r','k')")
        db.execute("INSERT INTO execution_units(id,step_id,name,goal,dependencies) VALUES('u','step','root','test','[]')")
        db.execute("""INSERT INTO task_steps(run,key,task,status,scope,base_revision,applied_revision,
                       baseline_requirements,task_patch,effective_requirements)
                       VALUES('r','k','task','delivered','{}',0,1,'{}','{}','{}')""")
    with pytest.raises(KeyError):
        read(store,ws.registry,sid,'old')
    ws.catalog.snapshot_run('r',sid,'task')
    assert artifact_tool(ws).invoke({'artifact_id':'old'})['width']==1


def test_readonly_capture_denied_before_device_call(tmp_path):
    store=Store(tmp_path/'runtime.sqlite')
    sid=store.session()
    catalog=WorkspaceCatalog(store)
    catalog.select(sid,catalog.current(sid)['id'],'read')
    ws=create_workspace(store,sid,'r')
    driver=Mock(screenshot=AsyncMock(return_value=PNG))
    service=BrowserService(store,driver)
    service.assert_live=Mock()
    capture=next(t for t in service.tools(dict(session=sid,id='r',unit_id='u'),ws,Mock()) if t.name=='browser_screenshot')
    with pytest.raises(PermissionError):
        asyncio.run(capture.ainvoke(dict(tab_id='tab',observation_id='obs')))
    driver.screenshot.assert_not_called()
