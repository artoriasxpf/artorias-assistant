import asyncio
import hashlib
import json
import multiprocessing
import time

import pytest
from fastapi.testclient import TestClient
from artorias_api.user_app import user_app
from artorias_api.runtime_client import RuntimeCommandClient
from artorias_runtime.application.http import command_app
from artorias_runtime.application.service import AssistantService
from artorias_runtime.application.user_sessions import UserCommands
from artorias_runtime.scheduler import leases
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_runtime.workspace.routing import WorkspaceService
from artorias_shared.identity import IdentityDirectory


def test_two_users_across_both_http_boundaries(tmp_path):
    keys = {'a'*32: 'alice', 'b'*32: 'bob'}
    path = tmp_path/'users.json'
    path.write_text(json.dumps({hashlib.sha256(k.encode()).hexdigest():v for k,v in keys.items()}))
    identities = IdentityDirectory(path)
    store = Store(tmp_path/'app.sqlite')
    WorkspaceCatalog(store)
    commands = UserCommands(store,AssistantService(store))
    with TestClient(command_app(commands, 'service', identities=identities)) as internal:
        internal.headers['authorization'] = 'Bearer service'
        assert internal.post('/sessions').status_code == 401
        with TestClient(user_app(RuntimeCommandClient(internal), identities)) as api:
            headers = {'authorization':'Bearer '+'a'*32}
            bob = {'authorization':'Bearer '+'b'*32}
            sid = api.post('/api/sessions',headers=headers).raise_for_status().json()['id']
            other = api.post('/api/sessions',headers=bob).raise_for_status().json()['id']
            assert [s['id'] for s in api.get('/api/sessions',headers=bob).json()] == [other]
            assert api.get('/api/sessions').status_code == 401
            assert api.get(f'/api/sessions/{sid}/events',headers=bob).status_code == 404
            url = f'/api/sessions/{sid}/messages'
            payload = {'text':'hello','request_key':'k'}
            assert api.post(url,headers=bob,json=payload).status_code == 404
            rid = api.post(url,headers=headers,json=payload).raise_for_status().json()['id']
            assert api.post(f'/api/runs/{rid}/cancel',headers=bob).status_code == 404
            ws = WorkspaceService(store,sid)
            other_ws = WorkspaceService(store,other)
            assert ws.describe()['location_id'] != other_ws.describe()['location_id']
            with pytest.raises(PermissionError):
                ws.read(f"workspace://{other_ws.workspace['id']}/secret")
            with pytest.raises(PermissionError):
                ws.read('/etc/passwd')


def claim_then_wait(path, pipe):
    store = Store(path)
    claim = store.claim('first', 60)
    pipe.send(claim)
    time.sleep(60)


def test_expired_unit_can_be_reclaimed_after_process_death(tmp_path):
    path = tmp_path/'app.sqlite'
    store = Store(path)
    rid = store.submit(store.session(), 'inspect', 'k')['id']
    with store.tx() as db:
        db.execute("UPDATE runs SET status='work_active' WHERE id=?", (rid,))
        db.execute("INSERT INTO execution_steps(id,origin_run,step_key) VALUES('s',?,'step')", (rid,))
        db.execute("INSERT INTO execution_limits(step_id,call_limit) VALUES('s',50)")
        for name in ['a','b']:
            db.execute("INSERT INTO execution_units(id,step_id,name,goal,dependencies) VALUES(?,'s',?,'x','[]')",(name,name))
            db.execute("INSERT INTO unit_jobs(unit_id,tool_groups) VALUES(?, '[]')",(name,))
    context = multiprocessing.get_context('spawn')
    recv, send = context.Pipe(duplex=False)
    first = context.Process(target=claim_then_wait, args=(str(path),send))
    first.start()
    try:
        assert recv.poll(15)
        old = recv.recv()
        parallel = store.claim('second',60)
        assert old['unit_id'] != parallel['unit_id']
        assert store.claim('second',60) is None
    finally:
        first.kill()
        first.join()
        recv.close()
        send.close()
    with store.tx() as db:
        db.execute("UPDATE runtime_leases SET expires=unixepoch()-1 WHERE token=?", (old['lease_token'],))
    new = store.claim('second',60)
    assert old['unit_id'] == new['unit_id']
    assert old['attempt_id'] != new['attempt_id']
    marker = leases.current.set(old['lease_token'])
    try:
        with pytest.raises(leases.LostLease):
            store.emit(new['session'],rid,'stale',{})
    finally:
        leases.current.reset(marker)
    from artorias_runtime.work.repository import finish
    with store.tx() as db:
        finish(db,new,'complete',{'result':'delivered'})
        finish(db,old,'complete',{'result':'duplicate'})
    assert store.query('SELECT result FROM execution_units WHERE id=?',(new['unit_id'],))[0]['result']=='delivered'


