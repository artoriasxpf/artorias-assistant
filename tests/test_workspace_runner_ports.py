"""Run the same contracts in process and through Gateway and Device."""
import asyncio
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic

import httpx
import pytest
from fastapi.testclient import TestClient

from artorias_device.channel import Device
from artorias_device.workspace.local_workspace import DeviceWorkspaceFiles
from artorias_device_gateway.app import Mailbox, gateway_app
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tools.execution_service import ExecutionService
from artorias_runtime.tools.workspace_execution import workspace_execution
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_runtime.workspace.connectors.runner import GatewayRunnerClient
from artorias_runtime.workspace.routing import WorkspaceService
from artorias_runtime.workspace.connectors.gateway import GatewayChanges, GatewayWorkspaceFiles
from artorias_shared.execution.models import DirectoryAccessError
from artorias_shared.execution.workspace import WorkspaceJob
from artorias_shared.ports.execution import WorkspaceRunnerPort
from artorias_shared.workspace import (
    UnsupportedCapability, VersionConflict, WorkspaceAnalysisEntriesPort,
    WorkspaceAnalysisPort, WorkspaceContext, WorkspaceMoveEndpoint, WorkspaceFilesPort,
)

LOCATION = 'test-device'
AUTH = {'Authorization': 'Bearer device'}
URL = 'http://127.0.0.1'


