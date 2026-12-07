import asyncio
import json
from uuid import uuid4
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import httpx
import pytest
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
    from artorias_local_app.search_process import local_search
    monkeypatch.setenv('ARTORIAS_SEARCH_MODE','remote')
    monkeypatch.delenv('ARTORIAS_SEARCH_URL',raising=False)
    with local_search(tmp_path,'managed') as child:
        with httpx.Client(trust_env=False) as client:
            assert client.get(os.environ['ARTORIAS_SEARCH_URL']+'/readyz',headers={
                'Authorization':'Bearer '+os.environ['ARTORIAS_SEARCH_TOKEN']}).is_success
    assert child.poll() is not None and 'ARTORIAS_SEARCH_URL' not in os.environ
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
    env = dict(os.environ,PYTHONPATH=os.pathsep.join(str(p.resolve()) for p in (Path('src'),Path('services/search/src'))),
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
    env = dict(os.environ, ARTORIAS_SEARCH_MODE='remote',
               PYTHONPATH=os.pathsep.join(str(p.resolve()) for p in (Path('src'), Path('services/search/src'))))
    log = tmp_path/'startup.log'
    with log.open('w') as output:
        proc = subprocess.Popen([sys.executable, '-c', 'from artorias_local_app.main import main; main()',
                             '--search', 'managed', '--port', str(port), '--no-browser', '--data', str(tmp_path)],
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


def test_device_workspace_provision_is_user_scoped(tmp_path):
    from artorias_runtime.application.user_sessions import UserCommands
    from artorias_runtime.workspace.provisioning import provision
    from artorias_runtime.workspace.catalog import WorkspaceCatalog
    from artorias_shared.identity import principal

    store = Store(tmp_path/'app.sqlite')
    WorkspaceCatalog(store)
    entry = dict(user='alice', workspace_id='project', location_id='vm-1',
                 kind='cloud_storage', root='project')
    provision(store, [entry])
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
        with pytest.raises(ValueError, match='其他用户'):
            provision(store, [dict(entry,user='bob')])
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
