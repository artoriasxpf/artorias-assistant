"""Local real-Chromium acceptance tests; no external account or network."""
import asyncio
import shutil
import os
import subprocess
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from artorias_device.browser.driver import BrowserDriver, BrowserError, origin

HTML = b"""<html><title>Browser fixture</title><body>
<button onclick="document.getElementById('state').textContent='changed'">Change</button>
<button onclick="document.getElementById('state').textContent='wrong'">Change</button>
<p id="state">initial</p>
<label>Name<input id="name"></label><input type="password" value="secret">
<select><option value="x">X</option><option value="y">Y</option></select>
<a href="/download" download>Download</a><input type="file">
</body></html>"""


@pytest.fixture
def website():
    hits = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == '/redirect':
                self.send_response(302)
                self.send_header('Location', other_url + '/forbidden')
                self.end_headers()
                return
            body = b'download bytes' if self.path == '/download' else HTML
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream' if self.path == '/download' else 'text/html')
            if self.path == '/download':
                self.send_header('Content-Disposition', 'attachment; filename="test.txt"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    servers = [ThreadingHTTPServer(('127.0.0.1',0),Handler) for _ in range(2)]
    url, other_url = [f'http://127.0.0.1:{s.server_port}' for s in servers]
    for server in servers:
        threading.Thread(target=server.serve_forever,daemon=True).start()
    yield url,other_url,hits
    for server in servers:
        server.shutdown()
        server.server_close()


def browser(tmp_path,url):
    pytest.importorskip('playwright.async_api')
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        bundled = pw.chromium.executable_path
    executable = os.getenv('ARTORIAS_BROWSER_TEST_EXECUTABLE') or (bundled if Path(bundled).is_file() else None)
    executable = executable or shutil.which('chromium') or shutil.which('chromium-browser')
    if not executable or subprocess.run([executable,'--version'],capture_output=True).returncode:
        pytest.skip('Chromium binary unavailable; install via playwright install chromium')
    return BrowserDriver(tmp_path,[url],executable_path=executable,chromium_sandbox=False)


def test_origin():
    assert origin('https://example.org:443/path') == 'https://example.org'
    with pytest.raises(ValueError):
        origin('https://myuser@example.org')
    with pytest.raises(ValueError):
        origin('http://example.org')


def test_real_browser(tmp_path,website):
    url,other,hits=website
    driver=browser(tmp_path,url)
    scope=('s','r','u')
    async def run():
        try:
            obs=await driver.open(scope,url)
            tab=obs['tab_id']
            assert obs['http_status']==200
            assert obs['elements'][0]['name']=='Change'
            assert 'secret' not in str(obs)
            png=await driver.screenshot(scope,tab,obs['observation_id'])
            assert png.startswith(b'\x89PNG')
            with pytest.raises(BrowserError):
                await driver.observe(('s','r','other'),tab)
            page=driver.sessions[scope].tabs[tab].page
            await page.evaluate("document.body.append('New suggestion'); document.body.style.margin = '24px'")
            out=await driver.act(scope,'click',tab,obs['observation_id'],'e1')
            assert 'changed' in out['observation']['text']
            assert out['effect_status']=='observed_change'
            with pytest.raises(BrowserError,match='stale'):
                await driver.act(scope,'click',tab,obs['observation_id'],'e2')
            obs=out['observation']
            pwd=next(e for e in obs['elements'] if e['type']=='password')
            with pytest.raises(BrowserError,match='sensitive'):
                await driver.act(scope,'fill',tab,obs['observation_id'],pwd['ref'],value='x')
            # Identical-looking replacement cannot reuse the previous element handle.
            await page.evaluate("document.querySelector('button').replaceWith(document.querySelector('button').cloneNode(true))")
            with pytest.raises(BrowserError,match='stale'):
                await driver.act(scope,'click',tab,obs['observation_id'],'e1')
            obs=await driver.observe(scope,tab)
            ref=next(e['ref'] for e in obs['elements'] if e['name']=='Name')
            obs=(await driver.act(scope,'fill',tab,obs['observation_id'],ref,value='hello'))['observation']
            assert await page.locator('#name').input_value()=='hello'
            ref=next(e['ref'] for e in obs['elements'] if e['role']=='combobox')
            obs=(await driver.act(scope,'select',tab,obs['observation_id'],ref,value='y'))['observation']
            assert await page.locator('select').input_value()=='y'
            ref=next(e['ref'] for e in obs['elements'] if e['type']=='file')
            obs=(await driver.act(scope,'upload',tab,obs['observation_id'],ref,file={'name':'x.txt','mimeType':'text/plain','buffer':b'abc'}))['observation']
            assert await page.locator('input[type=file]').evaluate('e => e.files[0].name')=='x.txt'
            ref=next(e['ref'] for e in obs['elements'] if e['name']=='Download')
            await driver.start_download(scope,'job',tab,obs['observation_id'],ref)
            for _ in range(100):
                status,payload=driver.download_status(scope,'job')
                if status!='running':
                    break
                await asyncio.sleep(.1)
            assert status=='succeeded'
            assert payload==(b'download bytes','test.txt')
            assert driver.download_status(('s','r','other'),'job')[0]=='unknown'
            driver.forget_download(scope,'job')
            assert driver.download_status(scope,'job')[0]=='unknown'
            await page.evaluate("""() => {
                const dialog = document.createElement('dialog');
                dialog.innerHTML = '<form method="dialog"><button>Close dialog</button></form>';
                document.body.append(dialog);
                dialog.showModal();
            }""")
            modal=await driver.observe(scope,tab)
            assert modal['dialog_open']
            close=modal['elements'][0]
            assert close['in_dialog'] and close['name']=='Close dialog'
            closed=await driver.act(scope,'click',tab,modal['observation_id'],close['ref'])
            assert not closed['observation']['dialog_open']
            with pytest.raises(BrowserError,match='origin_not_allowed'):
                await driver.open(scope,other)
            redirect=await driver.open(scope,url+'/redirect')
            assert redirect['http_status']==403
            assert '/forbidden' not in hits
            assert len((await driver.tabs(scope))['tabs'])==2
            await driver.close_tab(scope,tab)
            with pytest.raises(BrowserError,match='tab_unavailable'):
                await driver.observe(scope,tab)
        finally:
            await driver.close()
    asyncio.run(run())
    assert not list(tmp_path.glob('profile-*'))


def test_runtime_registration_and_observation_receipt(tmp_path):
    from test_general_execution import Model, call
    from task_fixtures import plan_item, finish_message
    from artorias_runtime.tasks.models import Plan
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.tools.browser import BrowserService
    from artorias_runtime.tasks.verification import available_evidence

    class Driver:
        async def open(self, scope, url):
            assert len(scope)==3
            return dict(tab_id='tab',observation_id='obs',url=url,title='Test',text='hello',elements=[])

    store=Store(tmp_path/'app.sqlite')
    sid=store.session()
    rid=store.submit(sid,'Open browser','request')['id']
    model=Model(disable_streaming=True,messages=iter([
        call('browser_open',{'url':'https://example.com/'},'open'),
        finish_message('done')]))
    service=BrowserService(store,Driver())
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('a','Open browser',allowed_tool_groups=['browser'])])
    engine=create_engine(tmp_path,store,model_factory=lambda:model,browser_service=service)
    scheduler=Scheduler(store,TaskRuntime(tmp_path,store,engine,planner))
    async def run():
        for _ in range(8):
            job=store.claim()
            if not job:
                break
            await scheduler.execute(job)
    asyncio.run(run())
    import json
    approval,=store.query("SELECT seq,payload FROM events WHERE kind='approval.requested'")
    item,=json.loads(approval['payload'])['requests']
    assert item['tool']=='browser_open' and item['approve_scope']=='task'
    store.decide(rid,{item['request_id']:'approve'},approval['seq'])
    asyncio.run(run())
    assert store.query('SELECT status FROM runs')[0]['status']=='completed',store.query("SELECT payload FROM events WHERE kind='run.failed'")
    receipt,=store.query('SELECT * FROM browser_observations')
    assert receipt['session_id']==sid and receipt['run_id']==rid
    evidence=available_evidence(store,dict(id=rid,session=sid),receipt['task_id'],receipt['step_key'])
    assert {'ref':'obs','type':'browser_observation','url':'https://example.com/','title':'Test'} in evidence
    assert len(available_evidence(store,dict(id='wrong',session=sid),receipt['task_id'],receipt['step_key']))==1
    assert store.query("SELECT status FROM action_journal WHERE operation='browser_open'")[0]['status']=='returned'


