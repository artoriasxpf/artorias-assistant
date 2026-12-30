import asyncio
import json
from uuid import uuid4
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from artorias_device.channel import Device
from artorias_device_gateway.app import gateway_app, Mailbox
from artorias_runtime.workspace.connectors.gateway import GatewayWorkspaceConnector,GatewayChanges
from artorias_runtime.workspace.connectors.runner import GatewayRunnerClient
from artorias_runtime.storage.sqlite import Store
from artorias_shared.workspace import WorkspaceContext


def test_device_journal_replay_and_file_rollback(tmp_path):
    root = tmp_path/'project'
    root.mkdir()
    (root/'a.txt').write_text('before')
    config = dict(data=str(tmp_path/'device'),workspaces={'wid':{'root':str(root),'access':'write'}},
                  location_id='mac',kind='device_fs')
    device = Device(config)
    def operation(method,*args):
        import time
        return dict(id=str(uuid4()),deadline=time.time()+60,operation='workspace',payload={
            'workspace_id':'wid','context':{'session_id':'session'},'method':method,'args':list(args),'kwargs':{}})
    write = operation('write','a.txt','after')
    result = asyncio.run(device.receive(write))
    assert result['status']==200 and (root/'a.txt').read_text()=='after'
    assert asyncio.run(Device(config).receive(write)) == result
    result = asyncio.run(device.receive(operation('revert',result['body']['result']['change_id'])))
    assert result['status']==200 and (root/'a.txt').read_text()=='before'
    config['workspaces']['wid']['access']='read'
    assert asyncio.run(device.receive(operation('delete','a.txt')))['status']==403


def test_gateway_auth_delivery_confirm_and_duplicate(tmp_path):
    mailbox = Mailbox(tmp_path/'gateway.sqlite')
    creds = {'mac':{'device':'dev','runtime':'rt'},'vm':{'device':'dev2','runtime':'rt2'}}
    with TestClient(gateway_app(mailbox,creds,timeout=3)) as client, ThreadPoolExecutor(1) as pool:
        key = str(uuid4())
        headers={'Authorization':'Bearer rt','X-Request-ID':key}
        def submit():
            return client.post('/routes/mac/status',headers=headers,json={'execution_id':'e'})
        pending = pool.submit(submit)
        import time
        for _ in range(40):
            msg = client.get('/devices/mac/next',headers={'Authorization':'Bearer dev'}).json()
            if msg: break
            time.sleep(.03)
        assert msg['id']==key
        assert client.get('/devices/vm/next',headers={'Authorization':'Bearer dev'}).status_code==401
        assert client.post('/devices/mac/receipts/'+key,headers={'Authorization':'Bearer dev'},
                           json={'status':200,'body':{'status':'ready'}}).is_success
        assert pending.result().json()==submit().json()=={'status':'ready'}
        assert client.post('/routes/mac/status',headers=headers,json={'execution_id':'another'}).status_code==409


def test_managed_search_lifecycle(tmp_path,monkeypatch):
    import os
    from artorias_local_app.memory_process import local_memory
    monkeypatch.setenv('ARTORIAS_MEMORY_MODE','remote')
    monkeypatch.delenv('ARTORIAS_MEMORY_URL',raising=False)
    with local_memory(tmp_path,'managed') as child:
        with httpx.Client(trust_env=False) as client:
            assert client.get(os.environ['ARTORIAS_MEMORY_URL']+'/readyz',headers={
                'Authorization':'Bearer '+os.environ['ARTORIAS_MEMORY_TOKEN']}).is_success
    assert child.poll() is not None and 'ARTORIAS_MEMORY_URL' not in os.environ
    assert (tmp_path/'search'/'search.sqlite').is_file()


