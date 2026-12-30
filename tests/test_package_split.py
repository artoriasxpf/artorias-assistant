"""Regression tests for deployment boundaries introduced in v0.7."""
import ast
import asyncio
from pathlib import Path
import subprocess
import sys
import pytest
from artorias_shared.workspace import WorkspaceContext, ConnectorUnavailable
from artorias_device.storage.journal import SQLiteWorkspaceJournal
from artorias_device.workspace.connector import DeviceWorkspaceConnector
from artorias_runtime.workspace.connectors.remote_device import RemoteDeviceConnector
from artorias_runtime.workspace.connectors.cloud import CloudStorageConnector
from artorias_runtime.tools.executor import ExecutorRegistry, ToolExecutor
from artorias_shared.tools import ToolRequest


def test_dependency_direction():
    root = Path(__file__).resolve().parents[1]/'src'
    forbidden = {
        'artorias_shared': ('artorias_runtime', 'artorias_api', 'artorias_cloud_app', 'artorias_device', 'artorias_local_app', 'fastapi', 'langchain', 'deepagents'),
        'artorias_device': ('artorias_runtime', 'artorias_api', 'artorias_cloud_app', 'artorias_local_app', 'fastapi', 'langchain', 'deepagents'),
        'artorias_runtime': ('artorias_device', 'artorias_local_app', 'artorias_api', 'artorias_cloud_app'),
        'artorias_api': ('artorias_device', 'artorias_local_app', 'artorias_cloud_app', 'artorias_runtime.scheduler', 'artorias_runtime.agent'),
    }
    targets = [(root / package, prefixes) for package, prefixes in forbidden.items()]
    service = root.parent / 'services/memory/src/artorias_memory_service'
    assistant_dependencies = ('artorias_runtime', 'artorias_api', 'artorias_cloud_app', 'artorias_device', 'artorias_local_app', 'langchain', 'deepagents')
    targets.extend([
        (service, assistant_dependencies),
        (service / 'engine', ('fastapi',)),
    ])
    for directory, prefixes in targets:
        assert directory.is_dir()
        for path in directory.rglob('*.py'):
            allowed = prefixes
            if directory.name == 'artorias_device' and path.parent == directory/'cur':
                # CUR runs its own model. The other device operations remain LLM-independent.
                allowed = tuple(prefix for prefix in prefixes if prefix != 'langchain')
            for node in ast.walk(ast.parse(path.read_text())):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ''] if isinstance(node, ast.ImportFrom) and not node.level else []
                assert not any(name.startswith(allowed) for name in names), path


def test_device_runs_without_server_or_llm_imports(tmp_path):
    code = r"""
import sys
from pathlib import Path
class Block:
    def find_spec(self, fullname, *args):
        if fullname.startswith(('artorias_runtime', 'deepagents', 'langchain', 'fastapi')):
            raise ImportError(fullname)
sys.meta_path.insert(0, Block())
from artorias_device.storage.journal import SQLiteWorkspaceJournal
from artorias_device.workspace.local_workspace import DeviceWorkspaceFiles
root=Path(sys.argv[1]); journal=SQLiteWorkspaceJournal(root/'data/device.sqlite')
ws=DeviceWorkspaceFiles(root/'data/blobs',journal,'s','r',workspace_root=root/'project')
a=ws.write('a.txt','before',expected=None)
ws.write('a.txt','after',expected=a['version'])
change=journal.list_changes('s')[0]['id']
ws.revert(change)
assert ws.read('a.txt')=='before'
assert len(journal.list_changes('s'))==3
"""
    subprocess.run([sys.executable, '-c', code, str(tmp_path)], check=True)


def test_server_never_falls_back_to_device(tmp_path):
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.workspace.routing import WorkspaceService
    db=Store(tmp_path/'app.sqlite'); ws=WorkspaceService(db,db.session())
    with pytest.raises(ConnectorUnavailable):
        ws.write('a.txt','no fallback',expected=None)
    assert not (Path(ws.root)/'a.txt').exists()


@pytest.mark.parametrize('kind,adapter', [('device_fs',RemoteDeviceConnector),('cloud_storage',CloudStorageConnector)])
def test_connector_uses_injected_client_and_validates_location(kind,adapter):
    calls=[]; proxy=object()
    class Client:
        def open_workspace(self, workspace, context):
            calls.append((workspace,context));return proxy
    connector=adapter('location-1',Client())
    workspace={'kind':kind,'location_id':'location-1','root':'project'}
    assert connector.open(workspace,WorkspaceContext('s','r','t')) is proxy
    assert calls == [(workspace,{'session_id':'s','run_id':'r','task_id':'t'})]
    with pytest.raises(ValueError):
        connector.open(dict(workspace,location_id='wrong'),WorkspaceContext('s'))


def test_executor_registry_does_not_infer_location():
    class Executor:
        async def run_python(self, workspace, path):
            return {'path':path,'workspace':workspace}
    registry=ExecutorRegistry();registry.register('remote',Executor())
    executor=ToolExecutor(registry=registry,default_executor='remote')
    result=asyncio.run(executor.execute(ToolRequest('run_python',{'path':'a.py'}),'cloud-space'))
    assert result.payload=={'path':'a.py','workspace':'cloud-space'}
    with pytest.raises(ConnectorUnavailable):
        asyncio.run(executor.execute(ToolRequest('run_python',{'path':'a.py'},'missing'),'cloud-space'))


def test_api_does_not_start_an_injected_worker_implicitly(tmp_path):
    from fastapi.testclient import TestClient
    from artorias_runtime.storage.sqlite import Store
    from artorias_api.app import create_http_app
    from artorias_runtime.application.service import AssistantService
    class Scheduler:
        async def loop(self):
            raise AssertionError('API must not launch a worker')
    db=Store(tmp_path/'app.sqlite')
    with TestClient(create_http_app(tmp_path,db,AssistantService(db, Scheduler()))) as client:
        assert client.get('/bootstrap').status_code==200


def test_api_forwards_commands_without_a_local_scheduler(tmp_path):
    from fastapi.testclient import TestClient
    from artorias_api.app import create_http_app
    from artorias_runtime.storage.sqlite import Store

    class Commands:
        def submit_message(self, session, text, request_key):
            assert (session, text, request_key) == ('session-1', 'hello', 'key-1')
            return {'id': 'remote-run'}

        def resume_execution(self, session, step_id, generation, additional_calls, request_key):
            assert (session, step_id, generation, additional_calls) == ('session-1', 'step-1', 2, 3)
            return {'step_id': step_id}

    with TestClient(create_http_app(tmp_path, Store(tmp_path/'app.sqlite'), Commands())) as client:
        headers = {'x-artorias-token': client.get('/bootstrap').json()['token']}
        base = '/api/sessions/session-1'
        assert client.post(base+'/messages', headers=headers, json={
            'text': 'hello', 'request_key': 'key-1',
        }).json() == {'id': 'remote-run'}
        assert client.post(base+'/execution-steps/step-1/resume', headers=headers, json={
            'request_key': 'key-2', 'generation': 2, 'additional_calls': 3,
        }).json() == {'step_id': 'step-1'}
