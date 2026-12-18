import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from artorias_local_app.automations import Automations, Rule, next_weekly
from artorias_local_app.bootstrap import create_app
from artorias_local_app.resident import Resident, LABEL, definition
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.workspace.catalog import WorkspaceCatalog


@pytest.fixture
def setup(tmp_path):
    data=tmp_path/'data';data.mkdir()
    root=tmp_path/'workspace';root.mkdir()
    store=Store(data/'app.sqlite')
    cat=WorkspaceCatalog(store)
    session=store.session()
    workspace=cat.register('input',str(root))
    cat.select(session,workspace['id'])
    now=[int(datetime(2026,12,17,tzinfo=timezone.utc).timestamp())]
    service=Automations(store,lambda:now[0])
    return store,service,session,workspace,root,now


def test_manual_replay_and_workspace(setup):
    store,a,s,w,_,now=setup
    rid=a.create(Rule(session_id=s,goal='report',kind='manual'))['id']
    results=[a.fire(rid,'same') for _ in range(100)]
    assert all(x==results[0] for x in results)
    assert len(store.query('SELECT * FROM runs'))==1
    run=store.claim()
    assert run['session']!=s
    assert store.query('SELECT workspace_id FROM run_workspace_bindings WHERE run=?',(run['id'],))[0]['workspace_id']==w['id']
    with pytest.raises(ValueError):a.fire(rid,'new')
    store.finish(run,'completed','done')
    assert a.fire(rid,'new')!=results[0]


def test_once_pause_restart_and_disable(setup):
    store,a,s,_,_,now=setup
    rid=a.create(Rule(session_id=s,goal='work',kind='once',at=datetime.fromtimestamp(now[0]+20,timezone.utc)))['id']
    a.tick()
    assert not a.history(rid)
    now[0]+=60
    a.pause(True);a.tick()
    assert not a.history(rid)
    a=Automations(Store(store.path),lambda:now[0]);assert a.status()['paused']
    a.pause(False);a.tick();a.tick()
    assert len(a.history(rid))==1
    a.pause(True);assert store.claim() is None
    a.pause(False);assert store.claim()['id']==a.history(rid)[0]['run_id']
    a.set_enabled(rid,False)
    with pytest.raises(ValueError):a.fire(rid,'new')


def test_weekly_coalesces_and_dst(setup):
    store,a,s,_,_,now=setup
    rule=Rule(session_id=s,goal='weekly',kind='weekly',weekday=0,hour=8,timezone='Asia/Singapore')
    rid=a.create(rule)['id']
    now[0]+=21*86400
    a.tick();a.tick()
    assert len(a.history(rid))==1
    due=a.list()[0]['next_fire']
    assert due>now[0]
    now[0]=due+3*86400
    a.tick();assert len(a.history(rid))==1
    run=store.claim();store.finish(run,'completed','ok')
    a.tick();assert len(a.history(rid))==2
    dst=Rule(session_id=s,goal='g',kind='weekly',weekday=6,hour=2,minute=30,timezone='America/New_York')
    start=datetime(2026,3,7,tzinfo=timezone.utc).timestamp()
    assert datetime.fromtimestamp(next_weekly(dst,start),timezone.utc).day==15


def test_file_stable_version_and_recovery(setup):
    store,a,s,w,root,now=setup
    inbox=root/'incoming';inbox.mkdir()
    (inbox/'old.mp4').write_text('old')
    rid=a.create(Rule(session_id=s,goal='process',kind='file',directory='incoming',suffix='.mp4',stable_seconds=5))['id']
    (inbox/'new.mp4').write_text('start')
    a.tick();now[0]+=4
    (inbox/'new.mp4').write_text('continued')
    a.tick();now[0]+=4;a.tick()
    assert not a.history(rid)
    now[0]+=2
    a=Automations(Store(store.path),lambda:now[0]);a.tick();a.tick()
    assert len(a.history(rid))==1
    assert 'incoming/new.mp4' in a.history(rid)[0]['payload']
    run=store.claim();store.finish(run,'completed','ok')
    (inbox/'new.mp4').write_text('changed')
    (inbox/'fake.mp4').symlink_to('/etc/passwd')
    (inbox/'unfinished.tmp').write_text('skip')
    a.tick();now[0]+=6;a.tick()
    assert len(a.history(rid))==2
    assert all('new.mp4' in e['payload'] for e in a.history(rid))


