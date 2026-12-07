"""File operations dispatched to the workspace's pinned gateway route."""
from pathlib import PurePosixPath
import httpx
import json
from uuid import NAMESPACE_URL, uuid5
from artorias_runtime.permissions import tool_call

from artorias_shared.device_channel import READ, WRITE, pack, unpack
from artorias_shared.workspace import ConnectorUnavailable, UNSET_VERSION
from .registry import ConnectorRegistry


class GatewayFiles:
    def __init__(self, route, workspace, context, store):
        self.route, self.workspace, self.context, self.store = route, workspace, context, store

    def path(self, path):
        value = PurePosixPath(path)
        if value.is_absolute() or '..' in value.parts or '\\' in path or '\x00' in path:
            raise ValueError('非法工作空间相对路径')
        return str(value)

    def __getattr__(self, method):
        if method not in READ | WRITE:
            raise AttributeError(method)

        def call(*args, **kwargs):
            if method == 'write' and len(args)>2 and args[2] is UNSET_VERSION:
                if len(args)>3:
                    kwargs['reverts'] = args[3]
                args = args[:2]
            if kwargs.get('expected') is UNSET_VERSION:
                kwargs.pop('expected')
            body = dict(workspace_id=self.workspace['id'], context=self.context.to_wire(),
                        method=method,args=pack(args),kwargs=pack(kwargs))
            if self.route.mailbox:
                from artorias_runtime.scheduler.device_wait import exchange
                receipt = exchange(self.route.mailbox, self.route.location, 'workspace', body)
            else:
                receipt = None
            headers = self.route.headers.copy()
            call_id = tool_call.get()
            if method in WRITE and (call_id or kwargs.get('operation_id')):
                stable = json.dumps([call_id,body],sort_keys=True)
                headers['X-Request-ID'] = str(uuid5(NAMESPACE_URL,stable))
            if receipt is None:
                with httpx.Client(timeout=30,trust_env=False) as client:
                    try:
                        response = client.post(self.route.url+'/workspace',headers=headers,json=body)
                    except httpx.RequestError as exc:
                        raise ConnectorUnavailable('设备操作未收到回执') from exc
            else:
                response = httpx.Response(receipt['status'], json=receipt['body'])
            if response.status_code>=500:
                raise ConnectorUnavailable(response.text[:500])
            if response.status_code==403:
                raise PermissionError('设备拒绝此操作')
            if response.is_error:
                raise ValueError(response.text[:500])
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
                        db.execute("""INSERT OR IGNORE INTO gateway_file_changes(id,session,workspace_id,path,before_hash,after_hash)
                            VALUES(?,?,?,?,?,?)""",(key,self.context.session_id,self.workspace['id'],path,packet.get('before_hash'),packet.get('after_hash')))
            return result
        return call


class GatewayConnector:
    def __init__(self, route, store):
        self.route, self.store = route, store

    def open(self, workspace, context):
        if not workspace.get('id') or workspace['root'] != workspace.get('execution_root',workspace['root']):
            raise PermissionError('远程设备仅允许已绑定的工作空间')
        return GatewayFiles(self.route,workspace,context,self.store)


class GatewayChanges:
    def __init__(self, store):
        self.store = store
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS gateway_file_changes (
                id TEXT PRIMARY KEY,session TEXT NOT NULL,workspace_id TEXT NOT NULL,path TEXT NOT NULL,before_hash TEXT,after_hash TEXT)""")

    def list_changes(self, session):
        return self.store.query('SELECT * FROM gateway_file_changes WHERE session=? ORDER BY rowid DESC',(session,))

    def find_change(self, key, session):
        rows = self.store.query('SELECT *,1 AS gateway FROM gateway_file_changes WHERE session=? AND id=?',(session,key))
        return rows[0] if rows else None


def gateway_registry(store, routes):
    registry = ConnectorRegistry(changes=GatewayChanges(store))
    for kind, location, runner in routes:
        registry.register(kind,location,GatewayConnector(runner,store))
    return registry