def test_download_receipt_resume_no_second_click(tmp_path,monkeypatch):
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.tools import browser as tools
    from artorias_runtime.permissions import tool_call
    from artorias_runtime.scheduler.waits import ConditionPending

    class Driver:
        starts=0
        ready=False
        async def describe_target(self,*args):
            return {'url':'https://example.com/'}
        async def start_download(self,*args):
            self.starts+=1
        def download_status(self,*args):
            return ('succeeded',(b'data','source.txt')) if self.ready else ('running',None)
        def forget_download(self,*args):
            pass

    class Workspace:
        writes=0
        def authorize_execution(self,action):
            assert action=='write'
        def check_access(self,path,action):
            assert action=='write'
        def head(self,path):
            return None
        def write_bytes(self,path,data,*,expected,operation_id):
            assert path=='report.txt' and data==b'data' and expected is None
            self.writes+=1
            return {'change_id':operation_id}

    store=Store(tmp_path/'app.sqlite')
    driver=Driver()
    ws=Workspace()
    service=tools.BrowserService(store,driver)
    monkeypatch.setattr(service,'assert_live',lambda run:None)
    monkeypatch.setattr(tools,'interrupt',lambda payload:'approve')
    run=dict(session='s',id='r',unit_id='u')
    args=tools.Transfer(tab_id='tab',observation_id='obs',element_ref='e1',path='report.txt')
    async def exercise():
        token=tool_call.set('call')
        try:
            with pytest.raises(ConditionPending):
                await service.download(run,ws,args)
            assert driver.starts==1
            driver.ready=True
            receipt=await service.download(run,ws,args)
            assert receipt['effect_status']=='verified_file'
            assert receipt==await service.download(run,ws,args)
            assert driver.starts==ws.writes==1
            with pytest.raises(ValueError,match='changed'):
                await service.download(run,ws,args.model_copy(update={'path':'other.txt'}))
        finally:
            tool_call.reset(token)
    asyncio.run(exercise())