def test_revoked_workspace_never_dispatches(setup):
    store,a,s,w,root,now=setup
    rid=a.create(Rule(session_id=s,goal='x',kind='once',at=datetime.fromtimestamp(now[0],timezone.utc)))['id']
    with store.tx() as db:db.execute('DELETE FROM workspace_grants WHERE root=?',(str(root),))
    a.tick()
    assert a.list()[0]['last_error']
    assert not a.history(rid)


def test_file_scope_rejects_symlink(setup,tmp_path):
    _,a,s,_,root,_=setup
    (root/'outside').symlink_to(tmp_path)
    with pytest.raises(PermissionError):
        a.create(Rule(session_id=s,goal='x',kind='file',directory='outside',suffix='.txt'))
    with pytest.raises(ValueError):
        Rule(session_id=s,goal='x',kind='file',directory='../outside',suffix='.txt')


def test_local_api_and_background_ingress(tmp_path):
    class Runtime:
        async def execute(self,run):
            yield 'assistant.final',{'text':'done'}
    app=create_app(tmp_path/'data',runtime_factory=lambda data,store: Runtime())
    with TestClient(app) as client:
        assert client.get('/api/local/automations').status_code==401
        token=client.get('/bootstrap').json()['token']
        headers={'x-artorias-token':token}
        assert client.get('/automations').status_code==200
        sid=client.post('/api/sessions',headers=headers).json()['id']
        resp=client.post('/api/local/automations',headers=headers,json={
            'session_id':sid,'goal':'once','kind':'once','at':'2020-01-01T00:00:00Z'})
        assert resp.status_code==200,resp.text
        rid=resp.json()['id']
        event_rule=client.post('/api/automations',headers=headers,json={
            'session_id':sid,'goal':'event','kind':'event','event_type':'local.signal','topic':'test'}).raise_for_status().json()
        event=client.post('/api/event-intake/events',headers=headers,json={
            'event_type':'local.signal','topic':'test','event_key':'one','payload':{'test':True}}).raise_for_status().json()
        assert client.post('/api/event-intake/events',headers=headers,json={
            'event_type':'webhook.received','topic':'test','event_key':'one'}).status_code==403
        # Close all HTTP requests while the service continues to consume.
        import time
        time.sleep(3)
        rows=client.get(f'/api/local/automations/{rid}/events',headers=headers).json()
        assert len(rows)==1 and rows[0]['status']=='completed'
        assert client.get('/api/event-intake/events/'+event['id'],headers=headers).json()['deliveries'][0]['status']=='dispatched'
        assert client.get('/api/automations/'+event_rule['id']+'/events',headers=headers).json()[0]['status']=='completed'


def test_launchd_lifecycle_contract(tmp_path):
    root=tmp_path/'repo';cmd=root/'.venv/bin/artorias-assistant'
    cmd.parent.mkdir(parents=True);cmd.write_text('#!/bin/sh\n');cmd.chmod(0o700)
    loaded=[False];calls=[]
    def launch(*args):
        calls.append(args)
        if args[0]=='print':return SimpleNamespace(returncode=0 if loaded[0] else 1,stderr='')
        if args[0]=='bootstrap':loaded[0]=True
        if args[0]=='bootout':loaded[0]=False
        return SimpleNamespace(returncode=0,stderr='')
    r=Resident(root,tmp_path/'home',launch=launch)
    r.port_in_use=lambda:False
    r.start();assert loaded[0] and r.plist.exists() and not r.login.exists()
    r.start();assert sum(c[0]=='bootstrap' for c in calls)==1
    r.enable_login();assert r.login.exists()
    r.disable_login();assert loaded[0] and not r.login.exists()
    r.enable_login();r.stop();assert not loaded[0] and not r.login.exists()
    config=definition(root,r.log)
    assert config['KeepAlive'] and config['RunAtLoad'] and config['Label']==LABEL
    r.port_in_use=lambda:True
    with pytest.raises(RuntimeError,match='外部'):r.start()
    with pytest.raises(RuntimeError,match='外部'):r.stop()


