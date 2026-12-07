"""Route in-place execution to the workspace owner and authorize command effects."""
import asyncio
import json
import os
from time import monotonic
from urllib.parse import urlsplit

import httpx

from artorias_shared.execution.models import DirectoryAccessError
from artorias_shared.execution.workspace import WorkspaceJob, digest, execution_result
from artorias_runtime.permissions import fingerprint


class RunnerClient:
    def __init__(self, url, token):
        endpoint = urlsplit(url)
        if endpoint.scheme != 'https' and not (endpoint.scheme == 'http' and endpoint.hostname in ('127.0.0.1','::1')):
            raise ValueError('Runner 需要 HTTPS 或回环隧道')
        if not token:
            raise ValueError('Runner token 为空')
        self.mailbox = None
        self.location = None
        self.url = url.rstrip('/')
        self.headers = {'Authorization': 'Bearer ' + token}

    def capabilities(self):
        if self.mailbox:
            return self.mailbox.capabilities(self.location)
        with httpx.Client(trust_env=False, timeout=2) as client:
            try:
                response = client.get(self.url + '/capabilities', headers=self.headers)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPError:
                return {'commands': [], 'live_modes': []}

    async def rpc(self, method, body):
        receipt = None
        if self.mailbox and method != 'cancel':
            from artorias_runtime.scheduler.device_wait import exchange
            receipt = exchange(self.mailbox, self.location, method, body)
        if receipt is None:
            async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
                response = await client.post(self.url + '/' + method, headers=self.headers, json=body)
        else:
            response = httpx.Response(receipt['status'], json=receipt['body'])

        if response.is_error:
            if response.status_code == 409:
                try:
                    detail = response.json().get('detail')
                except ValueError:
                    detail = None
                if isinstance(detail, dict) and {'path', 'access', 'error_code', 'error'} <= detail.keys():
                    raise DirectoryAccessError(detail['path'], detail['access'], detail['error_code'], detail['error'])
            raise ValueError(f'Runner {method} 失败 ({response.status_code}): {response.text[:500]}')
        return response.json()

    async def prepare(self, job):
        return await self.rpc('prepare', job.model_dump(exclude_unset=True))

    async def start(self, eid, plan_hash):
        return await self.rpc('start', dict(execution_id=eid, plan_hash=plan_hash))

    async def status(self, eid):
        return await self.rpc('status', dict(execution_id=eid))

    async def cancel(self, eid):
        return await self.rpc('cancel', dict(execution_id=eid))


def configured_runners():
    config = os.getenv('ARTORIAS_RUNNER_ROUTES')
    if not config:
        return {}
    with open(config) as handle:
        entries = json.load(handle)
    return {(e['kind'], e['location_id']): RunnerClient(e['url'], os.environ[e['token_env']]) for e in entries}


def runner_for(service, ws):
    binding = ws.describe()
    return service.runners.get((binding['kind'], binding['location_id']))


