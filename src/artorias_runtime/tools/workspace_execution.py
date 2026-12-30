"""Route in-place execution to the workspace owner and authorize command effects."""
import asyncio
import os
from time import monotonic

import httpx

from artorias_shared.execution.models import DirectoryAccessError
from artorias_shared.execution.workspace import WorkspaceJob, digest, execution_result
from artorias_runtime.permissions import MissingPermission, fingerprint
from artorias_shared.ports.execution import WorkspaceRunnerPort, WorkspaceRunnerUpdatesPort
from artorias_shared.workspace import WorkspaceFilesPort

from artorias_runtime.workspace.authorization import WorkspaceAuthorizationPort


def runner_for(service, ws: WorkspaceFilesPort) -> WorkspaceRunnerPort | None:
    binding = ws.describe()
    return service.runner(binding['kind'], binding['location_id'])


class WorkspaceExecutionDispatcher:
    """Select the workspace owner's runner and execute one authorized workspace job."""

    def __init__(self, service):
        self.service = service

    async def run(self, ws: WorkspaceAuthorizationPort, call_id, req, approve, emit, name):
        binding = ws.describe()
        runner = runner_for(self.service, ws)
        if runner is None:
            raise ValueError('该 workspace 未配置就地执行器')
        if req.timeout_seconds > 300 and not getattr(runner, 'supports_local_background', False):
            raise ValueError('当前执行器最长支持 300 秒；本地后台执行支持 3600 秒')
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
                        ws.check_grant_root(str(target))
                    except ValueError as error:
                        raise DirectoryAccessError(path, access, 'protected_directory', str(error)) from error
                    try:
                        ws._authorize(workspace, target, access, directory=True, check_canonical=False)
                    except MissingPermission:
                        approval.append({'path': path, 'access': access,
                                         'root': str(target), 'location_id': binding['location_id'],
                                         'workspace_id': binding['id']})
            return approval

        def preflight_failure(error):
            result = {**execution_result(phase='prepare_execution'), **error.details}
            emit('tool.result', dict(result, name=name, call_id=call_id))
            return result

        context = dict(session=ws.session, run=ws.run, task=ws.task, step=ws.step, call=call_id)
        if ws.unit:
            context['unit'] = ws.unit
        eid = 'exec_' + digest(context)[:40]
        job = WorkspaceJob(execution_id=eid, workspace_id=binding['id'], location_id=binding['location_id'],
                           kind=binding['kind'], request=req)
        request_hash = digest(job.model_dump(exclude_unset=True))
        repo = self.service.repo
        row = repo.get(eid)
        if row is not None and request_hash != row['request_hash']:
            raise ValueError('同一工具调用参数或绑定位置发生变化')
        required_access = 'write' if req.mode == 'workspace_rw' else 'read'
        if row is None or row['status'] == 'awaiting_approval':
            ws.authorize_execution(required_access)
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
                    except (httpx.TransportError, KeyError, PermissionError, ValueError):
                        pass
                row = repo.get(eid)
            else:
                try:
                    ws.authorize_execution(required_access)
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
            from artorias_runtime.scheduler.device_wait import active

            from artorias_runtime.scheduler.waits import local_execution, ConditionPending
            background = local_execution.get() and getattr(runner, "supports_local_background", False)
            if background:
                from artorias_runtime.scheduler.resources import acquire, valid
                resource = 'workspace:' + binding['location_id'] + ':' + remote['workspace_root']
                generation = acquire(repo.store, resource, eid, (req.timeout_seconds + 35) * 1000)
                if generation is None:
                    # A stale/unknown reservation cannot be stolen. A fresh
                    # reservation may finish shortly, so park and re-check.
                    holders = repo.store.query('SELECT expires_ms FROM resource_leases WHERE resource=?', (resource,))
                    from artorias_runtime.scheduler.waits import now_ms
                    if holders and holders[0]['expires_ms'] <= now_ms():
                        raise ValueError('工作空间执行资源状态未知，请核对上一执行后恢复')
                    raise ConditionPending('resource', resource)
                # A resumed approved execution may already have acted. Re-check
                # status before starting, and let the runner fence the same ID.
            try:
                deadline = monotonic() + req.timeout_seconds + 35
                started = False
                while True:
                    try:
                        if not started:
                            if background:
                                result = await runner.status(eid)
                                if result['execution_status'] == 'prepared':
                                    ws.authorize_execution(required_access)
                                    for item in directories():
                                        if item not in additional_access:
                                            raise ValueError('目录授权已改变，请重新审批')
                                    if not valid(repo.store, resource, eid, generation):
                                        raise ValueError('执行资源租约已失效')
                                    result = await runner.start(eid, remote['plan_hash'])
                            else:
                                result = await runner.start(eid, remote['plan_hash'])
                            started = True
                        else:
                            if isinstance(runner, WorkspaceRunnerUpdatesPort):
                                result = await runner.wait_for_update(eid)
                            else:
                                await asyncio.sleep(.3)
                                result = await runner.status(eid)
                    except httpx.TransportError:
                        if background or monotonic() >= deadline:
                            raise
                        await asyncio.sleep(1)
                        continue
                    if result['execution_status'] != 'running':
                        break
                    if background:
                        raise ConditionPending('process', eid)
                    if monotonic() >= deadline:
                        raise ValueError('执行端未确认结束，请按 execution_id 核查')
            except asyncio.CancelledError:
                try:
                    result = await asyncio.shield(runner.cancel(eid))
                    if result['execution_status'] != 'running':
                        repo.save(eid, result['execution_status'], result)
                        if background and result['execution_status'] not in ('unknown','prepared'):
                            from artorias_runtime.scheduler.resources import release_holder
                            release_holder(repo.store,eid)
                finally:
                    raise
            except ValueError as exc:
                marker = active.set(None)
                try:
                    receipt = await runner.status(eid)
                except (httpx.HTTPError, KeyError, PermissionError, ValueError):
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
                repo.save(eid, 'unknown' if result['execution_status'] == 'unknown' else 'completed', result)
        else:
            result = dict(execution_status=row['status'])
        if result.get('execution_status') == 'unknown':
            repo.save(eid, 'unknown', result)
        if getattr(repo.store, 'local_timers', False) and result.get('execution_status') not in ('unknown', 'running', 'prepared'):
            from artorias_runtime.scheduler.resources import release_holder
            release_holder(repo.store, eid)
        if req.artifact_paths and result.get('execution_status') == 'succeeded' and 'published' not in result:
            from artorias_runtime.workspace.artifacts import publish_outputs
            result = dict(result, **publish_outputs(ws, eid, req.artifact_paths))
            repo.save(eid, 'completed', result)
        phase = 'authorization' if result.get('execution_status') == 'rejected' else 'execute'
        result = {**execution_result(sandbox=remote.get('sandbox'), phase=phase), **result,
                  'execution_id': eid, 'execution_location': binding['location_id']}
        emit('tool.result', dict(result, name=name, call_id=call_id))
        result['logs_ref'] = f"/api/sessions/{ws.session}/executions/{eid}/logs"
        return dict(result, stdout_tail=result.get('stdout_tail','')[-4000:],
                    stderr_tail=result.get('stderr_tail','')[-4000:])

    def _grant_directory(self, ws: WorkspaceAuthorizationPort, call_id, item, approve):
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
            allow_remember=False, artifact_paths=req.artifact_paths,
        )

    def _grant_python(self, remote, req, approve):
        decision = approve(dict(
            kind='code_execution', tool='run_python', path=req.path, code=req.code,
            script_sha256=remote['script_sha256'], dependencies=req.dependencies,
            **self._approval_scope(remote, req),
        ))
        return decision != 'reject'

    def _grant_command(self, ws: WorkspaceAuthorizationPort, remote, req, approve):
        scope = self._approval_scope(remote, req)
        rule = dict(capability='shell', executable=remote['executable'],
                    executable_sha256=remote['executable_sha256'], command_hash=remote['command_hash'],
                    read_roots=scope['read_roots'], write_roots=scope['write_roots'],
                    access='write' if scope['mode'] == 'workspace_rw' else 'read')
        if req.artifact_paths:
            rule['artifact_paths']=req.artifact_paths
        binding = ws.describe()
        resource = dict(location_id=binding['location_id'], workspace_id=binding['id'], action='execute',
                        resource_kind='command', rule=rule, rule_hash=fingerprint(rule))
        if ws.permissions.matching(ws.session, resource):
            return True
        decision = approve(dict(
            kind='command_authorization', command=remote['command'], command_hash=rule['command_hash'],
            executable=rule['executable'], executable_sha256=rule['executable_sha256'],
            capability='shell', justification=req.justification, **scope,
        ))
        return decision != 'reject'


async def workspace_execution(service, ws: WorkspaceAuthorizationPort, call_id, req, approve, emit, name):
    return await WorkspaceExecutionDispatcher(service).run(ws, call_id, req, approve, emit, name)