def test_checkpoint_refuses_revoked_claim(tmp_path):
    from artorias_runtime.agent.checkpoints import SQLiteCheckpointProvider
    path = tmp_path/'app.sqlite'
    store = Store(path)
    store.submit(store.session(),'hello','k')
    run = store.claim('replica',60)
    async def exercise():
        marker = leases.current.set(run['lease_token'])
        try:
            async with SQLiteCheckpointProvider(path).open() as saver:
                config = {'configurable':{'thread_id':'t','checkpoint_ns':'','checkpoint_id':'c'}}
                await saver.aput_writes(config,[('data','ok')],'one')
                import sqlite3
                with sqlite3.connect(path) as db:
                    db.execute('DELETE FROM runtime_leases WHERE token=?',(run['lease_token'],))
                with pytest.raises(sqlite3.IntegrityError,match='checkpoint lease expired'):
                    await saver.aput_writes(config,[('data','late')],'two')
        finally:
            leases.current.reset(marker)
    asyncio.run(exercise())


def test_identity_mode_cannot_be_disabled_on_user_database(tmp_path):
    store = Store(tmp_path/'app.sqlite')
    store.bind_identity_mode(True)
    with pytest.raises(ValueError):
        Store(tmp_path/'app.sqlite').bind_identity_mode(False)


def test_cancel_on_other_replica_revokes_fence_and_emits_once(tmp_path):
    from artorias_runtime.scheduler.service import Scheduler
    path = tmp_path/'app.sqlite'
    first = Store(path)
    first.submit(first.session(),'hello','k')
    run = first.claim('a',60)
    other = Scheduler(Store(path),None,leased=True)
    other.cancel(run['id'])
    other.cancel(run['id'])
    assert len(first.query("SELECT seq FROM events WHERE run=? AND kind='run.cancelled'", (run['id'],))) == 1
    marker = leases.current.set(run['lease_token'])
    try:
        with pytest.raises(leases.LostLease):
            first.finish(run,'completed','late completion')
    finally:
        leases.current.reset(marker)


def test_root_takeover_before_plan_commits_only_one_reply(tmp_path):
    store = Store(tmp_path/'app.sqlite')
    store.submit(store.session(),'plan','req')
    old = store.claim('a',60)
    assert store.claim('b',60) is None
    with store.tx() as db:
        db.execute('UPDATE runtime_leases SET expires=0 WHERE token=?',(old['lease_token'],))
    new = store.claim('b',60)
    assert new['id'] == old['id'] and new['lease_token'] != old['lease_token']
    for attempt, reply in [(new,'ok'), (old,'late')]:
        marker = leases.current.set(attempt['lease_token'])
        try:
            if attempt is old:
                with pytest.raises(leases.LostLease):
                    store.finish(attempt,'completed',reply)
            else:
                store.finish(attempt,'completed',reply)
        finally:
            leases.current.reset(marker)
    assert store.query("SELECT content FROM messages WHERE role='assistant'") == [{'content':'ok'}]


