import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from artorias_device.tools.workspace_runner import WorkspaceRunner
from artorias_device.tools.shell import ShellExecutor, SeatbeltSandbox
from artorias_local_app.bootstrap import create_workspace
from artorias_local_app.runner import create_runner_app
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tools.execution_service import ExecutionService
from artorias_runtime.tools.registry import build_tools
from artorias_runtime.workspace.catalog import WorkspaceCatalog
from artorias_shared.execution.workspace import WorkspaceJob
import artorias_runtime.tools.registry as registry


class FakeSandbox:
    name = 'seatbelt'

    def available(self):
        return True

    def wrap(self, argv, **kwargs):
        return list(argv), {'backend': self.name, 'enforcement': 'full', 'network': 'none'}


def job(request, suffix='a'):
    return WorkspaceJob.model_validate(dict(execution_id='exec_'+suffix*40, workspace_id='project',
                                            location_id='mac', kind='device_fs', request=request))


def make_runtime(tmp_path, monkeypatch, *, external_access=True):
    # Simulate the macOS runner for policy tests, without changing Python's global platform.
    from types import SimpleNamespace
    from artorias_device.tools import workspace_runner
    monkeypatch.setattr(workspace_runner, 'sys', SimpleNamespace(platform='darwin', executable=sys.executable))
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'data.txt').write_text('before')
    data = tmp_path / 'data'
    data.mkdir()
    store = Store(data / 'app.sqlite')
    catalog = WorkspaceCatalog(store)
    session = store.session()
    record = catalog.register('project', str(project))
    catalog.select(session, record['id'])
    workspace = create_workspace(store, session)
    runner = WorkspaceRunner(
        tmp_path / 'runner', lambda _: project,
        external_access=(lambda root, access: catalog._safe_root(str(root))) if external_access else None,
    )
    runner.sandbox = 'seatbelt'
    runner.shell = ShellExecutor(FakeSandbox())
    service = ExecutionService(data, store,
                               runners={('device_fs', catalog.device_id): runner})
    tools = {item.name: item for item in build_tools(workspace, lambda *_: None,
                                                    execution_service=service)}
    return project, workspace, runner, service, tools, session


def invoke(tool, args, call='call'):
    async def run():
        message = await tool.ainvoke(dict(type='tool_call', id=call, name=tool.name, args=args))
        return json.loads(message.content)
    return asyncio.run(run())


