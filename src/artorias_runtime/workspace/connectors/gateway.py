"""File operations dispatched to the workspace's pinned gateway route."""
from pathlib import PurePosixPath
import httpx
import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5
from artorias_runtime.permissions import tool_call

from artorias_shared.device_channel import WRITE, pack, unpack
from artorias_shared.workspace import (
    Connector, ConnectorUnavailable, DirectoryEntry, DirectoryTree, UnsupportedCapability,
    UNSET_VERSION, VersionConflict, WorkspaceAnalysisPort, WorkspaceChangeContentPort, WorkspaceContext, WorkspaceMkdirPort, WorkspaceFilesPort,
)
from .registry import ConnectorRegistry


class GatewayWorkspaceFiles(WorkspaceFilesPort, WorkspaceAnalysisPort, WorkspaceMkdirPort, WorkspaceChangeContentPort):
    def __init__(self, route, workspace, context, store):
        self.route, self.workspace, self.context, self.store = route, workspace, context, store

    def path(self, path):
        value = PurePosixPath(path)
        if value.is_absolute() or '..' in value.parts or '\\' in path or '\x00' in path:
            raise ValueError('非法工作空间相对路径')
        return str(value)

    def describe(self) -> dict:
        return dict(self.workspace)

    def read(self, path: str) -> str:
        return self.read_version(path)[0]

    def files(self) -> list[str]:
        return self._call('files')

    def files_under(self, directory: str) -> list[str]:
        return self._call('files_under', directory)

    def list_directory(self, directory: str) -> list[DirectoryEntry]:
        return self._call('list_directory', directory)

    def tree(self, directory: str, *, max_depth: int, max_entries: int | None,
             include_hidden: bool) -> DirectoryTree:
        return self._call('tree', directory, max_depth=max_depth, max_entries=max_entries,
                          include_hidden=include_hidden)

    def file_event_snapshot(self, directory, suffix):
        return self._call('file_event_snapshot',directory,suffix)

    def head(self, path: str) -> str | None:
        return self._call('head', path)

    def read_bytes(self, path: str) -> bytes:
        return self._call('read_bytes', path)

    def read_version(self, path: str) -> tuple[str, str]:
        text, version = self._call('read_version', path)
        return text, version

    def read_binary_version(self, path: str) -> tuple[bytes, str]:
        data, version = self._call('read_binary_version', path)
        return data, version

    def write(self, path: str, content: str, expected: object = UNSET_VERSION,
              reverts: str | None = None) -> dict:
        if expected is UNSET_VERSION:
            return self._call('write', path, content, reverts=reverts)
        return self._call('write', path, content, expected, reverts)

    def write_bytes(self, path: str, content: bytes, *, expected: str | None,
                    operation_id: str | None = None) -> dict:
        return self._call('write_bytes', path, content, expected=expected, operation_id=operation_id)

    def delete(self, path: str) -> str:
        return self._call('delete', path)

    def delete_version(self, path: str, *, expected: str, operation_id: str | None = None) -> dict:
        return self._call('delete_version', path, expected=expected, operation_id=operation_id)

    def revert(self, cid: str) -> str:
        return self._call('revert', cid)

    def mkdir(self, path: str, *, parents: bool = False) -> dict:
        return self._call('mkdir', path, parents=parents)

    def analysis_text(self, path: str, *, max_bytes: int, versioned: bool) -> dict:
        return self._call('analysis_text', path, max_bytes=max_bytes, versioned=versioned)

    def analysis_range(self, path: str, **options) -> dict:
        return self._call('analysis_range', path, **options)

    def analysis_inventory_page(self, path: str, **options) -> dict:
        return self._call('analysis_inventory_page', path, **options)

    def analysis_search_page(self, path: str, **options) -> dict:
        return self._call('analysis_search_page', path, **options)

    def analysis_search(self, path: str, **options) -> dict:
        return self._call('analysis_search', path, **options)

    def analysis_observation(self, path: str) -> dict:
        return self._call('analysis_observation', path)

    def change_content(self, change_id: str, version: str) -> bytes:
        return self._call('change_content', change_id, version)

    def _call(self, method: str, *args, **kwargs) -> Any:
        if kwargs.get('expected') is UNSET_VERSION:
            kwargs.pop('expected')
        body = dict(workspace_id=self.workspace['id'], context=self.context.to_wire(),
                    method=method,args=pack(args),kwargs=pack(kwargs))
        if self.route.mailbox:
            from artorias_runtime.scheduler.device_wait import exchange
            receipt = exchange(self.route.mailbox, self.route.location, 'workspace', body)
        else:
            receipt = None
        request_id = None
        call_id = tool_call.get()
        if method in WRITE and (call_id or kwargs.get('operation_id')):
            stable = json.dumps([call_id,body],sort_keys=True)
            request_id = str(uuid5(NAMESPACE_URL,stable))
        if receipt is None:
            try:
                response = self.route.workspace_rpc(body, request_id)
            except httpx.RequestError as exc:
                raise ConnectorUnavailable('设备操作未收到回执') from exc
        else:
            response = httpx.Response(receipt['status'], content=json.dumps(receipt['body']))
        if response.status_code>=500:
            raise ConnectorUnavailable(response.text[:500])
        if response.status_code==403:
            raise PermissionError('设备拒绝此操作')
        if response.is_error:
            try:
                detail = response.json().get('detail', response.text)
            except (AttributeError, ValueError):
                detail = response.text
            message = str(detail)[:1000]
            if message.startswith('unsupported_capability: '):
                raise UnsupportedCapability(message.removeprefix('unsupported_capability: '))
            if message.startswith('file_not_found: '):
                raise FileNotFoundError(message.removeprefix('file_not_found: '))
            if message.startswith('版本冲突'):
                raise VersionConflict(message)
            raise ValueError(message)
        packet = response.json()
        result = unpack(packet['result']) if method in WRITE else unpack(packet)
        if method in WRITE:
            key = result.get('change_id') if isinstance(result,dict) else result
            if isinstance(key,str):
                with self.store.tx() as db:
                    path = str(args[0])
                    if method == 'revert':
                        source = db.execute('SELECT path FROM gateway_file_changes WHERE id=? AND session=?',
                                            (path,self.context.session_id)).fetchone()
                        if source:
                            path = source[0]
                    db.execute("""INSERT OR IGNORE INTO gateway_file_changes
                        (id,session,workspace_id,path,before_hash,after_hash,run,task_id,step_key) VALUES(?,?,?,?,?,?,?,?,?)""",
                               (key,self.context.session_id,self.workspace['id'],path,packet.get('before_hash'),
                                packet.get('after_hash'),self.context.run_id,self.context.task_id,self.context.step_key))
        return result