@pytest.mark.parametrize('decision', ['approve','reject'])
def test_browser_action_requires_runtime_approval(tmp_path,decision):
    import json
    from test_general_execution import Model, call
    from task_fixtures import plan_item, finish_message
    from artorias_runtime.tasks.models import Plan
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.tools.browser import BrowserService

    class Driver:
        actions=0
        async def open(self,scope,url):
            return dict(tab_id='tab',observation_id='obs',url=url,title='Test',text='hello',elements=[])
        async def describe_target(self,*args):
            return {'url':'https://example.com/','target':{'name':'Button'}}
        async def act(self,scope,operation,**kwargs):
            assert operation=='click'
            self.actions+=1
            return dict(execution_status='succeeded',effect_status='unverified')

    store=Store(tmp_path/'app.sqlite')
    rid=store.submit(store.session(),'click','req')['id']
    model=Model(disable_streaming=True,messages=iter([
        call('browser_open',{'url':'https://example.com/'},'open'),
        *([call('browser_click',{'tab_id':'tab','observation_id':'obs','element_ref':'e1'},'click')] if decision=='approve' else []),
        finish_message('done')]))
    driver=Driver()
    service=BrowserService(store,driver)
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('a','click',allowed_tool_groups=['browser'])])
    engine=create_engine(tmp_path,store,model_factory=lambda:model,browser_service=service)
    scheduler=Scheduler(store,TaskRuntime(tmp_path,store,engine,planner))
    async def drive():
        for _ in range(8):
            job=store.claim()
            if not job:
                return
            await scheduler.execute(job)
    async def run():
        await drive()
        assert driver.actions==0
        approval,=store.query("SELECT seq,payload FROM events WHERE kind='approval.requested'")
        item,=json.loads(approval['payload'])['requests']
        assert item['kind']=='browser_action' and item['allow_remember'] is False
        store.decide(rid,{item['request_id']:decision},approval['seq'])
        await drive()
    asyncio.run(run())
    assert driver.actions==(1 if decision=='approve' else 0)
    assert store.query('SELECT status FROM runs')[0]['status']=='completed'