def test_real_gateway_device_and_server_workspace(tmp_path):
    import os
    import subprocess
    import sys
    from test_cloud_commands import launch
    from artorias_runtime.workspace.routing import WorkspaceService
    from artorias_runtime.workspace.catalog import WorkspaceCatalog
    from artorias_runtime.workspace.connectors.gateway import gateway_registry

    root = tmp_path/'files'
    root.mkdir()
    (root/'a.txt').write_text('original')
    server_dir = tmp_path/'server'
    server_dir.mkdir()
    store = Store(server_dir/'app.sqlite')
    sid = store.session()
    catalog = WorkspaceCatalog(store)
    # Physical path is known only to the device. Runtime stores a logical cloud path.
    ws = catalog.register('VM project','example-project','cloud_storage')
    catalog.select(sid,ws['id'])
    location = ws['location_id']
    cfg = tmp_path/'routes.json'
    cfg.write_text(json.dumps([dict(location_id=location,runtime_token_env='RT',device_token_env='DEV')]))
    env = dict(os.environ,PYTHONPATH=os.pathsep.join(str(p.resolve()) for p in (Path('src'),Path('services/memory/src'))),
               ARTORIAS_DATA=str(server_dir),ARTORIAS_GATEWAY_ROUTES=str(cfg),RT='r'*32,DEV='d'*32)
    with launch('artorias_device_gateway.app:create_app',env,
                lambda c:c.get('/devices/x/next').status_code==401) as (url,client):
        config = tmp_path/'device.json'
        config.write_text(json.dumps(dict(data=str(tmp_path/'device'),kind='cloud_storage',location_id=location,
                          workspaces={ws['id']:{'root':str(root),'access':'write'}},
                          gateway_url=url,token_env='DEV')))
        env['ARTORIAS_RUNNER_CONFIG']=str(config)
        def start():
            return subprocess.Popen([sys.executable,'-c','from artorias_device.channel import main; main()'],env=env)
        child=start()
        try:
            runner = GatewayRunnerClient(url+'/routes/'+location,env['RT'])
            registry = gateway_registry(store,[('cloud_storage',location,runner)])
            service = WorkspaceService(store,sid,registry=registry)
            data,version = service.read_version('a.txt')
            assert data=='original'
            changed = service.write('a.txt','updated',version)
            assert (root/'a.txt').read_text()=='updated'
            child.terminate()
            child.wait(timeout=5)
            child=start()
            endpoint=registry.get('cloud_storage',location).open(ws,WorkspaceContext(sid))
            assert endpoint.change_content(changed['change_id'],version)==b'original'
            assert service.revert(changed['change_id'])
            assert (root/'a.txt').read_text()=='original'
            assert len(registry.list_changes(sid))==2
            # The Runtime only knows a logical cloud path; stat versions are captured on Device.
            from artorias_runtime.automations.service import Automations, Rule
            from artorias_runtime.automations.sources import WorkspaceFileSource
            (root/'incoming').mkdir()
            clock=[100]
            automation=Automations(store,lambda:clock[0],file_source=WorkspaceFileSource(registry))
            rid=automation.create(Rule(session_id=sid,goal='process file',kind='file',
                directory='incoming',suffix='.mp4',stable_seconds=2))['id']
            (root/'incoming'/'clip.mp4').write_bytes(b'content')
            (root/'incoming'/'outside.mp4').symlink_to(root/'a.txt')
            automation.tick();clock[0]+=3;automation.tick()
            events=automation.history(rid)
            assert len(events)==1 and json.loads(events[0]['payload'])['path']=='incoming/clip.mp4'
            async def check_runtime_socket():
                try:
                    # Both correlated requests use the same persistent Runtime connection.
                    results = await asyncio.gather(*(runner.status('exec_' + ch*40) for ch in 'ab'),
                                                   return_exceptions=True)
                    assert all(isinstance(result, KeyError) for result in results)
                    assert runner.socket.connection is not None
                finally:
                    await runner.close()

            asyncio.run(check_runtime_socket())
            assert client.get('/routes/'+location+'/presence',headers=runner.headers).json()['online']
        finally:
            child.terminate()
            child.wait(timeout=5)


@pytest.mark.skipif(__import__('os').name != 'posix', reason='SIGTERM lifecycle is POSIX-specific')
def test_local_cli_sigterm_reaps_managed_search(tmp_path):
    import os
    import socket
    import subprocess
    import sys
    import time

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, ARTORIAS_MEMORY_MODE='remote',
               PYTHONPATH=os.pathsep.join(str(p.resolve()) for p in (Path('src'), Path('services/memory/src'))))
    log = tmp_path/'startup.log'
    with log.open('w') as output:
        proc = subprocess.Popen([sys.executable, '-c', 'from artorias_local_app.main import main; main()',
                             '--memory', 'managed', '--port', str(port), '--no-browser', '--data', str(tmp_path)],
                            env=env, stderr=output)
    children = []
    try:
        deadline = time.monotonic() + 30
        with httpx.Client(trust_env=False, timeout=1) as client:
            while time.monotonic() < deadline:
                assert proc.poll() is None
                try:
                    if client.get(f'http://127.0.0.1:{port}/bootstrap').is_success:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(.1)
            else:
                pytest.fail('local CLI did not become ready')
        import re
        children = [int(pid) for pid in re.findall(r'Started server process \[(\d+)\]',log.read_text())
                    if int(pid) != proc.pid]
        assert children and (tmp_path/'search'/'search.sqlite').is_file()
        proc.terminate()
        proc.wait(timeout=10)
        for pid in children:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)


