"""Deployment-owned executors; workspace routing stays with file operations."""
from pathlib import Path, PurePosixPath

from artorias_shared.approvals import ApprovalRequest
from artorias_runtime.permissions import MissingPermission
from artorias_shared.tools import ToolRequest, ToolResult
from artorias_shared.workspace import ConnectorUnavailable, UnsupportedCapability, WorkspaceGrantPort, WorkspaceMovePort, WorkspaceFilesPort
from artorias_runtime.workspace.authorization import WorkspaceAuthorizationPort
from .files import FileToolService

class ExecutorRegistry:
    def __init__(self):
        self.executors = {}

    def register(self, name, executor):
        self.executors[name] = executor

    def get(self, name):
        if name not in self.executors:
            raise ConnectorUnavailable(f'未配置执行器：{name}')
        return self.executors[name]

class ToolExecutor:
    def __init__(self, sandbox=None, *, registry=None, default_executor='default'):
        self.registry = registry if registry is not None else ExecutorRegistry()
        self.default_executor = default_executor
        if sandbox is not None:
            self.registry.register(default_executor, sandbox)

    async def execute(self, request: ToolRequest, workspace):
        if request.name != 'run_python':
            raise ValueError('Unsupported executor operation')
        adapter = self.registry.get(request.executor or self.default_executor)
        result = await adapter.run_python(workspace, request.arguments['path'])
        return ToolResult(status='completed', payload=result)

    async def run_python(self, workspace, path):
        result = await self.execute(ToolRequest('run_python', {'path': path}), workspace)
        return result.payload