def test_scheduler_parks_and_resumes_approved_download(tmp_path):
    import json
    from test_general_execution import Model, call
    from task_fixtures import plan_item, finish_message
    from artorias_runtime.tasks.models import Plan
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.tools.browser import BrowserService

    class Driver:
        starts=0
        ready=False
        async def open(self,scope,url):
            return dict(tab_id='tab',observation_id='obs',url=url,title='Test',text='',elements=[])
        async def describe_target(self,*args):
            return {'url':'https://example.com/'}
        async def start_download(self,*args):
            self.starts+=1
        def download_status(self,*args):
            return ('succeeded',(b'approved report','source.txt')) if self.ready else ('running',None)
        def forget_download(self,*args):
            pass

    store=Store(tmp_path/'app.sqlite')
    rid=store.submit(store.session(),'download','req')['id']
    model=Model(disable_streaming=True,messages=iter([
        call('browser_open',{'url':'https://example.com/'},'open'),
        call('browser_download',{'tab_id':'tab','observation_id':'obs','element_ref':'e1','path':'report.txt'},'dl'),
        finish_message('done')]))
    driver=Driver()
    service=BrowserService(store,driver)
    async def planner(_):
        return Plan(kind='tasks',items=[plan_item('a','download',allowed_tool_groups=['browser'])])
    engine=create_engine(tmp_path,store,model_factory=lambda:model,browser_service=service)
    scheduler=Scheduler(store,TaskRuntime(tmp_path,store,engine,planner))
    async def drive():
        for _ in range(12):
            job=store.claim()
            if not job:
                return
            await scheduler.execute(job)
    async def run():
        await drive()
        approval,=store.query("SELECT seq,payload FROM events WHERE kind='approval.requested'")
        item,=json.loads(approval['payload'])['requests']
        assert item['tool']=='browser_open' and driver.starts==0
        store.decide(rid,{item['request_id']:'approve'},approval['seq'])
        await drive()
        assert driver.starts==1
        assert store.query('SELECT kind FROM wait_conditions')[0]['kind']=='browser_download'
        assert store.query('SELECT status FROM execution_units')[0]['status']=='timer_waiting'
        driver.ready=True
        with store.tx() as db:
            db.execute('UPDATE wait_conditions SET due_ms=0')
        await drive()
    asyncio.run(run())
    assert driver.starts==1
    receipt=json.loads(store.query('SELECT result FROM browser_download_jobs')[0]['result'])
    assert receipt['effect_status']=='verified_file'
    assert receipt['size_bytes']==len(b'approved report')
    assert store.query('SELECT status FROM runs')[0]['status']=='completed'