def test_completion_triggers_scope_and_dedupe(setup):
    from artorias_runtime.storage.executions import ExecutionRepository
    store,a,s,_,_,now=setup
    source=store.submit(s,'source','source')
    target=a.create(Rule(session_id=s,goal='follow up',kind='run_finished',source_id=source['id']))['id']
    other=store.session()
    with pytest.raises(ValueError):
        a.create(Rule(session_id=other,goal='no',kind='run_finished',source_id=source['id']))
    repo=ExecutionRepository(store)
    with store.tx() as db:
        db.execute("""INSERT INTO python_executions(id,session_id,run_id,tool_call_id,request_hash,plan,status)
            VALUES('exec-1',?,?,'call','hash','{}','running')""",(s,source['id']))
    process=a.create(Rule(session_id=s,goal='follow process',kind='process_exit',source_id='exec-1'))['id']
    a.tick();assert not a.history(target) and not a.history(process)
    repo.save('exec-1','unknown',{'execution_status':'unknown'})
    a.tick();assert not a.history(process)
    repo.save('exec-1','completed',{'execution_status':'succeeded','exit_code':0})
    a.tick();a.tick();assert len(a.history(process))==1
    run=store.claim();assert run['id']==source['id']
    store.finish(run,'completed','ok')
    a.tick();a.tick();assert len(a.history(target))==1


def test_daily_and_atomic_rollback(setup,monkeypatch):
    store,a,s,_,_,now=setup
    rid=a.create(Rule(session_id=s,goal='daily',kind='daily',hour=1,timezone='UTC'))['id']
    now[0]=a.list()[0]['next_fire']+10
    original=store.enqueue
    def crash(*args):
        original(*args)
        raise OSError('fail during transaction')
    monkeypatch.setattr(store,'enqueue',crash)
    a.tick();assert not store.query('SELECT * FROM runs') and not a.history(rid)
    monkeypatch.setattr(store,'enqueue',original)
    a.tick();assert len(a.history(rid))==1
    assert a.list()[0]['next_fire']>now[0]


def test_process_restart_catches_missed_timer(tmp_path):
    """Two separate server processes share only persistent data, using a fake model runtime."""
    import contextlib
    import os
    import socket
    import subprocess
    import sys
    import time
    import httpx

    data=tmp_path/'data'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        port=listener.getsockname()[1]
    url=f'http://127.0.0.1:{port}'
    script="""
import sys,uvicorn
from artorias_local_app.bootstrap import create_app
class Runtime:
    async def execute(self,run):
        yield 'assistant.final',{'text':'done'}
uvicorn.run(create_app(sys.argv[1],runtime_factory=lambda data, store:Runtime()),
            host='127.0.0.1',port=int(sys.argv[2]))
"""
    env=dict(os.environ,ARTORIAS_MEMORY_MODE='embedded',
             PYTHONPATH=str(Path('src').resolve())+os.pathsep+os.environ.get('PYTHONPATH',''))
    @contextlib.contextmanager
    def launched():
        with (tmp_path/'service.log').open('a') as log:
            proc=subprocess.Popen([sys.executable,'-c',script,str(data),str(port)],env=env,stdout=log,stderr=log)
            try:
                with httpx.Client(base_url=url,trust_env=False,timeout=1) as client:
                    for _ in range(100):
                        assert proc.poll() is None
                        try:
                            resp=client.get('/bootstrap')
                            if resp.is_success:
                                client.headers['x-artorias-token']=resp.json()['token']
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(.1)
                    else:
                        pytest.fail('service did not start')
                    yield client
            finally:
                proc.terminate()
                try:proc.wait(timeout=10)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()
    with launched() as client:
        sid=client.post('/api/sessions').json()['id']
        due=time.time()+4
        rid=client.post('/api/local/automations',json={'session_id':sid,'goal':'offline',
            'kind':'once','at':datetime.fromtimestamp(due,timezone.utc).isoformat()}).json()['id']
        assert not client.get(f'/api/local/automations/{rid}/events').json()
    time.sleep(max(0,due-time.time()+.1))
    with launched() as client:
        # Wait without a connected client or another ingress request.
        time.sleep(3)
        rows=client.get(f'/api/local/automations/{rid}/events').json()
        assert len(rows)==1 and rows[0]['status']=='completed'
    with launched() as client:
        time.sleep(2.2)
        assert len(client.get(f'/api/local/automations/{rid}/events').json())==1
