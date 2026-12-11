"""Resolve and authorize each operation; never reinterpret a rollback via current Session."""
import json
from pathlib import Path
from contextvars import ContextVar
from artorias_runtime.permissions import MissingPermission, Permissions, covers
from .authorization import WorkspaceAuthorizationPort
from .catalog import WorkspaceCatalog
from .connectors import ConnectorRegistry
from artorias_shared.workspace import (
    ConnectorUnavailable, UnsupportedCapability, WorkspaceAnalysisPort, WorkspaceContext,
    WorkspaceGrantPort, WorkspaceMkdirPort, WorkspaceMoveEndpoint, WorkspaceMovePort, WorkspaceFilesPort,
    UNSET_VERSION,
)
_UNSET = UNSET_VERSION

class WorkspaceService(WorkspaceAuthorizationPort, WorkspaceGrantPort, WorkspaceMkdirPort, WorkspaceMovePort):
    def __init__(self, store, session, run=None, task=None, registry=None, *, interaction_locations=(), step_key=None):
        self.store,self.session,self.run,self.task=store,session,run,task
        self.step = step_key
        self.unit: str | None = None
        self.catalog=WorkspaceCatalog(store)
        self.permissions = Permissions(store)
        self.once = ContextVar("operation_file_permission", default=None)
        self.registry=registry or ConnectorRegistry()
        w = self.catalog.authorized_task_binding(task, session, run) if task else self.catalog.current(session)
        self.workspace = self.catalog.snapshot_run(run, session, task or '', w) if run else w
        self.root = self.workspace['root']
        self.owner = self.catalog.owner(session)
        self.access = self.catalog.access_for(self.workspace, self.owner)
        self.interaction_roots = tuple(
            Path(path) for location in interaction_locations
            if location.get('device_id') in (None, self.catalog.device_id)
            and location.get('workspace_id') is None
            and (path := location['intent'] if Path(location['intent']).is_absolute()
                 else location.get('resolved_path'))
            and Path(path).is_absolute() and '..' not in Path(path).parts
            and not any(char in path for char in ('\\', '\x00'))
        )
    def describe(self):
        return {**{k:self.workspace[k] for k in ('id','name','kind','location_id','root')},
                'access': 'read' if self.workspace.get('binding_access') == 'read' or self.access.access == 'read' else 'write'}
    def _target(self, path: str, *, directory: bool = False) -> tuple[dict, Path]:
        if not isinstance(path,str) or not path or '\x00' in path:raise ValueError('路径不能为空')
        w: dict = self.workspace
        if path.startswith('workspace://'):
            wid,sep,path=path[len('workspace://'):].partition('/')
            if not sep:raise ValueError('必须指定空间内的文件路径')
            if not path and not directory:raise ValueError('必须指定空间内的文件路径')
            if not self.access.allow_external and wid != self.workspace['id']:
                raise PermissionError('超出用户工作空间')
            w=self.catalog.get(wid)
            if Path(path).is_absolute():raise ValueError('空间引用只能使用相对路径')
        elif Path(path).is_absolute():
            if not self.access.allow_external:
                raise PermissionError('请使用用户工作空间内的相对路径')
            target = Path(path)
            if w['kind'] != 'device_fs' or not target.is_relative_to(Path(w['root'])):
                workspaces = self.store.query(
                    "SELECT id,root FROM workspaces WHERE location_id=?", (self.catalog.device_id,),
                )
                matched = [entry for entry in workspaces if target.is_relative_to(Path(entry['root']))]
                if matched:
                    best = max(matched, key=lambda entry: len(Path(entry['root']).parts))
                    w = self.catalog.get(best['id'])
                else:
                    w = dict(w, kind='device_fs', location_id=self.catalog.device_id,
                             blob_root=str(self.catalog.data/'blobs'), id=None)
        p=Path(path)
        if '..' in p.parts or '\\' in path:raise ValueError('非法路径')
        target=p if p.is_absolute() else Path(w['root'])/p
        return w, target

    def _interaction_read(self, workspace, target, action, directory, check_canonical):
        if action != 'read' or workspace['location_id'] != self.catalog.device_id:
            return None
        root = max((root for root in self.interaction_roots if target.is_relative_to(root)),
                   default=None, key=lambda path: len(path.parts))
        if root is None:
            return None
        self.catalog._safe_root(str(root))
        if check_canonical and (target.resolve() != target or root.resolve() != root):
            raise ValueError('操作目录必须使用规范路径，不能经过符号链接')
        # An exact file intent never broadens the read scope to its parent.
        return {'root': str(root), 'resource_kind': 'file' if target == root and not directory else 'directory'}

    def _authorize(self, workspace, target, action, directory=False, *, check_canonical=True, binding=None):
        binding = self.workspace if binding is None else binding
        root = Path(binding['root'])
        within_binding = workspace['location_id'] == binding['location_id'] and target.is_relative_to(root)
        inside = within_binding and workspace.get('id') is not None and workspace['id'] == binding['id']
        policy = self.catalog.access_for(workspace, self.owner)
        if not inside and not policy.allow_external:
            raise PermissionError('超出用户工作空间')
        if action == 'write' and within_binding and (policy.access == 'read' or binding.get('binding_access') == 'read'
                                                     or self._binding_read_only(binding['id'])):
            raise PermissionError('工作空间仅授权读取')
        if inside:
            if check_canonical and workspace['kind'] == 'device_fs' and root.is_absolute() and target.resolve() != target:
                raise ValueError('工作区路径不能经过符号链接')
            return {'root': str(root), 'resource_kind': 'directory'}
        resource = dict(location_id=workspace['location_id'], workspace_id=workspace.get('id'),
                        action=action, root=str(target),
                        resource_kind='directory' if directory else 'file')
        temporary = self.once.get()
        grant = self.permissions.matching(self.session, resource)
        if check_canonical and workspace['kind'] == 'device_fs' and (temporary or grant):
            if target.resolve() != target:
                raise ValueError('请直接使用规范路径，不能授权符号链接')
        temporary_grants = temporary if isinstance(temporary, tuple) else (temporary,)
        for candidate in temporary_grants:
            if (candidate and candidate.get('workspace_id') == resource['workspace_id']
                    and candidate['location_id'] == resource['location_id'] and covers(candidate, resource)):
                return candidate
        if grant:
            return grant
        scoped_read = self._interaction_read(workspace, target, action, directory, check_canonical)
        if scoped_read:
            return scoped_read
        try:
            return self.catalog.authorize(workspace['location_id'], str(target), action, self.run)
        except PermissionError as exc:
            if workspace['kind'] == 'device_fs':
                self.catalog._safe_root(str(target.resolve() if check_canonical else target))
                if check_canonical and target.resolve() != target:
                    raise ValueError('请直接使用规范路径，不能授权符号链接') from exc
            raise MissingPermission(resource) from exc

    def _binding_read_only(self, workspace_id):
        return bool(self.store.query('''SELECT 1 FROM session_workspaces
            WHERE session=? AND workspace_id=? AND access='read' ''', (self.session, workspace_id)))

    def _resolve(self, path, action, *, directory=False, create_default=False):
        w, target = self._target(path, directory=directory)
        grant = self._authorize(w, target, action, directory)
        # Use the grant root as boundary; workspace is only the default resolution root.
        boundary = Path(grant['root'])
        if grant.get('resource_kind') == 'file':
            boundary = boundary.parent
        routed: dict = dict(w,root=str(boundary),execution_root=w['root'])
        if directory:routed['create_root']=create_default
        connector=self.registry.get(w['kind'],w['location_id'])
        ws=connector.open(routed,WorkspaceContext(self.session,self.run,self.task,self.step))
        relative=target.relative_to(boundary).as_posix()
        if not directory:
            if relative=='.':raise ValueError('需要文件路径而不是授权目录')
            ws.path(relative)  # Endpoint enforces canonical path/symlink checks too.
        return ws,relative,w,target
    def path(self,path):
        _,_,w,target=self._resolve(path,'read')
        return f"{w['kind']}:{w['location_id']}:{target}"
    def read_version(self,path):
        ws,p,_,_=self._resolve(path,'read');return ws.read_version(p)
    def read(self,path):return self.read_version(path)[0]
    def read_bytes(self,path):
        ws,p,_,_=self._resolve(path,'read');return ws.read_bytes(p)
    def head(self,path):
        ws,p,_,_=self._resolve(path,'read');return ws.head(p)
    def write(self,path,content,expected=_UNSET,reverts=None):
        ws,p,w,target=self._resolve(path,'write')
        result=ws.write(p,content,expected,reverts)
        return dict(result,resource={'backend':w['kind'],'location_id':w['location_id'],'path':str(target)})
    def read_binary_version(self, path):
        ws,p,_,_=self._resolve(path,'read');return ws.read_binary_version(p)

    def check_access(self, path, action='read'):
        self._resolve(path, action)

    def authorize_execution(self, required_access):
        self._authorize(self.workspace, Path(self.root), required_access, directory=True, check_canonical=False)

    def mkdir(self, path, *, parents=False):
        ws, relative, space, _ = self._resolve(path, 'write', directory=True)
        if space['kind'] != 'device_fs' or not isinstance(ws, WorkspaceMkdirPort):
            raise UnsupportedCapability('mkdir')
        return dict(ws.mkdir(relative, parents=parents), path=path)

    def files_under(self, directory):
        ws, relative, _, _ = self._resolve(directory, 'read', directory=True)
        return ws.files_under(relative)

    def list_directory(self, directory):
        ws, relative, _, _ = self._resolve(directory, 'read', directory=True, create_default=directory=='.')
        return ws.list_directory(relative)

    def tree(self, directory, *, max_depth, max_entries, include_hidden):
        ws, relative, _, _ = self._resolve(directory, 'read', directory=True, create_default=directory=='.')
        return ws.tree(relative, max_depth=max_depth, max_entries=max_entries, include_hidden=include_hidden)

    def analysis_file(self, path) -> tuple[WorkspaceAnalysisPort, str]:
        endpoint, relative, _, _ = self._resolve(path, 'read')
        if not isinstance(endpoint, WorkspaceAnalysisPort):
            raise UnsupportedCapability('analysis_file')
        return endpoint, relative

    def analysis_root(self, path):
        endpoint, relative, workspace, target = self._resolve(path, 'read', directory=True, create_default=path=='.')
        return endpoint, relative, (workspace['kind'], workspace['location_id'], workspace['id'], str(target))

    def analysis_text(self, path, *, max_bytes, versioned):
        endpoint, relative, workspace, target = self._resolve(path, 'read')
        if not isinstance(endpoint, WorkspaceAnalysisPort):
            raise UnsupportedCapability('analysis_text')
        result = endpoint.analysis_text(relative, max_bytes=max_bytes, versioned=versioned)
        return result, f"{workspace['kind']}:{workspace['location_id']}:{target}"

    def analysis_search(self, path, **options):
        endpoint, relative = self.analysis_file(path)
        return endpoint.analysis_search(relative, **options)

    def write_bytes(self, path, content, *, expected, operation_id=None):
        ws,p,w,target=self._resolve(path,'write')
        result=ws.write_bytes(p,content,expected=expected,operation_id=operation_id)
        return dict(result, resource={'backend':w['kind'],'location_id':w['location_id'],'path':str(target)})

    def delete_version(self, path, *, expected, operation_id=None):
        ws,p,_,_=self._resolve(path,'write')
        return ws.delete_version(p,expected=expected,operation_id=operation_id)

    def delete(self,path):
        ws,p,_,_=self._resolve(path,'write');return ws.delete(p)

    def move(self, source, destination, *, expected_source_version=None, reverts=None):
        origin, src, source_space, _ = self._resolve(source, 'write')
        target, dst, destination_space, destination_path = self._resolve(destination, 'write')
        if (source_space['kind'] != 'device_fs' or destination_space['kind'] != 'device_fs'
                or source_space['location_id'] != destination_space['location_id']):
            raise UnsupportedCapability('move (requires a common device filesystem)')
        if not isinstance(origin, WorkspaceMoveEndpoint):
            raise UnsupportedCapability('move')
        result = origin.move_to(src, target, dst, expected_version=expected_source_version, reverts=reverts)
        return dict(result, source=source, destination=destination,
                    resource={'backend': destination_space['kind'], 'location_id': destination_space['location_id'],
                              'path': str(destination_path)})
    def files(self):
        w=self.workspace
        self._authorize(w, Path(w['root']), 'read', True)
        return self.registry.get(w['kind'],w['location_id']).open(w,WorkspaceContext(self.session,self.run,self.task,self.step)).files()
    def revert(self,cid):
        record=self.registry.find_change(cid,self.session)
        if not record:raise ValueError('变更不存在')
        if record.get('move_data'):
            if record['status'] != 'committed':
                raise ValueError('只能撤销已完成的移动')
            if record['location_id'] != self.catalog.device_id:
                raise ConnectorUnavailable('原移动所在客户端不可用')
            details = json.loads(record['move_data'])
            result = self.move(details['destination']['path'], details['source']['path'],
                               expected_source_version=details['version'], reverts=cid)
            return str(result['change_id'])
        workspace = self.catalog.get(record['workspace_id']) if record.get('workspace_id') else None
        backend = record.get('backend') or 'device_fs'
        location = record.get('location_id') or self.catalog.device_id
        if workspace and (workspace['kind'], workspace['location_id']) != (backend, location):
            raise PermissionError('变更记录的位置与原工作空间不一致')
        root = Path(record['root'])
        original = dict(workspace or {}, id=record.get('workspace_id'), kind=backend, location_id=location,
                        root=str(root), blob_root=record.get('blob_root') or str(self.catalog.data/'blobs'))
        if backend == 'cloud_storage':
            if 'location_root' not in original:
                original['location_root'] = self.store.query(
                    'SELECT root FROM workspace_locations WHERE id=?', (location,))[0]['root']
            if root.is_absolute():
                root = root.relative_to(Path(original['location_root']))
            original['root'] = str(root)
        target = root / record['path']
        binding = self.catalog.binding_for_change(record, workspace, self.owner)
        self._authorize(original, target, 'write', binding=binding)
        connector = self.registry.get(backend, location)
        ws = connector.open(original, WorkspaceContext(self.session, self.run, record.get('task_id'), self.step))
        return ws.revert(cid)
    def check_grant_root(self, root: str) -> str:
        if not self.access.allow_external:
            raise PermissionError('当前工作空间不支持授权额外目录')
        self.catalog._safe_root(root)
        return self.catalog.device_id

    def grant_access(self, path, access):
        """Persist a grant after the caller has obtained approval.

        Trusted application entry point, never expose directly as an unapproved tool.
        Endpoint authorization remains enforced on subsequent operations.
        """
        self.check_grant_root(path)
        if access not in ('read', 'write'):
            raise ValueError('access 必须为 read 或 write')
        return self.catalog.grant(path, access, self.run)