@pytest.fixture(params=['local', 'gateway'])
def deployment(request, tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    device = Device(dict(data=str(tmp_path / 'device'), location_id=LOCATION, kind='device_fs',
                         workspaces={'ws': {'root': str(root), 'access': 'write'}}))
    mailbox = Mailbox(tmp_path / 'mailbox.sqlite')
    app = gateway_app(mailbox, {LOCATION: {'device': 'device', 'runtime': 'runtime'}}, timeout=3)
    return request.param, root, device, app


@pytest.fixture
def workspace(deployment, tmp_path, monkeypatch):
    mode, root, device, app = deployment
    context = WorkspaceContext('session')
    binding = dict(id='ws', location_id=LOCATION, kind='device_fs', root=str(root),
                   blob_root=str(device.data / 'blobs'))
    if mode == 'local':
        yield mode, device.connector.open(binding, context)
        return

    store = Store(tmp_path / 'runtime.sqlite')
    GatewayChanges(store)
    with TestClient(app, base_url=URL) as client:
        stop = Event()
        errors = []

        def serve_device():
            try:
                while not stop.is_set():
                    message = client.get(f'/devices/{LOCATION}/next', headers=AUTH).json()
                    if message:
                        receipt = asyncio.run(device.receive(message))
                        client.post(f'/devices/{LOCATION}/receipts/{message["id"]}',
                                    headers=AUTH, json=receipt).raise_for_status()
                    else:
                        stop.wait(.01)
            except Exception as error:
                errors.append(error)

        @contextmanager
        def transport(**_):
            yield client

        monkeypatch.setattr(httpx, 'Client', transport)
        thread = Thread(target=serve_device, daemon=True)
        thread.start()
        try:
            yield mode, GatewayWorkspaceFiles(GatewayRunnerClient(f'{URL}/routes/{LOCATION}', 'runtime', transport='http'),
                                     binding, context, store)
        finally:
            stop.set()
            thread.join(timeout=4)
        assert not thread.is_alive() and not errors


def test_workspace_file_contract(workspace):
    _, files = workspace
    assert isinstance(files, WorkspaceFilesPort)
    assert files.describe()['id'] == 'ws'
    assert files.head('docs/a.txt') is None
    with pytest.raises(FileNotFoundError):
        files.read('missing.txt')
    files.write('docs/a.txt', '初稿', expected=None)
    original = files.read_version('docs/a.txt')
    assert isinstance(original, tuple)
    assert original[0] == '初稿'
    changed = files.write('docs/a.txt', '修订', expected=original[1])
    with pytest.raises(VersionConflict):
        files.write('docs/a.txt', '覆盖', expected=original[1])
    assert files.revert(changed['change_id'])
    assert files.read_version('docs/a.txt') == original
    files.write_bytes('docs/raw.bin', b'\xff\x00', expected=None)
    data, version = files.read_binary_version('docs/raw.bin')
    assert isinstance(files.read_binary_version('docs/raw.bin'), tuple)
    assert data == files.read_bytes('docs/raw.bin') == b'\xff\x00'
    assert files.files_under('docs') == ['a.txt', 'raw.bin']
    assert files.files() == ['docs/a.txt', 'docs/raw.bin']
    assert {e['path'] for e in files.list_directory('docs')} == {'a.txt', 'raw.bin'}
    assert files.tree('.', max_depth=2, max_entries=1, include_hidden=False)['truncated'] is True
    files.delete_version('docs/raw.bin', expected=version)
    assert files.head('docs/raw.bin') is None
    assert files.delete('docs/a.txt')
    assert not files.files()


def test_runtime_workspace_policy_and_revert_contract(workspace, tmp_path, monkeypatch):
    from artorias_cloud_app.devices import DeviceDirectory, WorkspaceRegistration
    from artorias_local_app.bootstrap import build_registry
    from artorias_runtime.application.user_sessions import UserCommands
    from artorias_runtime.workspace.catalog import WorkspaceCatalog
    from artorias_runtime.workspace.connectors.gateway import gateway_registry
    from artorias_runtime.workspace.routing import WorkspaceService
    from artorias_shared.identity import principal

    mode, files = workspace
    root = tmp_path / 'project'
    if mode == 'local':
        monkeypatch.delenv('ARTORIAS_WORKSPACE', raising=False)
        data = tmp_path / 'runtime-state'
        data.mkdir()
        store = Store(data / 'app.sqlite')
        catalog = WorkspaceCatalog(store)
        registry = build_registry(store)
        sid = store.session()
        original = catalog.register('Original', str(root), persistent=False)['id']
        other = catalog.register('Other', str(tmp_path / 'other'))['id']

        def set_access(access):
            catalog.select(sid, original, access)
    else:
        store = files.store
        catalog = WorkspaceCatalog(store)
        registry = gateway_registry(store, [('device_fs', LOCATION, files.route)])
        owner = principal.set('owner')
        try:
            commands = UserCommands(store, None)
            sid = commands.create_session()['id']
            other = commands.workspace(sid)['id']
        finally:
            principal.reset(owner)
        with store.tx() as db:
            db.execute('INSERT INTO devices(id,owner_user_id,name,credential_hash) VALUES(?,?,?,?)',
                       (LOCATION, 'owner', 'Mac', 'hash'))
            db.execute("INSERT INTO workspace_locations(id,kind,root,blob_root,device_id) VALUES(?,'device_fs','/','',?)",
                       (LOCATION, LOCATION))
        original = 'ws'
        devices = DeviceDirectory(store)

        def set_access(access):
            devices.publish_workspace(LOCATION, original, WorkspaceRegistration(name='Original', access=access))
            catalog.select(sid, original)

    (root / 'file.txt').write_text('original')
    set_access('read')
    readonly = WorkspaceService(store, sid, registry=registry)
    assert readonly.read('file.txt') == 'original'
    readonly.authorize_execution('read')
    with pytest.raises(PermissionError, match='仅授权读取'):
        readonly.write('file.txt', 'blocked')
    with pytest.raises(PermissionError, match='仅授权读取'):
        readonly.authorize_execution('write')
    set_access('write')
    active = WorkspaceService(store, sid, 'write-run', registry=registry)
    active.authorize_execution('write')
    changed = active.write('file.txt', 'changed')['change_id']
    catalog.select(sid, other)
    assert WorkspaceService(store, sid, registry=registry).revert(changed)
    assert (root / 'file.txt').read_text() == 'original'


def test_workspace_optional_contract(workspace):
    mode, files = workspace
    assert isinstance(files, WorkspaceAnalysisPort)
    if mode == 'local':
        assert isinstance(files, DeviceWorkspaceFiles)
        assert isinstance(files, WorkspaceAnalysisEntriesPort)
        assert isinstance(files, WorkspaceMoveEndpoint)
    else:
        assert not isinstance(files, WorkspaceAnalysisEntriesPort)
        assert not isinstance(files, WorkspaceMoveEndpoint)
        with pytest.raises(UnsupportedCapability, match='unsupported_capability.*move'):
            # Exercise the runtime's capability guard, not a synthetic wire operation.
            from artorias_runtime.tools.executor import WorkspaceToolExecutor
            WorkspaceToolExecutor(files).move('a', 'b')
        with pytest.raises(UnsupportedCapability, match='unsupported_capability.*grant_access'):
            WorkspaceToolExecutor(files).authorize('/a', 'read', lambda _: pytest.fail('asked for approval'))


def test_runner_lifecycle_contract(deployment, tmp_path, monkeypatch):
    mode, root, device, app = deployment
    runner = device.runner
    launches = []
    launched = asyncio.Event()

    async def launch(job, plan, tmp, *, deadline):
        launches.append(job.execution_id)
        if job.request.code == '# timeout':
            raise TimeoutError
        if job.request.code == '# cancel':
            launched.set()
            await asyncio.Event().wait()
        return {'execution_status': 'succeeded'}

    monkeypatch.setattr(runner, 'launch', launch)
    original_client = httpx.AsyncClient

    def job(suffix, code, **options):
        return WorkspaceJob.model_validate(dict(execution_id='exec_' + suffix * 40,
            workspace_id='ws', location_id=LOCATION, kind='device_fs',
            request={'code': code, 'mode': 'workspace_ro', **options}))

    monkeypatch.setenv('ARTORIAS_DEVICE_ID', LOCATION)
    runtime_data = tmp_path / 'runtime'
    runtime_data.mkdir()
    store = Store(runtime_data / 'app.sqlite')
    session = store.session()
    catalog = WorkspaceCatalog(store)
    binding = catalog.register('project', str(root))
    catalog.select(session, binding['id'])
    device.config['workspaces'][binding['id']] = device.config['workspaces']['ws']
    ws = WorkspaceService(store, session)

    async def exercise(port: WorkspaceRunnerPort):
        assert isinstance(port, WorkspaceRunnerPort)
        with pytest.raises(KeyError):
            await port.status('exec_' + 'f' * 40)
        service = ExecutionService(tmp_path, store, runners={('device_fs', catalog.device_id): port})
        approvals = []
        def deny(card):
            approvals.append(card)
            return 'reject'
        result = await workspace_execution(service, ws, 'denied', job('e', 'pass').request,
                                           deny, lambda *_: None, 'run_python')
        assert result['execution_status'] == 'rejected' and result['phase'] == 'authorization'
        assert len(approvals) == 1 and approvals[0]['plan_hash']
        assert not launches

        if mode == 'local':
            assert {'commands', 'live_modes'} <= port.capabilities().keys()
        with pytest.raises(PermissionError):
            device.config['workspaces']['ws']['access'] = 'read'
            try:
                await port.prepare(job('e', 'pass', mode='workspace_rw'))
            finally:
                device.config['workspaces']['ws']['access'] = 'write'
        with pytest.raises(DirectoryAccessError) as error:
            await port.prepare(job('d', 'pass', read_roots=['/definitely-not-a-workspace']))
        assert error.value.details['path'] == '/definitely-not-a-workspace'
        for suffix, code, expected in [('a', 'pass', 'succeeded'), ('b', '# timeout', 'timed_out'),
                                       ('c', '# cancel', 'cancelled')]:
            spec = job(suffix, code)
            eid = spec.execution_id
            plan = await port.prepare(spec)
            assert await port.prepare(spec) == plan
            with pytest.raises(ValueError, match='批准的执行计划不匹配'):
                await port.start(eid, '0' * 64)
            assert (await port.status(eid))['execution_status'] == 'prepared'
            await port.start(eid, plan['plan_hash'])
            if suffix == 'c':
                await asyncio.wait_for(launched.wait(), 2)
                await port.cancel(eid)
            until = monotonic() + 3
            result = await port.status(eid)
            while result['execution_status'] == 'running' and monotonic() < until:
                await asyncio.sleep(.01)
                result = await port.status(eid)
            assert result['execution_status'] == expected
            assert result['timed_out'] == (suffix == 'b')
            assert launches.count(eid) == 1

    async def run():
        if mode == 'local':
            await exercise(runner)
            return
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **options: original_client(
            transport=httpx.ASGITransport(app=app), **options))
        async with original_client(transport=httpx.ASGITransport(app=app), base_url=URL,
                                   headers=AUTH) as client:
            async def poll():
                while True:
                    if not await device.sync(client):
                        await asyncio.sleep(.01)

            worker = asyncio.create_task(poll())
            try:
                await exercise(GatewayRunnerClient(f'{URL}/routes/{LOCATION}', 'runtime', transport='http'))
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_remote_artifact_by_id(workspace):
    mode, files = workspace
    if mode == 'local':
        receipt = files.write('local.txt','original')
        assert files.change_content(receipt['change_id'],receipt['version']) == b'original'
        return
    from artorias_cloud_app.devices import DeviceDirectory, WorkspaceRegistration
    from artorias_runtime.application.user_sessions import UserCommands
    from artorias_runtime.tasks.repository import TaskRepository
    from artorias_runtime.tasks.verification import available_evidence, resolve
    from artorias_runtime.tasks.models import FinishStep
    from artorias_runtime.workspace.connectors.gateway import gateway_registry
    from artorias_runtime.tools.artifacts import artifact_tool
    from artorias_shared.identity import principal
    import json

    store=files.store
    TaskRepository(store)
    catalog=WorkspaceCatalog(store)
    registry=gateway_registry(store,[('device_fs',LOCATION,files.route)])
    owner=principal.set('owner')
    try:
        commands=UserCommands(store,None,registry=registry)
        sid=commands.create_session()['id']
        old=commands.workspace(sid)['id']
        with store.tx() as db:
            db.execute('INSERT INTO devices(id,owner_user_id,name,credential_hash) VALUES(?,?,?,?)',
                       (LOCATION,'owner','Mac','hash'))
            db.execute("INSERT INTO workspace_locations(id,kind,root,blob_root,device_id) VALUES(?,'device_fs','/','',?)",
                       (LOCATION,LOCATION))
        DeviceDirectory(store).publish_workspace(LOCATION,'ws',WorkspaceRegistration(name='remote',access='write'))
        catalog.select(sid,'ws')
        ws=WorkspaceService(store,sid,'r',registry=registry,step_key='k')
        ws.task='task'
        receipt=ws.write_bytes('output.txt',b'remote',expected=None,operation_id='download_id')
        ref=receipt['change_id']
        ws.write('output.txt','new bytes')
        catalog.select(sid,old)
        assert commands.workspace_artifact(sid,ref)['content']==b'remote'
        assert artifact_tool(ws).invoke({'artifact_id':ref})['text']=='remote'
        run={'id':'r','session':sid}
        assert ref in [e['ref'] for e in available_evidence(store,run,'task','k')]
        assert ref not in [e['ref'] for e in available_evidence(store,run,'task','other')]
        step={'key':'k','task':'task','scope':json.dumps({'step_spec':{'local_reviews':{},'criterion_refs':[]}}),
              'effective_requirements':json.dumps({'criteria':{}})}
        result=FinishStep(step_outcome='completed',final_text='done',deliveries=[dict(artifact_id=ref,role='report')])
        evidence,_,_=resolve(store,run,step,result,registry=registry)
        assert evidence[ref]['version']==receipt['version']
        with store.tx() as db:
            db.execute("DELETE FROM device_workspace_access WHERE workspace_id='ws'")
        with pytest.raises(PermissionError):
            commands.workspace_artifact(sid,ref)
    finally:
        principal.reset(owner)