def test_task_site_grant_reuse_isolation_and_revocation(tmp_path, monkeypatch):
    from artorias_runtime.permissions import Permissions, tool_call
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.tools import browser

    store = Store(tmp_path/'app.sqlite')
    permissions = Permissions(store)
    prompts = []
    monkeypatch.setattr(browser.BrowserService, 'assert_live', lambda *_: None)
    monkeypatch.setattr(browser, 'interrupt', lambda req: prompts.append(req) or 'approve')
    run = dict(session='s', task_id='task', id='r', unit_id='u')
    service = browser.BrowserService(store, None)

    def check(i, context, url):
        token = tool_call.set(str(i))
        try:
            assert service.authorize_site(context, 'browser_click', {'url':url}, {'element_ref':f'e{i}'})
        finally:
            tool_call.reset(token)

    check(1, run, 'https://site.test/start')
    service = browser.BrowserService(store, None)
    other = dict(run, id='r2', unit_id='u2')
    for i in range(2, 32):
        check(i, other, f'https://site.test:443/{i}')
    assert len(prompts) == 1
    assert prompts[0]['approve_scope'] == 'task'
    grant, = permissions.active_grants('s')
    assert not permissions.revoke('other', grant['id'])['revoked']
    assert permissions.revoke('s', grant['id'])['revoked']
    assert not service.has_site('s','task','https://site.test')
    check(32, other, 'https://site.test/path')
    check(33, other, 'https://site.test:444/')
    check(34, other, 'https://sub.site.test/')
    check(35, dict(other,task_id='other'), 'https://site.test/')
    check(36, dict(other,session='other'), 'https://site.test/')
    assert len(prompts) == 6


def test_real_site_grant_and_revoke(tmp_path, website, monkeypatch):
    from artorias_runtime.permissions import Permissions, tool_call
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.tools import browser as tools

    url, other, hits = website
    driver = browser(tmp_path, url)
    driver.origins = set(driver.origins) | {other}
    store = Store(tmp_path/'app.sqlite')
    permissions = Permissions(store)
    service = tools.BrowserService(store, driver)
    monkeypatch.setattr(service, 'assert_live', lambda _: None)
    prompts = []
    monkeypatch.setattr(tools, 'interrupt', lambda req: prompts.append(req) or 'approve')
    run = dict(session='s',task_id='task',task_step_id='step',id='r',unit_id='u')
    actions = {t.name:t for t in service.tools(run, None, None)}

    async def invoke(name, call_id, **args):
        token = tool_call.set(call_id)
        try:
            return await actions[name].ainvoke(args)
        finally:
            tool_call.reset(token)

    async def exercise():
        try:
            obs = await invoke('browser_open','open',url=url)
            tab = obs['tab_id']
            click = await invoke('browser_click','click',tab_id=tab,
                                 observation_id=obs['observation_id'],element_ref='e1')
            assert 'changed' in click['observation']['text']
            assert len(prompts) == 1
            scope = service.scope(run)
            page = driver.sessions[scope].tabs[tab].page
            from playwright.async_api import Error
            with pytest.raises(Error):
                await page.goto(other+'/unauthorized')
            assert '/unauthorized' not in hits
            obs = await invoke('browser_open','again',url=url)
            assert len(prompts) == 1
            grant, = permissions.active_grants('s')
            assert permissions.revoke('s',grant['id'])['revoked']
            with pytest.raises(BrowserError,match='approval_required'):
                await driver.observe(scope,obs['tab_id'])
            await invoke('browser_open','reapprove',url=url)
            assert len(prompts) == 2
        finally:
            await driver.close()

    asyncio.run(exercise())


def test_completed_task_drops_site_grants(tmp_path):
    from test_task_memory import review_run
    from artorias_runtime.tasks.reviews import Decision, decide
    from artorias_runtime.tools.browser import BrowserService

    store, scheduler, run, _, _ = review_run(tmp_path)
    service = BrowserService(store, None)
    review, = store.query("""SELECT r.id,a.task_id,a.criterion_version,a.evidence_version
        FROM task_review_requests r JOIN task_criterion_assessments a ON a.id=r.assessment_id
        JOIN tasks t ON t.id=a.task_id WHERE t.goal='其他工作'""")
    key = (run['session'],review['task_id'],'https://example.com')
    with store.tx() as db:
        db.execute("INSERT INTO browser_site_grants(id,session_id,task_id,origin) VALUES('g',?,?,?)",key)
    assert service.has_site(*key)
    decide(store, scheduler.runtime.repo.search, run['session'], review['id'],
           Decision(decision='accept',decision_key='test',criterion_version=review['criterion_version'],
                    evidence_version=review['evidence_version']))
    assert not service.has_site(*key)