def test_runner_transport_approval_and_replay(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    runner = WorkspaceRunner(tmp_path / 'state', lambda _: project)
    runner.sandbox = 'seatbelt'
    runner.shell = ShellExecutor(FakeSandbox())
    calls = []

    async def launch(work, plan, tmp, *, deadline):
        calls.append(work.execution_id)
        return dict(execution_status='succeeded', stdout_tail='ok')

    runner.launch = launch
    token = 'a' * 32
    payload = job({'command': 'echo ok'}).model_dump(exclude_unset=True)
    with TestClient(create_runner_app(runner, token)) as client:
        assert client.post('/prepare', json=payload).status_code == 401
        client.headers.update({'Authorization': 'Bearer ' + token})
        plan = client.post('/prepare', json=payload).json()
        ref = {'execution_id': payload['execution_id']}
        assert client.post('/start', json=dict(ref, plan_hash='0' * 64)).status_code == 409
        for _ in range(2):
            client.post('/start', json=dict(ref, plan_hash=plan['plan_hash'])).raise_for_status()
        assert client.post('/status', json=ref).json()['execution_status'] == 'succeeded'
        assert calls == [payload['execution_id']]


def test_command_authorization_and_in_place_write(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_COMMAND_SHELL', '1')
    project, _, _, _, tools, _ = make_runtime(tmp_path, monkeypatch)
    prompts = []

    def approve(card):
        prompts.append(card)
        return 'approve'

    monkeypatch.setattr(registry, 'interrupt', approve)
    read = invoke(tools['run_command'], {'command': 'cat data.txt', 'mode': 'workspace_ro'}, 'read')
    assert read['execution_status'] == 'succeeded', read
    assert read['stdout_tail'] == 'before'
    assert [p['kind'] for p in prompts] == ['command_authorization']
    assert prompts[0]['capability'] == 'shell'
    assert prompts[0]['mode'] == 'workspace_ro'

    write = invoke(tools['run_command'], {'command': 'echo after > data.txt', 'mode': 'workspace_rw'}, 'write')
    assert write['execution_status'] == 'succeeded', write
    assert (project / 'data.txt').read_text() == 'after\n'
    assert prompts[-1]['write_roots']


def test_command_external_read_and_write_roots(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_COMMAND_SHELL', '1')
    _, _, _, _, tools, _ = make_runtime(tmp_path, monkeypatch)
    extra_read = tmp_path / 'read-only'
    extra_write = tmp_path / 'writable'
    extra_read.mkdir()
    extra_write.mkdir()
    (extra_read / 'input.txt').write_text('outside')
    prompts = []
    monkeypatch.setattr(registry, 'interrupt', lambda card: (prompts.append(card), 'approve')[1])
    result = invoke(tools['run_command'], {
        'command': f'cat {extra_read}/input.txt && echo changed > {extra_write}/output.txt',
        'mode': 'workspace_rw',
        'read_roots': [str(extra_read)],
        'write_roots': [str(extra_write)],
    }, 'external')
    assert result['execution_status'] == 'succeeded', result
    assert (extra_write / 'output.txt').read_text() == 'changed\n'
    kinds = [item['kind'] for item in prompts]
    assert 'file_access' in kinds
    assert kinds[-1] == 'command_authorization'
    command = prompts[-1]
    assert str(extra_read) in command['read_roots']
    assert str(extra_write) in command['write_roots']


def test_shell_requires_explicit_enable(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_COMMAND_SHELL', '0')
    _, _, _, _, tools, _ = make_runtime(tmp_path, monkeypatch)
    result = invoke(tools['run_command'], {'command': 'echo no'}, 'disabled')
    assert result['execution_status'] == 'failed'
    assert '未启用' in result['error']


def test_runtime_execution_schema_only_accepts_in_place_parameters():
    from pydantic import ValidationError
    from artorias_runtime.tools.schemas.execution import CommandArguments, RunPythonArguments

    command = CommandArguments.model_validate({'tool_call_id': 'test', 'command': 'echo hi'})
    assert command.to_request().mode == 'workspace_ro'
    assert command.to_request().command == 'echo hi'
    for schema, base in ((CommandArguments, {'command': 'echo hi'}),
                         (RunPythonArguments, {'code': 'pass'})):
        fields = schema.model_json_schema()['properties']
        assert fields['mode']['enum'] == ['workspace_ro', 'workspace_rw']
        for field in ('inputs', 'output', 'code_directory', 'allow_delete', 'execution_hint'):
            assert field not in fields
            with pytest.raises(ValidationError):
                schema.model_validate({'tool_call_id': 'test', **base, field: None})
        for mode in ('workspace_copy', 'isolated'):
            with pytest.raises(ValidationError):
                schema.model_validate({'tool_call_id': 'test', **base, 'mode': mode})


def test_seatbelt_profile_contains_roots_and_denies_network(tmp_path):
    from artorias_device.tools.seatbelt import DYLD_CACHE_READ_PATHS, DYLD_ROOT_READ_RULE, build_profile

    profile = SeatbeltSandbox().profile(
        read_roots=[str(tmp_path / 'read')], write_roots=[str(tmp_path / 'write')],
        cwd=str(tmp_path),
    )
    assert '(deny default)' in profile
    assert str(tmp_path / 'read') in profile
    assert str(tmp_path / 'write') in profile
    assert 'process-fork' in profile
    assert '(deny network*)' in profile
    assert DYLD_ROOT_READ_RULE in profile
    for path in DYLD_CACHE_READ_PATHS:
        assert f'(allow file-read* (subpath "{path}"))' in profile
        assert f'(allow file-write* (subpath "{path}"))' not in profile
    python = build_profile([tmp_path], [], executables=[sys.executable], protect_workspace=True)
    assert '(allow process-exec)' in profile
    assert '(allow process-exec)' not in python and '(allow process-fork)' not in python
    assert f'(allow process-exec (literal "{Path(sys.executable).resolve()}"))' in python


def test_device_process_keeps_bounded_tails_on_timeout(tmp_path):
    import signal

    from artorias_device.tools.process import run

    code = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('x' * 200000 + 'out', end='', flush=True)\n"
        "print('x' * 200000 + 'err', end='', file=sys.stderr, flush=True)\n"
        "time.sleep(30)\n"
    )
    result = asyncio.run(run([sys.executable, '-c', code], cwd=tmp_path, env=None,
                             timeout=1, sandbox={'backend': 'test'}, output_limit=128))
    assert result['execution_status'] == 'timed_out' and result['timed_out']
    assert len(result['stdout_tail']) == 128 and result['stdout_tail'].endswith('out')
    assert len(result['stderr_tail']) == 128 and result['stderr_tail'].endswith('err')
    assert result['logs_truncated'] and result['signal'] == signal.SIGKILL


def test_execution_approval_uses_runner_scope(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_COMMAND_SHELL', '1')
    project, _, runner, _, tools, _ = make_runtime(tmp_path, monkeypatch)
    subdir = project / 'scripts'
    subdir.mkdir()
    monkeypatch.setattr(runner.python, 'describe', lambda *_: {'backend': 'seatbelt'})

    async def python_execute(job, plan, *args, **kwargs):
        assert plan['read_roots'] == [str(subdir.resolve())]
        assert plan['write_roots'] == [str(subdir.resolve())]
        return {'execution_status': 'succeeded', 'exit_code': 0}

    monkeypatch.setattr(runner.python, 'execute', python_execute)
    prompts = []
    monkeypatch.setattr(registry, 'interrupt', lambda card: (prompts.append(card), 'approve')[1])
    for tool, args in [('run_command', {'command': 'pwd'}), ('run_python', {'code': 'pass'})]:
        result = invoke(tools[tool], dict(args, mode='workspace_rw', working_directory='scripts'), tool)
        assert result['execution_status'] == 'succeeded', result
    for prompt in prompts:
        assert prompt['read_roots'] == prompt['write_roots'] == [str(subdir.resolve())]
        assert prompt['sandbox']['backend'] == 'seatbelt'


def test_remote_runtime_starts_without_device_filesystem(tmp_path, monkeypatch):
    from artorias_cloud_app.remote_app import create_app
    routes = tmp_path / 'routes.json'
    routes.write_text(json.dumps([dict(kind='device_fs', location_id='mac',
                                       url='http://127.0.0.1:18766', token_env='TEST_RUNNER_TOKEN')]))
    monkeypatch.setenv('ARTORIAS_RUNNER_ROUTES', str(routes))
    monkeypatch.setenv('TEST_RUNNER_TOKEN', 'x' * 32)
    monkeypatch.setenv('ARTORIAS_DEVICE_ID', 'mac')
    monkeypatch.setenv('ARTORIAS_DATA', str(tmp_path / 'runtime'))
    monkeypatch.setenv('ARTORIAS_SEARCH_MODE', 'embedded')
    with TestClient(create_app()) as client:
        headers = {'x-artorias-token': client.get('/bootstrap').json()['token']}
        session = client.post('/api/sessions', headers=headers).json()
        assert session['id']
        assert not (tmp_path / 'runtime' / 'workspace-runner').exists()


def test_file_mutations_respect_live_workspace_lease(tmp_path, monkeypatch):
    import fcntl
    from artorias_shared.execution.workspace import digest
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setenv('ARTORIAS_WORKSPACE', str(root))
    data = tmp_path / 'runtime'
    data.mkdir()
    store = Store(data / 'app.sqlite')
    ws = create_workspace(store, store.session())
    ws.write('data.txt', 'before', expected=None)
    gate = data / 'workspace-runner' / ('lock-' + digest(str(root.resolve())))
    with gate.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match='执行结束后重试'):
            ws.write('data.txt', 'concurrent')
    assert ws.read('data.txt') == 'before'
    ws.write('data.txt', 'after')
    assert ws.read('data.txt') == 'after'


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS only')
def test_seatbelt_runner_executes_when_available(tmp_path):
    import subprocess
    probe = subprocess.run(['/usr/bin/sandbox-exec', '-p', '(version 1)(allow default)', '/bin/true'],
                           capture_output=True)
    if probe.returncode != 0:
        pytest.skip('sandbox-exec cannot be applied in this environment')
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'data.txt').write_text('hello')
    runner = WorkspaceRunner(tmp_path / 'runner', lambda _: project)

    async def scenario():
        work = job({'command': 'cat data.txt', 'mode': 'workspace_ro'})
        plan = await runner.prepare(work)
        await runner.start(work.execution_id, plan['plan_hash'])
        await runner.active[work.execution_id]
        result = await runner.status(work.execution_id)
        assert result['execution_status'] == 'succeeded', result
        assert result['stdout_tail'] == 'hello'
    asyncio.run(scenario())