def test_published_device_workspace_is_user_scoped(tmp_path):
    from artorias_cloud_app.devices import DeviceDirectory, WorkspaceRegistration
    from artorias_runtime.application.user_sessions import UserCommands
    from artorias_runtime.workspace.catalog import WorkspaceCatalog
    from artorias_shared.identity import principal

    store = Store(tmp_path/'app.sqlite')
    WorkspaceCatalog(store)
    devices = DeviceDirectory(store)
    device = devices.register('alice', 'Mac')
    devices.publish_workspace(device['location_id'], 'project', WorkspaceRegistration(name='Project', access='read'))
    commands = UserCommands(store, None)
    token = principal.set('alice')
    try:
        sid = commands.create_session()['id']
        assert commands.select_workspace(sid,'project')['id'] == 'project'
        principal.set('bob')
        bob = commands.create_session()['id']
        assert 'project' not in {w['id'] for w in commands.workspaces()}
        with pytest.raises(KeyError):
            commands.select_workspace(bob,'project')
        with pytest.raises(KeyError):
            commands.select_workspace(sid,'project')
        other = devices.register('bob', 'Other Mac')
        with pytest.raises(HTTPException, match='Workspace ID 已被使用'):
            devices.publish_workspace(other['location_id'], 'project', WorkspaceRegistration(name='Project', access='write'))
    finally:
        principal.reset(token)


def test_gateway_restart_recovers_unconfirmed_command_and_receipt(tmp_path):
    import time
    from artorias_device_gateway.app import Receipt

    path = tmp_path/'state.sqlite'
    key = str(uuid4())
    initial = Mailbox(path)
    initial.enqueue('device',key,'status',{'execution_id':'e'},time.time()+20)
    recovered = Mailbox(path)
    assert recovered.poll('device')['id'] == key
    receipt = Receipt(status=200, body={'done':True})
    recovered.confirm('device',key,receipt)
    reopened = Mailbox(path)
    reopened.confirm('device',key,receipt)
    assert reopened.result('device',key) == receipt.model_dump()
    assert reopened.poll('device') is None


