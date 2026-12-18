"""Deployment admission, durable routing and common Main queue integration."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from artorias_api.runtime_client import RuntimeCommandClient
from artorias_api.user_app import user_app
from artorias_local_app.automations import LocalAutomationService
from artorias_runtime.application.http import command_app
from artorias_runtime.application.service import AssistantService
from artorias_runtime.application.user_sessions import UserCommands
from artorias_runtime.automations.service import Automations, Rule
from artorias_runtime.event_intake.models import EventInput
from artorias_runtime.storage.sqlite import Store
from artorias_shared.identity import IdentityDirectory, principal


@contextmanager
def user(name):
    token=principal.set(name)
    try:
        yield
    finally:
        principal.reset(token)


@pytest.fixture(params=['sqlite','postgres'])
def cloud_store(request,tmp_path):
    if request.param=='sqlite':
        yield Store(tmp_path/'app.sqlite')
        return
    dsn=os.getenv('ARTORIAS_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
    import psycopg
    from artorias_runtime.storage.postgres.store import PostgresStore
    schema='test_intake_'+uuid4().hex
    try:
        yield PostgresStore(dsn,tmp_path/'app.sqlite',schema=schema)
    finally:
        with psycopg.connect(dsn,autocommit=True) as db:
            db.execute(f'DROP SCHEMA IF EXISTS {schema} CASCADE')


def event(kind='webhook.received', key='delivery-1', topic='repo.push', payload=None):
    return EventInput(event_type=kind,topic=topic,event_key=key,payload=payload or {'branch':'main'})


def subscription(a,sid,kind='webhook.received',topic='repo.push'):
    return a.create(Rule(session_id=sid,goal='Review changes',kind='event',event_type=kind,topic=topic))['id']


def test_local_profile_message_and_builtin(tmp_path):
    store=Store(tmp_path/'app.sqlite')
    a=LocalAutomationService(store)
    commands=AssistantService(store,event_intake=a.intake)
    sid=commands.create_session()['id']
    with pytest.raises(PermissionError):
        subscription(a,sid)
    for typ in ('webhook.received','run.finished','message.received','timer.fired'):
        with pytest.raises(PermissionError):
            a.accept_event(event(typ))
    rid=subscription(a,sid,'local.signal')
    e=a.accept_event(event('local.signal'))
    assert e['deliveries'][0]['status']=='pending'
    a.tick()
    assert a.event_receipt(e['id'])['deliveries'][0]['run_id']==a.history(rid)[0]['run_id']
    m=commands.submit_message(sid,'hello','message-key')
    assert commands.submit_message(sid,'hello','message-key')['id']==m['id']
    with pytest.raises(ValueError):
        commands.submit_message(sid,'changed','message-key')
    r=a.create(Rule(session_id=sid,goal='timer',kind='once',at=datetime(2020,1,1,tzinfo=timezone.utc)))['id']
    a.tick()
    assert a.history(r)[0]['event_id']
    assert {i['event_type'] for i in store.query('SELECT * FROM event_inbox')}=={
        'local.signal','message.received','timer.fired'}
    assert len(store.query('SELECT * FROM jobs'))==3
    assert store.query("SELECT payload FROM event_inbox WHERE event_type='message.received'")[0]['payload'].startswith('{"text_sha256":')


def test_cloud_concurrent_fanout_and_isolation(cloud_store):
    store=cloud_store
    store.bind_identity_mode(True)
    a=Automations(store,multi_user=True)
    b=Automations(store,multi_user=True)
    commands=UserCommands(store,AssistantService(store,event_intake=a.intake))
    with user('alice'):
        sid=commands.create_session()['id']
        r1=subscription(a,sid);r2=subscription(a,sid)
        unmatched=subscription(a,sid,topic='another')
        with pytest.raises(PermissionError):
            subscription(a,sid,'local.signal')
        with pytest.raises(PermissionError):
            a.accept_event(event('local.signal'))
    with user('bob'):
        other=commands.create_session()['id']
        r3=subscription(a,other)
    def accept(service):
        with user('alice'):
            return service.accept_event(event())
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts=list(pool.map(accept,[a,b]))
    eid=receipts[0]['id']
    assert eid==receipts[1]['id']
    assert len(receipts[0]['deliveries'])==2
    with user('alice'):
        # A later subscription must not receive an older retry.
        late=subscription(a,sid)
        assert a.accept_event(event())['id']==eid
        with pytest.raises(ValueError):
            a.accept_event(event(payload={'branch':'different'}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda s:s.dispatch_pending(),[a,b]))
    with user('alice'):
        d=a.event_receipt(eid)['deliveries']
        assert {i['target_id'] for i in d}=={r1,r2}
        assert all(i['status']=='dispatched' for i in d)
        for i in d:
            commands.require_run(i['run_id'])
        assert not a.history(unmatched) and not a.history(late)
    with user('bob'):
        with pytest.raises(KeyError):
            a.event_receipt(eid)
        with pytest.raises(KeyError):
            commands.require_run(d[0]['run_id'])
        assert not a.history(r3)
        assert a.accept_event(event())['id']!=eid
    assert len(store.query('SELECT * FROM runs'))==2


def test_pending_restart_pause_disable_and_active(tmp_path):
    path=tmp_path/'app.sqlite'
    store=Store(path);sid=store.session()
    a=LocalAutomationService(store)
    r=subscription(a,sid,'local.signal')
    a.pause(True)
    one=a.accept_event(event('local.signal','1'))
    two=a.accept_event(event('local.signal','2'))
    a.tick()
    assert not a.history(r)
    store=Store(path);a=LocalAutomationService(store)
    a.pause(False);a.tick()
    assert a.event_receipt(one['id'])['deliveries'][0]['status']=='dispatched'
    assert a.event_receipt(two['id'])['deliveries'][0]['status']=='pending'
    run=store.claim();store.finish(run,'completed','ok')
    a.tick()
    assert a.event_receipt(two['id'])['deliveries'][0]['status']=='dispatched'
    three=a.accept_event(event('local.signal','3'))
    a.set_enabled(r,False);a.set_enabled(r,True)
    a.tick()
    assert a.event_receipt(three['id'])['deliveries'][0]['status']=='skipped'
    assert len(a.history(r))==2


def test_atomic_dispatch_retry_and_revocation(tmp_path,monkeypatch):
    store=Store(tmp_path/'app.sqlite')
    a=LocalAutomationService(store);sid=store.session()
    rid=subscription(a,sid,'local.signal')
    e=a.accept_event(event('local.signal'))
    original=store.enqueue
    def fail(*args):
        original(*args)
        raise RuntimeError('injected crash')
    monkeypatch.setattr(store,'enqueue',fail)
    with pytest.raises(RuntimeError):
        a.dispatch_pending()
    assert not store.query('SELECT * FROM runs')
    assert a.event_receipt(e['id'])['deliveries'][0]['status']=='pending'
    monkeypatch.setattr(store,'enqueue',original)
    a.dispatch_pending()
    assert len(a.history(rid))==1
    run=store.claim();store.finish(run,'completed','ok')
    e=a.accept_event(event('local.signal','2'))
    with store.tx() as db:
        db.execute('DELETE FROM workspace_grants')
    a.dispatch_pending()
    assert a.event_receipt(e['id'])['deliveries'][0]['status']=='blocked'
    assert len(a.history(rid))==1


def test_authenticated_cloud_api(tmp_path):
    store=Store(tmp_path/'app.sqlite');store.bind_identity_mode(True)
    a=Automations(store,multi_user=True)
    commands=UserCommands(store,AssistantService(store,event_intake=a.intake))
    ids_file=tmp_path/'ids.json'
    ids_file.write_text(json.dumps({hashlib.sha256(x.encode()).hexdigest():x for x in ('alice','bob')}))
    ids=IdentityDirectory(ids_file)
    with TestClient(command_app(commands,'s'*32,identities=ids,automations=a)) as internal:
        internal.headers['Authorization']='Bearer '+'s'*32
        with TestClient(user_app(RuntimeCommandClient(internal),ids)) as api:
            base='/api/event-intake'
            alice={'Authorization':'Bearer alice'};bob={'Authorization':'Bearer bob'}
            assert api.get(base+'/capabilities').status_code==401
            cap=api.get(base+'/capabilities',headers=alice).json()
            assert cap['deployment']=='cloud'
            assert 'local.signal' not in {c['event_type'] for c in cap['events']}
            sid=api.post('/api/sessions',headers=alice).json()['id']
            response=api.post('/api/automations',headers=alice,json={
                'session_id':sid,'goal':'review','kind':'event','event_type':'webhook.received','topic':'repo.push'})
            assert response.status_code==200,response.text
            body=event().model_dump()
            assert api.post(base+'/events',headers=alice,json={**body,'owner':'bob'}).status_code==422
            assert api.post(base+'/events',headers=alice,json={**body,'event_type':'run.finished'}).status_code==403
            assert api.post(base+'/events',headers=alice,json={**body,'payload':{'big':'x'*5000}}).status_code==409
            reply=api.post(base+'/events',headers=alice,json=body)
            assert reply.status_code==202,reply.text
            eid=reply.json()['id']
            assert api.get(base+'/events/'+eid,headers=bob).status_code==404
            a.dispatch_pending()
            assert api.get(base+'/events/'+eid,headers=alice).json()['deliveries'][0]['status']=='dispatched'
            assert api.post('/api/sessions/'+sid+'/messages',headers=alice,json={'text':'hello','request_key':'msg'}).status_code==200
            assert len(store.query("SELECT * FROM event_inbox WHERE event_type='message.received'"))==1


def test_unmatched_event_retained_without_retroactive_routing(tmp_path):
    store=Store(tmp_path/'app.sqlite');a=LocalAutomationService(store);sid=store.session()
    e=a.accept_event(event('local.signal'))
    assert e['deliveries']==[]
    subscription(a,sid,'local.signal')
    assert a.accept_event(event('local.signal'))['deliveries']==[]
    a.tick()
    assert not store.query('SELECT * FROM runs')


def test_trusted_resume_and_approval_do_not_create_new_runs(tmp_path):
    store=Store(tmp_path/'app.sqlite')
    a=LocalAutomationService(store)
    commands=AssistantService(store,event_intake=a.intake)
    sid=commands.create_session()['id']
    rid=commands.submit_message(sid,'work','one')['id']
    with store.tx() as db:
        db.execute("UPDATE runs SET status='waiting' WHERE id=?",(rid,))
        seq=db.execute("INSERT INTO events(session,run,kind,payload) VALUES(?,?,'approval.requested','{}') RETURNING seq",(sid,rid)).fetchone()[0]
    commands.decide(rid,'approve',seq)
    commands.decide(rid,'approve',seq)
    with store.tx() as db:
        db.execute("UPDATE runs SET status='work_waiting' WHERE id=?",(rid,))
        db.execute("INSERT INTO execution_steps(id,origin_run,step_key) VALUES('step',?,'a')",(rid,))
        db.execute("INSERT INTO execution_limits(step_id,call_limit,paused,generation) VALUES('step',4,1,1)")
    commands.resume_execution(sid,'step',1,3,'resume')
    commands.resume_execution(sid,'step',1,3,'resume')
    with pytest.raises(PermissionError):
        a.accept_event(event('approval.decided'))
    assert len(store.query('SELECT * FROM runs'))==1
    assert len(store.query('SELECT * FROM event_inbox'))==3
    assert store.query('SELECT call_limit FROM execution_limits')[0]['call_limit']==7
    assert all(d['run_id']==rid for d in store.query('SELECT * FROM event_deliveries'))
