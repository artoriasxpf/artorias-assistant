"""Resolve and authorize each operation; never reinterpret a rollback via current Session."""
import json
from pathlib import Path
from contextvars import ContextVar
from artorias_server.permissions import MissingPermission, Permissions, covers
from .catalog import WorkspaceCatalog
from .connectors import ConnectorRegistry
from artorias_shared.workspace import ConnectorUnavailable, WorkspaceContext, UNSET_VERSION
_UNSET = UNSET_VERSION

class WorkspaceService:
    def __init__(self, store, session, run=None, task=None, registry=None):
        self.store,self.session,self.run,self.task=store,session,run,task
        self.catalog=WorkspaceCatalog(store)
        self.permissions = Permissions(store)
        self.once = ContextVar("operation_file_permission", default=None)
        self.registry=registry or ConnectorRegistry()
        w=self.catalog.task_binding(task,session) if task else self.catalog.current(session)
        self.workspace=self.catalog.snapshot_run(run,session,task or '',w['id']) if run else w
        self.root=self.workspace['root']
    def describe(self):
        return {k:self.workspace[k] for k in ('id','name','kind','location_id','root')}
    def _target(self, path, *, directory=False):
        if not isinstance(path,str) or not path or '\x00' in path:raise ValueError('路径不能为空')
        w=self.workspace
        if path.startswith('workspace://'):
            wid,sep,path=path[len('workspace://'):].partition('/')
            if not sep:raise ValueError('必须指定空间内的文件路径')
            if not path and not directory:raise ValueError('必须指定空间内的文件路径')
            w=self.catalog.get(wid)
            if Path(path).is_absolute():raise ValueError('空间引用只能使用相对路径')
        elif Path(path).is_absolute():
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

    def _authorize(self, workspace, target, action, directory=False):
        resource = dict(location_id=workspace['location_id'], workspace_id=workspace.get('id'),
                        action=action, root=str(target),
                        resource_kind='directory' if directory else 'file')
        temporary = self.once.get()
        grant = self.permissions.matching(self.session, resource)
        if workspace['kind'] == 'device_fs' and (temporary or grant):
            if target.resolve() != target:
                raise ValueError('请直接使用规范路径，不能授权符号链接')
        temporary_grants = temporary if isinstance(temporary, tuple) else (temporary,)
        for candidate in temporary_grants:
            if (candidate and candidate.get('workspace_id') == resource['workspace_id']
                    and candidate['location_id'] == resource['location_id'] and covers(candidate, resource)):
                return candidate
        if grant:
            return grant
        try:
            return self.catalog.authorize(workspace['location_id'], str(target), action, self.run)
        except PermissionError as exc:
            if workspace['kind'] == 'device_fs':
                self.catalog._safe_root(str(target.resolve()))
                if target.resolve() != target:
                    raise ValueError('请直接使用规范路径，不能授权符号链接') from exc
            raise MissingPermission(resource) from exc

    def _resolve(self, path, action, *, directory=False, create_default=False):
        w, target = self._target(path, directory=directory)
        grant = self._authorize(w, target, action, directory)
        # Use the grant root as boundary; workspace is only the default resolution root.
        boundary = Path(grant['root'])
        if grant.get('resource_kind') == 'file':
            boundary = boundary.parent
        routed=dict(w,root=str(boundary),execution_root=w['root'])
        if directory:routed['create_root']=create_default
        connector=self.registry.get(w['kind'],w['location_id'])
        ws=connector.open(routed,WorkspaceContext(self.session,self.run,self.task))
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

    def mkdir(self, path, *, parents=False):
        ws, relative, space, _ = self._resolve(path, 'write', directory=True)
        operation = getattr(ws, 'mkdir', None)
        if space['kind'] != 'device_fs' or operation is None:
            raise ConnectorUnavailable('当前连接器不支持创建目录')
        return dict(operation(relative, parents=parents), path=path)

    def files_under(self, directory):
        ws,relative,_,_=self._resolve(directory,'read',directory=True)
        if hasattr(ws,'files_under'):
            return ws.files_under(relative)
        # Older injected connectors only support listing their root.
        if relative=='.':return ws.files()
        prefix=ws.path(relative).rstrip('/')+'/'
        return [name[len(prefix):] for name in ws.files() if name.startswith(prefix)]

    def list_directory(self, directory):
        endpoint, relative, _, _ = self._resolve(directory, 'read', directory=True, create_default=directory=='.')
        list_directory = getattr(endpoint, 'list_directory', None)
        if list_directory is None:
            raise ConnectorUnavailable('目标连接器不支持目录列表')
        return list_directory(relative)

    def tree(self, directory, *, max_depth, max_entries, include_hidden):
        endpoint, relative, _, _ = self._resolve(directory, 'read', directory=True, create_default=directory=='.')
        tree = getattr(endpoint, 'tree', None)
        if tree is None:
            raise ConnectorUnavailable('目标连接器不支持目录树')
        return tree(relative, max_depth=max_depth, max_entries=max_entries, include_hidden=include_hidden)

    def analysis_root(self, path):
        endpoint, relative, workspace, target = self._resolve(path, 'read', directory=True, create_default=path=='.')
        return endpoint, relative, (workspace['kind'], workspace['location_id'], workspace['id'], str(target))

    def analysis_text(self, path, *, max_bytes, versioned):
        endpoint, relative, workspace, target = self._resolve(path, 'read')
        operation = getattr(endpoint, 'analysis_text', None)
        if operation is None:
            raise ConnectorUnavailable('目标连接器不支持有界文本读取')
        result = operation(relative, max_bytes=max_bytes, versioned=versioned)
        return result, f"{workspace['kind']}:{workspace['location_id']}:{target}"

    def analysis_search(self, path, **options):
        endpoint, relative, _, _ = self._resolve(path, 'read')
        operation = getattr(endpoint, 'analysis_search', None)
        if operation is None:
            raise ConnectorUnavailable('目标连接器不支持有界正文搜索')
        return operation(relative, **options)

    def _lsp_readable(self, space, path):
        try:
            self.catalog.authorize(space['location_id'], str(Path(path).resolve()), 'read', self.run)
            return True
        except (PermissionError, KeyError, ValueError):
            return False

    async def lsp_symbols(self, root='.', *, path=None, query='', kind=None, language=None,
                          max_tokens=4000, cursor=None):
        if path:
            endpoint, relative, space, _ = self._resolve(path, 'read')
            operation = getattr(endpoint, 'lsp_symbols', None)
            if operation is None:
                raise ConnectorUnavailable('目标连接器不支持语义查询')
            result = await operation('.', path=relative, query=query, kind=kind,
                                     language=language, max_tokens=max_tokens, cursor=cursor)
        else:
            endpoint, relative, space, _ = self._resolve(
                root, 'read', directory=True, create_default=root == '.')
            operation = getattr(endpoint, 'lsp_symbols', None)
            if operation is None:
                raise ConnectorUnavailable('目标连接器不支持语义查询')
            result = await operation(relative, query=query, kind=kind,
                                     language=language, max_tokens=max_tokens, cursor=cursor)
        symbols = result.get('symbols', [])
        kept = [item for item in symbols if item.get('path') and self._lsp_readable(space, item['path'])]
        result['symbols'] = kept
        result['count'] = len(kept)
        result['filtered'] = len(symbols) - len(kept)
        return result

    async def lsp_query(self, path, operation, *, line, character,
                        include_declaration=True, max_results=100, language=None):
        endpoint, relative, space, _ = self._resolve(path, 'read')
        handler = getattr(endpoint, 'lsp_query', None)
        if handler is None:
            raise ConnectorUnavailable('目标连接器不支持语义查询')
        result = await handler(relative, operation, line=line, character=character,
                               include_declaration=include_declaration,
                               max_results=max_results, language=language)
        if 'locations' in result:
            kept = [item for item in result['locations']
                    if item.get('path') and self._lsp_readable(space, item['path'])]
            result['filtered'] = len(result['locations']) - len(kept)
            result['locations'] = kept
            result['count'] = len(kept)
        return result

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
            raise ConnectorUnavailable('移动要求源和目标位于同一客户端的本机文件系统')
        move_to = getattr(origin, 'move_to', None)
        if move_to is None:
            raise ConnectorUnavailable('当前客户端连接器不支持文件移动')
        result = move_to(src, target, dst, expected_version=expected_source_version, reverts=reverts)
        return dict(result, source=source, destination=destination,
                    resource={'backend': destination_space['kind'], 'location_id': destination_space['location_id'],
                              'path': str(destination_path)})
    def files(self):
        w=self.workspace
        self._authorize(w, Path(w['root']), 'read', True)
        return self.registry.get(w['kind'],w['location_id']).open(w,WorkspaceContext(self.session,self.run,self.task)).files()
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
            return result['change_id']
        backend=record['backend'] or 'device_fs';location=record['location_id'] or self.catalog.device_id
        target=Path(record['root'])/record['path']
        if backend=='cloud_storage':
            loc=self.store.query('SELECT * FROM workspace_locations WHERE id=?',(location,))[0]
            logical=target.relative_to(Path(loc['root'])).as_posix()
            self._authorize(dict(id=record['workspace_id'], location_id=location, kind=backend), Path(logical), 'write')
        else:self._authorize(dict(id=record['workspace_id'], location_id=location, kind=backend), target, 'write')
        # Original root and blob location are authoritative, including pre-v0.5 records.
        w=dict(id=record['workspace_id'],kind=backend,location_id=location,root=record['root'],blob_root=record['blob_root'] or str(self.catalog.data/'blobs'))
        connector=self.registry.get(backend,location)
        if backend=='cloud_storage':
            w['location_root']=loc['root'];w['root']=str(Path(record['root']).relative_to(Path(loc['root'])))
        ws=connector.open(w,WorkspaceContext(self.session,self.run,record['task_id']))
        return ws.revert(cid)
    def grant_access(self, path, access):
        """Persist a grant after the caller has obtained approval.

        Trusted application entry point, never expose directly as an unapproved tool.
        Endpoint authorization remains enforced on subsequent operations.
        """
        if access not in ('read', 'write'):
            raise ValueError('access 必须为 read 或 write')
        return self.catalog.grant(path, access, self.run)