class WorkspaceToolExecutor:
    """Runtime tool boundary. Paths go to workspace connectors; Python uses execution adapters."""

    def __init__(self, workspace: WorkspaceFilesPort, *, execution_service=None, sandbox=None):
        self.workspace = workspace
        self.files = FileToolService(workspace)
        self.execution_service = execution_service
        self.sandbox = ToolExecutor(sandbox)

    def _approval(self, ws: WorkspaceAuthorizationPort, call_id, resource, operation, approve, details):
        request_id = ws.permissions.request(ws, call_id, resource, operation)
        if request_id is None:
            return False
        if approve({**details, 'permission_request_id': request_id,
                    'allow_remember': True}) == 'reject':
            return False
        return ws.permissions.claim(request_id)

    def file_operation(self, call_id, path, action, directory, operation, approve):
        ws = self.workspace
        if not isinstance(ws, WorkspaceAuthorizationPort):
            return operation()
        try:
            workspace, target = ws._target(path, directory=directory)
            ws._authorize(workspace, target, action, directory)
        except MissingPermission as error:
            resource = error.resource
        else:
            return operation()

        details = {'kind': 'file_access', 'path': resource['root'], 'access': action,
                   'resource_kind': resource['resource_kind'],
                   'location_id': resource['location_id'], 'workspace_id': resource['workspace_id']}
        choice = self._approval(ws, call_id, resource, 'file_operation', approve, details)
        if not choice:
            return {'rejected': True}
        if choice == 'remember':
            return operation()
        token = ws.once.set(resource)
        try:
            return operation()
        finally:
            ws.once.reset(token)

    def read_permissions(self, call_id, paths, approve):
        """Collect all missing file grants before one interrupt, then claim them."""
        ws = self.workspace
        allowed = {}
        pending = {}
        if not isinstance(ws, WorkspaceAuthorizationPort):
            return dict.fromkeys(paths, (True, None))
        for path in paths:
            try:
                target_ws, target = ws._target(path)
                ws._authorize(target_ws, target, 'read')
            except MissingPermission as error:
                resource = error.resource
                request_id = ws.permissions.request(ws, call_id, resource, 'file_operation') if call_id else None
                if request_id:
                    pending[path] = (request_id, resource)
                allowed[path] = (False, None)
            except (ValueError, KeyError, OSError):
                # The individual read reports its own invalid or unavailable path.
                allowed[path] = (True, None)
            else:
                allowed[path] = (True, None)
        if pending:
            requests = dict(pending.values())
            decision = approve({
                'kind': 'file_access', 'access': 'read', 'resource_kind': 'file',
                'path': '\n'.join(item['root'] for item in requests.values()),
                'permission_request_ids': list(requests), 'allow_remember': True,
            })
            claims = {request_id: ws.permissions.claim(request_id) for request_id in requests}
            for path, (request_id, resource) in pending.items():
                choice = claims[request_id]
                if decision != 'reject' and choice:
                    allowed[path] = (True, resource if choice != 'remember' else None)
        return allowed

    def group_operation(self, call_id, paths, action, operation_key, operation, approve):
        """Authorize each file, then run with any one-shot grants together."""
        ws = self.workspace
        if not call_id or not isinstance(ws, WorkspaceAuthorizationPort):
            return operation()
        pending = {}
        denied = []
        for path in paths:
            space, target = ws._target(path)
            try:
                ws._authorize(space, target, action)
            except MissingPermission as error:
                request_id = ws.permissions.request(ws, call_id, error.resource, operation_key)
                if request_id is None:
                    denied.append(path)
                else:
                    pending[request_id] = error.resource
        if denied:
            return {'status': 'permission_denied', 'paths': denied}
        if not pending:
            return operation()
        decision = approve({
            'kind': 'file_access', 'access': action, 'resource_kind': 'file',
            'path': '\n'.join(resource['root'] for resource in pending.values()),
            'permission_request_ids': list(pending), 'allow_remember': True,
        })
        choices = {key: ws.permissions.claim(key) for key in pending}
        if decision == 'reject' or not all(choices.values()):
            return {'status': 'permission_denied'}
        token = ws.once.set(tuple(pending[key] for key, choice in choices.items() if choice == 'approve'))
        try:
            return operation()
        finally:
            ws.once.reset(token)

    def list_directory(self, path):
        return {'path': path, 'entries': self.workspace.list_directory(path)}

    def tree(self, path, *, max_depth, max_entries, include_hidden):
        if max_depth < 0 or not 1 <= max_entries <= 1000:
            raise ValueError('目录树深度必须非负，max_entries 必须在 1 到 1000 之间')
        return {'path': path, **self.workspace.tree(
            path, max_depth=max_depth, max_entries=max_entries, include_hidden=include_hidden,
        )}

    def read(self, path, offset, limit, expected_version):
        return self.files.read_page(path, offset, limit, expected_version)

    def write(self, path, content):
        return self.files.write(path, content)

    def edit(self, path, old, new, expected_version=None):
        return self.files.edit(path, old, new, expected_version)

    def delete(self, path):
        return self.workspace.delete(path)

    def move(self, source, destination, expected_source_version=None):
        if not isinstance(self.workspace, WorkspaceMovePort):
            raise UnsupportedCapability('move')
        return self.workspace.move(source, destination, expected_source_version=expected_source_version)

    def authorize(self, path, access, approve, call_id=None):
        ws = self.workspace
        if not isinstance(ws, WorkspaceGrantPort):
            raise UnsupportedCapability('grant_access')
        target = PurePosixPath(path)
        if not target.is_absolute() or '..' in target.parts or '\x00' in path or '\\' in path:
            raise ValueError('请提供本机绝对目录路径')
        if access not in ('read', 'write'):
            raise ValueError('access 必须为 read 或 write')
        if isinstance(ws, WorkspaceAuthorizationPort):
            workspace, canonical = ws._target(path, directory=True)
            try:
                ws._authorize(workspace, canonical, access, directory=True)
            except MissingPermission:
                pass
            else:
                return {'path': str(canonical), 'access': access, 'scope': 'existing'}
        request = ApprovalRequest('file_access', path, {'access':access, 'scope':'当前 Run；包含目录下的文件'})
        if call_id and isinstance(ws, WorkspaceAuthorizationPort):
            canonical = str(Path(path).resolve())
            device_id = ws.check_grant_root(canonical)
            resource = dict(location_id=device_id, action=access,
                            resource_kind='directory', root=canonical)
            if not self._approval(ws, call_id, resource, 'explicit_directory', approve,
                                  {**request.to_payload(), 'path': canonical, 'approve_scope': 'run'}):
                return {'rejected': True}
            if ws.permissions.matching(ws.session, resource):
                return {'path': canonical, 'access': access, 'scope': 'session'}
            return ws.grant_access(canonical, access)
        if approve(request.to_payload()) != 'approve':
            return {'rejected': True}
        return ws.grant_access(path, access)
