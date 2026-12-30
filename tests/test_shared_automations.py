"""Common automation ingest, identity isolation, upgrade and competing consumers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from artorias_api.runtime_client import RuntimeCommandClient
from artorias_api.user_app import user_app
from artorias_runtime.application.http import command_app
from artorias_runtime.application.service import AssistantService
from artorias_runtime.application.user_sessions import UserCommands
from artorias_runtime.automations.service import Automations, Rule
from artorias_runtime.automations.sources import WorkspaceFileSource
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_shared.identity import principal, IdentityDirectory
from artorias_shared.workspace import ConnectorUnavailable


@contextmanager
def as_user(user):
    key=principal.set(user)
    try:yield
    finally:principal.reset(key)


@pytest.fixture(params=['sqlite','postgres'])
def shared_store(tmp_path,request):
    if request.param=='sqlite':
        yield Store(tmp_path/'app.sqlite')
        return
    dsn=os.getenv('ARTORIAS_TEST_POSTGRES_DSN')
    if not dsn:pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
    import psycopg
    from artorias_runtime.storage.postgres.store import PostgresStore
    schema='test_auto_'+uuid4().hex
    try:yield PostgresStore(dsn,tmp_path/'app.sqlite',schema=schema)
    finally:
        with psycopg.connect(dsn,autocommit=True) as db:
            db.execute(f'DROP SCHEMA IF EXISTS {schema} CASCADE')


def test_shared_multi_user_atomic_dedup(shared_store):
    store=shared_store
    store.bind_identity_mode(True)
    commands=UserCommands(store,AssistantService(store))
    a=Automations(store,multi_user=True)
    b=Automations(store,multi_user=True)
    with as_user('alice'):
        sid=commands.create_session()['id']
        rid=a.create(Rule(session_id=sid,goal='weekly',kind='once',
                          at=datetime(2020,1,1,tzinfo=timezone.utc)))['id']
    with as_user('bob'):
        other=commands.create_session()['id']
        assert a.list()==[]
        for fn in (lambda:a.history(rid),lambda:a.set_enabled(rid,False),
                   lambda:a.fire(rid,'x'),lambda:a.create(Rule(session_id=sid,goal='x',kind='manual'))):
            with pytest.raises(KeyError):fn()
        assert other!=sid
        with pytest.raises(PermissionError):a.pause(True)
    # Competing runtime consumers have no request principal.
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda x:x.tick(),[a,b]))
    with as_user('alice'):
        event=a.history(rid)[0]
        assert len(a.history(rid))==1
        commands.require_session(event['session_id'])
        commands.require_run(event['run_id'])
        assert commands.workspace(event['session_id'])==commands.workspace(sid)
    with as_user('bob'):
        with pytest.raises(KeyError):commands.require_run(event['run_id'])
    assert len(store.query('SELECT * FROM runs'))==1


def test_cloud_authenticated_http_chain(tmp_path):
    store=Store(tmp_path/'app.sqlite');store.bind_identity_mode(True)
    commands=UserCommands(store,AssistantService(store))
    a=Automations(store,multi_user=True)
    identities_path=tmp_path/'identities.json'
    identities_path.write_text(json.dumps({hashlib.sha256(x.encode()).hexdigest():x for x in ['alice','bob']}))
    ids=IdentityDirectory(identities_path)
    token='s'*32
    with TestClient(command_app(commands,token,identities=ids,automations=a)) as private:
        private.headers['Authorization']='Bearer '+token
        with TestClient(user_app(RuntimeCommandClient(private),ids)) as public:
            assert public.get('/api/automations').status_code==401
            alice={'Authorization':'Bearer alice'};bob={'Authorization':'Bearer bob'}
            sid=public.post('/api/sessions',headers=alice).json()['id']
            rule=public.post('/api/automations',headers=alice,json={'session_id':sid,'goal':'x','kind':'manual'})
            assert rule.status_code==200,rule.text
            rid=rule.json()['id']
            assert public.get('/api/automations',headers=bob).json()==[]
            assert public.get(f'/api/automations/{rid}/events',headers=bob).status_code==404
            assert public.post(f'/api/automations/{rid}/fire',headers=bob,json={'request_key':'1'}).status_code==404
            response=public.post(f'/api/automations/{rid}/fire',headers=alice,json={'request_key':'1'})
            assert response.status_code==200,response.text
            run=response.json()['run_id']
            assert public.get(f'/api/automations/{rid}/events',headers=alice).json()[0]['run_id']==run
            assert public.post(f'/api/runs/{run}/cancel',headers=bob).status_code==404
            assert public.post('/api/local/runtime/dispatch',headers=bob,json={'enabled':False}).status_code==404


def test_local_schema_migrates_with_history(tmp_path):
    from artorias_local_app.automations import Automations as Local
    store=Store(tmp_path/'app.sqlite');store.bind_identity_mode(False)
    sid=store.session()
    catalog=WorkspaceCatalog(store)
    catalog.current(sid)
    a=Local(store)
    rid=a.create(Rule(session_id=sid,goal='x',kind='manual'))['id']
    old=a.fire(rid,'same')
    # Recreate the preceding version's table names to exercise actual rename migration.
    with store.tx() as db:
        for current,legacy in [('automation_rules','local_automations'),('automation_events','local_automation_events'),('automation_files','local_automation_files')]:
            for action in ('insert','update'):
                db.execute(f'DROP TRIGGER IF EXISTS "{current}_timestamps_{action}"')
            db.execute(f'ALTER TABLE {current} RENAME TO {legacy}')
        db.execute('DROP INDEX automation_subscriptions')
        db.execute('ALTER TABLE local_automations DROP COLUMN event_type')
        db.execute('ALTER TABLE local_automations DROP COLUMN event_topic')
        db.execute('ALTER TABLE local_automation_events DROP COLUMN event_id')
        db.execute('ALTER TABLE local_automations DROP COLUMN owner')
        db.execute('ALTER TABLE local_automations DROP COLUMN scan_revision')
        db.execute('DROP INDEX automation_trigger_due')
        db.execute('ALTER TABLE local_automations DROP COLUMN trigger_kind')
    a=Local(Store(store.path))
    assert a.fire(rid,'same')==old
    assert len(a.history(rid))==1
    assert not store.query("SELECT name FROM sqlite_master WHERE name='local_automations'")
    assert a.list()[0]['owner']==''
    assert a.list()[0]['trigger_kind']=='manual'


def test_remote_snapshot_without_db_write_lock(tmp_path):
    store=Store(tmp_path/'app.sqlite');store.bind_identity_mode(True)
    commands=UserCommands(store,AssistantService(store))
    with as_user('alice'):sid=commands.create_session()['id']
    with store.tx() as db:
        db.execute("INSERT INTO workspace_locations(id,kind,root,blob_root) VALUES('dev','device_fs','/','')")
    now=[1000];versions={}
    class FS:
        def file_event_snapshot(self,directory,suffix):
            # Prove this source can write a separate transaction without waiting for the scanner.
            with store.tx() as db:
                db.execute('UPDATE sessions SET reasoning_level=? WHERE id=?',('test',sid))
            return dict(versions)
    class Connector:
        def open(self,workspace,context):
            assert context.session_id==sid
            assert workspace['kind']=='cloud_storage'
            return FS()
    class Registry:
        def get(self,kind,location):
            assert kind=='cloud_storage'
            return Connector()
    a=Automations(store,lambda:now[0],multi_user=True,file_source=WorkspaceFileSource(Registry()))
    with as_user('alice'):
        rid=a.create(Rule(session_id=sid,goal='process',kind='file',directory='incoming',suffix='.mp4',stable_seconds=2))['id']
    versions['incoming/clip.mp4']='v1'
    a.tick();now[0]+=3;a.tick();a.tick()
    with as_user('alice'):assert len(a.history(rid))==1


def test_remote_unavailable_does_not_delay_timer(tmp_path):
    store=Store(tmp_path/'app.sqlite');store.bind_identity_mode(True)
    commands=UserCommands(store,AssistantService(store))
    entered=threading.Event();release=threading.Event();calls=[0]
    def scan(w,rule):
        calls[0]+=1
        if calls[0]==1:return {}
        entered.set()
        release.wait(timeout=5)
        raise ConnectorUnavailable('offline')
    a=Automations(store,multi_user=True,file_source=scan)
    with as_user('alice'):
        sid=commands.create_session()['id']
        f=a.create(Rule(session_id=sid,goal='file',kind='file',directory='input',suffix='.mp4'))['id']
        t=a.create(Rule(session_id=sid,goal='time',kind='once',at=datetime(2020,1,1,tzinfo=timezone.utc)))['id']
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(a.tick,files_only=True)
        try:
            assert entered.wait(3)
            a.tick(files_only=False)
            with as_user('alice'):assert len(a.history(t))==1
        finally:release.set()
        future.result(timeout=5)
    with as_user('alice'):
        assert not a.history(f)
        assert next(i for i in a.list() if i['id']==f)['last_error']=='offline'


def test_cloud_single_user_ignores_local_dispatch_flag(tmp_path):
    from artorias_local_app.automations import Automations as Local
    path=tmp_path/'app.sqlite'
    local=Store(path)
    sid=local.session()
    a=Local(local)
    a.pause(True)
    run=local.submit(sid,'queued on local','key')
    assert local.claim() is None
    cloud=Store(path)
    Automations(cloud)
    assert cloud.claim()['id']==run['id']