class WorkspaceExecutionDispatcher:
    """Select the workspace owner's runner and execute one authorized workspace job."""

    def __init__(self, service):
        self.service = service

    async def run(self, ws, call_id, req, approve, emit, name):
        if getattr(ws, 'user_scoped', False) and (req.read_roots or req.write_roots):
            raise PermissionError('执行范围必须限定在用户工作空间内')
        binding = ws.describe()
        runner = runner_for(self.service, ws)
        if runner is None:
            raise ValueError('该 workspace 未配置就地执行器')
        if name == 'run_command' and os.getenv('ARTORIAS_COMMAND_SHELL', '0') != '1':
            result = dict(execution_result(phase='authorization'),
                          error='run_command shell 能力未启用（ARTORIAS_COMMAND_SHELL=1）')
            emit('tool.result', dict(result, name=name, call_id=call_id))
            return result

        def directories():
            approval = []
            for access, paths in (('read', req.read_roots), ('write', req.write_roots)):
                for path in paths:
                    workspace, target = ws._target(path, directory=True)
                    if (workspace['kind'], workspace['location_id']) != (binding['kind'], binding['location_id']):
                        raise DirectoryAccessError(path, access, 'directory_location_mismatch',
                                                   '额外目录必须和工作空间位于同一设备')
                    try:
                        ws.catalog._safe_root(str(target))
                    except ValueError as error:
                        raise DirectoryAccessError(path, access, 'protected_directory', str(error)) from error
                    try:
                        ws._authorize(workspace, target, access, directory=True, check_canonical=False)
                    except PermissionError:
                        approval.append({'path': path, 'access': access,
                                         'root': str(target), 'location_id': binding['location_id'],
                                         'workspace_id': binding['id']})
            return approval

        def preflight_failure(error):
            result = {**execution_result(phase='prepare_execution'), **error.details}
            emit('tool.result', dict(result, name=name, call_id=call_id))
            return result

        context = dict(session=ws.session, run=ws.run, task=ws.task, step=getattr(ws,'step',None), call=call_id)
        if getattr(ws, 'unit', None):
            context['unit'] = ws.unit
        eid = 'exec_' + digest(context)[:40]
        job = WorkspaceJob(execution_id=eid, workspace_id=binding['id'], location_id=binding['location_id'],
                           kind=binding['kind'], request=req)
        request_hash = digest(job.model_dump(exclude_unset=True))
        repo = self.service.repo
        row = repo.get(eid)
        if row is not None and request_hash != row['request_hash']:
            raise ValueError('同一工具调用参数或绑定位置发生变化')
        try:
            additional_access = row['plan'].get('additional_directory_access', []) if row else directories()
        except DirectoryAccessError as error:
            return preflight_failure(error)

        # Directory grants are independent of the command grant. Read grants may be
        # remembered for the session; write grants are approved per call.
        if additional_access and (row is None or row['status'] == 'awaiting_approval'):
            for item in additional_access:
                if not self._grant_directory(ws, call_id, item, approve):
                    error = DirectoryAccessError(item['root'], item['access'], 'directory_access_rejected',
                                                 '用户拒绝了本次执行的额外目录授权')
                    return preflight_failure(error)
        if row is None:
            try:
                remote = await runner.prepare(job)
            except DirectoryAccessError as error:
                return preflight_failure(error)
            plan = dict(id=eid, context=context, request_hash=request_hash, runner=remote,
                        workspace_id=binding['id'], location_id=binding['location_id'], kind=binding['kind'],
                        request=req.model_dump(exclude_unset=True), tool=name,
                        additional_directory_access=additional_access)
            row = repo.install(plan)
        remote = row['plan']['runner']
        if row['status'] == 'awaiting_approval':
            if not {'mode', 'directory', 'read_roots', 'write_roots', 'sandbox'} <= remote.keys():
                raise ValueError('执行计划缺少授权范围，请更新 Runner 并重新提交执行请求')
            grant = (self._grant_command(ws, remote, req, approve)
                     if name == 'run_command' else
                     self._grant_python(remote, req, approve))
            if not grant:
                if repo.transition(eid, 'awaiting_approval', 'rejected'):
                    repo.save(eid, 'rejected', dict(execution_id=eid, execution_status='rejected'))
                    try:
                        await runner.cancel(eid)
                    except (httpx.TransportError, ValueError):
                        pass
                row = repo.get(eid)
            else:
                try:
                    for item in directories():
                        if item not in additional_access:
                            raise DirectoryAccessError(item['path'], item['access'], 'directory_authorization_changed',
                                                       '该目录的既有授权已失效，请重新提交执行请求')
                except DirectoryAccessError as error:
                    return preflight_failure(error)
                repo.transition(eid, 'awaiting_approval', 'running')
                row = repo.get(eid)
        if row['result']:
            result = row['result']
        elif row['status'] == 'running':
            try:
                deadline = monotonic() + req.timeout_seconds + 35
                started = False
                from artorias_runtime.scheduler.device_wait import active
                wait_remotely = isinstance(runner, RunnerClient) and runner.mailbox and active.get()
                while True:
                    try:
                        if not started:
                            result = await runner.start(eid, remote['plan_hash'])
                            started = True
                        else:
                            if wait_remotely:
                                result = await runner.rpc('wait_execution', {'execution_id': eid})
                            else:
                                result = await runner.status(eid)
                    except httpx.TransportError:
                        if monotonic() >= deadline:
                            raise
                        await asyncio.sleep(1)
                        continue
                    if result['execution_status'] != 'running':
                        break
                    if monotonic() >= deadline:
                        raise ValueError('执行端未确认结束，请按 execution_id 核查')
                    if not wait_remotely:
                        await asyncio.sleep(.3)
            except asyncio.CancelledError:
                try:
                    result = await asyncio.shield(runner.cancel(eid))
                    if result['execution_status'] != 'running':
                        repo.save(eid, result['execution_status'], result)
                finally:
                    raise
            except ValueError as exc:
                marker = active.set(None)
                try:
                    receipt = await runner.status(eid)
                except (httpx.HTTPError, ValueError):
                    receipt = {}
                finally:
                    active.reset(marker)
                if receipt.get('execution_status') == 'prepared':
                    result = dict(execution_status='failed', error=str(exc), effects='none')
                    if isinstance(exc, DirectoryAccessError):
                        result.update(exc.details, phase='prepare_execution')
                    repo.save(eid, 'failed', result)
                else:
                    result = dict(execution_status='unknown', error=str(exc),
                                  effects='workspace_may_have_changed' if req.mode == 'workspace_rw' else 'none')
            except httpx.TransportError as exc:
                result = dict(execution_status='unknown', error=str(exc),
                              effects='workspace_may_have_changed' if req.mode == 'workspace_rw' else 'none')
            else:
                repo.save(eid, 'completed', result)
        else:
            result = dict(execution_status=row['status'])
        phase = 'authorization' if result.get('execution_status') == 'rejected' else 'execute'
        result = {**execution_result(sandbox=remote.get('sandbox'), phase=phase), **result,
                  'execution_id': eid, 'execution_location': binding['location_id']}
        emit('tool.result', dict(result, name=name, call_id=call_id))
        result['logs_ref'] = f"/api/sessions/{ws.session}/executions/{eid}/logs"
        return dict(result, stdout_tail=result.get('stdout_tail','')[-4000:],
                    stderr_tail=result.get('stderr_tail','')[-4000:])

    def _grant_directory(self, ws, call_id, item, approve):
        resource = dict(location_id=item['location_id'], workspace_id=item.get('workspace_id'),
                        action=item['access'], resource_kind='directory', root=item['root'])
        if ws.permissions.matching(ws.session, resource):
            return True
        if ws.run is None:
            return approve(dict(kind='file_access', path=item['path'], resource_kind='directory',
                                access=item['access'], root=item['root'], allow_remember=True)) != 'reject'
        request_id = ws.permissions.request(ws, call_id, resource, 'command_directory')
        if request_id is None:
            return False
        decision = approve(dict(kind='file_access', path=item['path'], resource_kind='directory',
                                access=item['access'], root=item['root'], allow_remember=True,
                                permission_request_id=request_id))
        if decision == 'reject':
            return False
        ws.permissions.claim(request_id)
        return True

    @staticmethod
    def _approval_scope(remote, req):
        return dict(
            mode=remote['mode'], working_directory=remote['directory'],
            read_roots=remote['read_roots'], write_roots=remote['write_roots'],
            sandbox=remote['sandbox'], timeout_seconds=req.timeout_seconds, plan_hash=remote['plan_hash'],
            notice=('直接写入原目录，超时或失败可能保留部分修改'
                    if remote['mode'] == 'workspace_rw' else '工作空间只读'),
            allow_remember=False,
        )

    def _grant_python(self, remote, req, approve):
        decision = approve(dict(
            kind='code_execution', tool='run_python', path=req.path, code=req.code,
            script_sha256=remote['script_sha256'], dependencies=req.dependencies,
            **self._approval_scope(remote, req),
        ))
        return decision != 'reject'

    def _grant_command(self, ws, remote, req, approve):
        scope = self._approval_scope(remote, req)
        rule = dict(capability='shell', executable=remote['executable'],
                    executable_sha256=remote['executable_sha256'], command_hash=remote['command_hash'],
                    read_roots=scope['read_roots'], write_roots=scope['write_roots'],
                    access='write' if scope['mode'] == 'workspace_rw' else 'read')
        binding = ws.describe()
        resource = dict(location_id=binding['location_id'], workspace_id=binding['id'], action='execute',
                        resource_kind='command', rule=rule, rule_hash=fingerprint(rule))
        if hasattr(ws, 'permissions') and ws.permissions.matching(ws.session, resource):
            return True
        decision = approve(dict(
            kind='command_authorization', command=remote['command'], command_hash=rule['command_hash'],
            executable=rule['executable'], executable_sha256=rule['executable_sha256'],
            capability='shell', justification=req.justification, **scope,
        ))
        return decision != 'reject'


async def workspace_execution(service, ws, call_id, req, approve, emit, name):
    return await WorkspaceExecutionDispatcher(service).run(ws, call_id, req, approve, emit, name)