def schedule_root(path, pipe, slow):
    from artorias_runtime.scheduler.service import Scheduler

    class Engine:
        async def execute(self, run):
            pipe.send(('started', run['id']))
            if slow:
                await asyncio.sleep(120)
            yield 'assistant.final', {'text':'recovered'}

    async def serve():
        store = Store(path)
        scheduler = Scheduler(store,Engine(),leased=True,lease_seconds=2)
        task = asyncio.create_task(scheduler.loop())
        try:
            while not store.query("SELECT id FROM runs WHERE status='completed'"):
                if task.done():
                    await task
                await asyncio.sleep(.05)
        finally:
            task.cancel()
            from contextlib import suppress
            with suppress(asyncio.CancelledError):
                await task
    asyncio.run(serve())


def test_scheduler_takes_over_root_after_worker_is_killed(tmp_path):
    path = tmp_path/'app.sqlite'
    store = Store(path)
    rid = store.submit(store.session(),'hello','req')['id']
    ctx = multiprocessing.get_context('spawn')
    receiver, sender = ctx.Pipe(duplex=False)
    first = ctx.Process(target=schedule_root,args=(str(path),sender,True))
    second = ctx.Process(target=schedule_root,args=(str(path),sender,False))
    first.start()
    try:
        assert receiver.poll(10) and receiver.recv() == ('started',rid)
        second.start()
        first.kill()
        first.join()
        assert receiver.poll(15) and receiver.recv() == ('started',rid)
        second.join(10)
        assert second.exitcode == 0
        assert store.query("SELECT content FROM messages WHERE role='assistant'")==[{'content':'recovered'}]
    finally:
        for process in (first,second):
            if process.is_alive():
                process.kill()
                process.join()
        receiver.close()
        sender.close()


def test_open_registration_and_login_scope_cloud_sessions(tmp_path):
    from artorias_cloud_app.accounts import CloudAccounts

    path = tmp_path / 'app.sqlite'
    store = Store(path)
    WorkspaceCatalog(store)
    api_identities = CloudAccounts(store, 'shared service credential')
    runtime_identities = CloudAccounts(Store(path), 'shared service credential')
    commands = UserCommands(store, AssistantService(store))
    with TestClient(command_app(commands, 'service', identities=runtime_identities)) as internal:
        internal.headers['authorization'] = 'Bearer service'
        app = user_app(RuntimeCommandClient(internal), api_identities)
        app.include_router(api_identities.router())
        with TestClient(app) as client:
            alice = {'username': 'Alice', 'email': 'alice@example.com', 'password': 'alice password'}
            first = client.post('/api/auth/register', json=alice)
            assert first.status_code == 201
            profile = first.json()
            other = client.post('/api/auth/register', json={
                'username': 'Bob', 'email': 'bob@example.com', 'password': 'bob password',
            }).raise_for_status().json()
            assert client.post('/api/auth/register', json={**alice, 'email': 'another@example.com'}).status_code == 409
            assert client.post('/api/auth/login', json={
                'identifier': 'Alice', 'password': 'wrong',
            }).status_code == 401
            login = client.post('/api/auth/login', json={
                'identifier': 'ALICE@EXAMPLE.COM', 'password': alice['password'],
            }).raise_for_status().json()
            assert login['user']['id'] == profile['user']['id']
            assert 'password' not in login['user']
            alice_headers = {'Authorization': 'Bearer ' + login['access_token']}
            bob_headers = {'Authorization': 'Bearer ' + other['access_token']}
            sid = client.post('/api/sessions', headers=alice_headers).raise_for_status().json()['id']
            assert client.get('/api/sessions', headers=bob_headers).json() == []
            assert client.get(f'/api/sessions/{sid}/events', headers=bob_headers).status_code == 404
            assert client.get('/api/sessions', headers={'Authorization': bob_headers['Authorization'] + 'x'}).status_code == 401
            owner = store.query('SELECT principal FROM session_owners WHERE session=?', (sid,))[0]
            assert owner['principal'] == profile['user']['id']
            stored = store.query('SELECT password_hash FROM users WHERE id=?', (owner['principal'],))[0]
            assert alice['password'] not in stored['password_hash']