def test_existing_device_tables_migrate_and_preserve_registration(tmp_path):
    from contextlib import closing
    import sqlite3
    from artorias_cloud_app.devices import DeviceDirectory
    from artorias_runtime.workspace.catalog import WorkspaceCatalog

    path = tmp_path / 'app.sqlite'
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE cloud_devices(id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, credential_hash TEXT NOT NULL);
            INSERT INTO cloud_devices VALUES('mac','alice','Mac','saved-digest');
            CREATE TABLE cloud_device_links(ticket_hash TEXT PRIMARY KEY,owner TEXT NOT NULL,challenge TEXT NOT NULL,expires INTEGER NOT NULL);
            INSERT INTO cloud_device_links VALUES('ticket','alice','challenge',1);
            CREATE TABLE cloud_device_workspaces(workspace_id TEXT PRIMARY KEY,device_id TEXT NOT NULL,access TEXT NOT NULL);
            INSERT INTO cloud_device_workspaces VALUES('docs','mac','read');
            CREATE TABLE device_location_owners(location TEXT PRIMARY KEY,principal TEXT NOT NULL);
            INSERT INTO device_location_owners VALUES('mac','alice'),('static','alice');
            CREATE TABLE workspace_locations(id TEXT PRIMARY KEY,kind TEXT NOT NULL,root TEXT NOT NULL,blob_root TEXT NOT NULL);
            INSERT INTO workspace_locations VALUES('mac','device_fs','/',''),('static','cloud_storage','/','');
            CREATE TABLE workspaces(id TEXT PRIMARY KEY,location_id TEXT NOT NULL,name TEXT NOT NULL,root TEXT NOT NULL,UNIQUE(location_id,root));
            INSERT INTO workspaces VALUES('docs','mac','Docs','docs'),('legacy','static','Legacy','legacy');
            CREATE TABLE gateway_devices(location TEXT PRIMARY KEY,last_seen REAL NOT NULL);
            INSERT INTO gateway_devices VALUES('mac',12345);
            CREATE TABLE gateway_capabilities(location TEXT PRIMARY KEY,bash INTEGER NOT NULL,live INTEGER NOT NULL);
            INSERT INTO gateway_capabilities VALUES('mac',1,1);
        """)
    store = Store(path)
    mailbox = Mailbox(path, store=store)
    assert DeviceDirectory(store).device_at('mac') == {'id': 'mac', 'credential_hash': 'saved-digest'}
    assert [workspace['id'] for workspace in WorkspaceCatalog(store).for_owner('alice')] == ['docs']
    assert mailbox.capabilities('mac') == {'commands': ['bash'], 'live_modes': ['workspace_ro', 'workspace_rw']}
    assert store.query('SELECT last_seen FROM device_presence')[0]['last_seen'] == 12345
    assert store.query('SELECT owner_user_id FROM device_link_tickets') == [{'owner_user_id': 'alice'}]
    names = {row['name'] for row in Store(path).query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not names & {'cloud_devices', 'cloud_device_links', 'cloud_device_workspaces', 'device_location_owners',
                        'gateway_devices', 'gateway_capabilities'}


def test_websocket_push_request_correlation_and_receipt_replay(tmp_path):
    from starlette.websockets import WebSocketDisconnect

    mailbox = Mailbox(tmp_path/'mailbox.sqlite')
    credentials = {'mac': {'device': 'device-secret', 'runtime': 'runtime-secret'}}
    device_headers = {'Authorization': 'Bearer device-secret'}
    runtime_headers = {'Authorization': 'Bearer runtime-secret'}
    first, second = str(uuid4()), str(uuid4())
    with TestClient(gateway_app(mailbox, credentials, timeout=4)) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/devices/mac/ws', headers=runtime_headers):
                pytest.fail('Runtime credentials must not open a device socket')
        with client.websocket_connect('/routes/mac/ws', headers=runtime_headers) as runtime:
            with client.websocket_connect('/devices/mac/ws', headers=device_headers) as device:
                device.send_json({'type': 'hello', 'bash': True, 'live': True})
                with pytest.raises(WebSocketDisconnect) as busy:
                    with client.websocket_connect('/devices/mac/ws', headers=device_headers) as peer:
                        peer.receive_json()
                assert busy.value.code == 1013
                for key in (first, second):
                    runtime.send_json({'type': 'request', 'id': key, 'operation': 'status',
                                       'payload': {'execution_id': key}})
                delivered = {device.receive_json()['id'], device.receive_json()['id']}
                assert delivered == {first, second}
                device.send_json({'type': 'receipt', 'id': second,
                                  'receipt': {'status': 200, 'body': {'id': second}}})
                assert runtime.receive_json()['id'] == second
                # Simulate disconnect before the device consumes the ACK.
            with client.websocket_connect('/devices/mac/ws', headers=device_headers) as device:
                device.send_json({'type': 'hello'})
                for key in (second, first):
                    device.send_json({'type': 'receipt', 'id': key,
                                      'receipt': {'status': 200, 'body': {'id': key}}})
                    assert device.receive_json() == {'type': 'ack', 'id': key}
                assert runtime.receive_json()['id'] == first
            runtime.send_json({'type': 'request', 'id': first, 'operation': 'status',
                               'payload': {'execution_id': 'different'}})
            assert runtime.receive_json()['status'] == 409


def test_device_socket_result_wait_does_not_block_cancel(tmp_path):
    import time

    async def scenario():
        root = tmp_path/'project'
        root.mkdir()
        device = Device(dict(data=str(tmp_path/'device'), workspaces={'ws': str(root)},
                             location_id='mac', kind='device_fs'))
        eid = 'exec_' + 'a'*40
        requests, replies = asyncio.Queue(), asyncio.Queue()

        class Socket:
            def __aiter__(self):
                return self

            async def __anext__(self):
                value = await requests.get()
                if value is None:
                    raise StopAsyncIteration
                return json.dumps(value)

            async def send(self, value):
                await replies.put(json.loads(value))

        async def execute(msg):
            if msg['operation'] == 'cancel':
                device.runner.active[eid].cancel()
                await asyncio.gather(device.runner.active[eid], return_exceptions=True)
            return {'execution_status': 'cancelled'}

        async def status(_):
            active = not device.runner.active[eid].done()
            return {'execution_status': 'running' if active else 'cancelled'}

        device.execute = execute
        device.runner.status = status
        job = asyncio.create_task(asyncio.Event().wait())
        device.runner.active[eid] = job
        session = asyncio.create_task(device.socket_session(Socket()))
        try:
            async with asyncio.timeout(4):
                assert (await replies.get())['type'] == 'hello'
                keys = {op: str(uuid4()) for op in ('wait_execution', 'cancel')}
                for op, key in keys.items():
                    await requests.put({'type': 'command', 'id': key, 'operation': op,
                                        'deadline': time.time()+10, 'payload': {'execution_id': eid}})
                received = set()
                for _ in keys:
                    frame = await replies.get()
                    assert frame['type'] == 'receipt'
                    assert frame['receipt'] == {'status': 200, 'body': {'execution_status': 'cancelled'}}
                    received.add(frame['id'])
                assert received == set(keys.values())
                assert job.cancelled()
        finally:
            job.cancel()
            await requests.put(None)
            await asyncio.gather(session, job, return_exceptions=True)

    asyncio.run(scenario())