class GatewayWorkspaceConnector(Connector):
    def __init__(self, route, store):
        self.route, self.store = route, store

    def open(self, workspace: dict, context: WorkspaceContext) -> GatewayWorkspaceFiles:
        if not workspace.get('id') or workspace['root'] != workspace.get('execution_root',workspace['root']):
            raise PermissionError('远程设备仅允许已绑定的工作空间')
        return GatewayWorkspaceFiles(self.route,workspace,context,self.store)


class GatewayChanges:
    def __init__(self, store):
        self.store = store
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS gateway_file_changes (
                id TEXT PRIMARY KEY,session TEXT NOT NULL,workspace_id TEXT NOT NULL,path TEXT NOT NULL,
                before_hash TEXT,after_hash TEXT,run TEXT,task_id TEXT)""")
            columns = {row[1] for row in db.execute('PRAGMA table_info(gateway_file_changes)')}
            for name in ('run', 'task_id', 'step_key'):
                if name not in columns:
                    db.execute(f'ALTER TABLE gateway_file_changes ADD COLUMN {name} TEXT')

    def list_changes(self, session_id: str) -> list[dict]:
        return self.store.query('''SELECT id,session,workspace_id,path,before_hash,after_hash,created_at,updated_at
            FROM gateway_file_changes WHERE session=? ORDER BY rowid DESC''', (session_id,))

    def find_change(self, change_id: str, session_id: str) -> dict | None:
        rows = self.store.query('''SELECT c.*,w.root,w.location_id,l.kind AS backend,l.blob_root
            FROM gateway_file_changes c JOIN workspaces w ON w.id=c.workspace_id
            JOIN workspace_locations l ON l.id=w.location_id WHERE c.session=? AND c.id=?''', (session_id, change_id))
        return rows[0] if rows else None


def gateway_registry(store, routes, *, resolve=None):
    registry = ConnectorRegistry(changes=GatewayChanges(store), resolve=resolve)
    for kind, location, runner in routes:
        registry.register(kind,location,GatewayWorkspaceConnector(runner,store))
    return registry
