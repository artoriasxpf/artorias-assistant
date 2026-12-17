"""User-scoped control operations on the shared business database."""
import hashlib
from pathlib import Path
from artorias_runtime.permissions import Permissions
from artorias_runtime.workspace.catalog import WorkspaceCatalog, personal_location
from artorias_shared.ids import uid
from artorias_shared.identity import principal


class UserCommands:
    def __init__(self, store, commands, *, registry=None, before_submit=None):
        self.registry = registry
        self.before_submit = before_submit
        self.store = store
        self.commands = commands
        self.grants = Permissions(store)
        self.catalog = WorkspaceCatalog(store)

    def require_session(self, sid):
        if not self.store.query('SELECT 1 FROM session_owners WHERE session=? AND principal=?',
                                (sid, principal.get())):
            raise KeyError(sid)

    def require_run(self, rid):
        if not self.store.query("""SELECT 1 FROM runs r JOIN session_owners o ON r.session=o.session
            WHERE r.id=? AND o.principal=?""", (rid, principal.get())):
            raise KeyError(rid)

    def sessions(self):
        return self.store.query("""SELECT s.*, (SELECT substr(m.content,1,80) FROM messages m
            WHERE m.session=s.id AND m.role='user' ORDER BY m.rowid LIMIT 1) AS title
            FROM sessions s JOIN session_owners o ON o.session=s.id
            WHERE o.principal=? ORDER BY s.rowid DESC""", (principal.get(),))

    def workspace(self, sid):
        self.require_session(sid)
        workspace = self.catalog.current(sid)
        self.catalog.access_for(workspace, principal.get())
        return {key: workspace[key] for key in ('id', 'name', 'location_id', 'root', 'kind')}

    def workspaces(self):
        return self.catalog.for_owner(principal.get())

    def select_workspace(self, sid, wid):
        self.require_session(sid)
        try:
            self.catalog.select(sid, wid)
        except PermissionError as exc:
            raise KeyError(wid) from exc
        return self.workspace(sid)

    def _workspace_registry(self, sid):
        self.require_session(sid)
        if self.registry is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('未配置设备网关')
        return self.registry

    def changes(self, sid):
        return self._workspace_registry(sid).list_changes(sid)

    def _workspace_service(self, sid):
        from artorias_runtime.workspace.routing import WorkspaceService
        return WorkspaceService(self.store, sid, registry=self._workspace_registry(sid))

    def files(self, sid):
        return [{'path': path} for path in self._workspace_service(sid).files()]

    def file(self, sid, path):
        return {'content': self._workspace_service(sid).read(path)}

    def permissions(self, sid):
        self.require_session(sid)
        return self.grants.active_grants(sid)

    def revoke_permission(self, sid, gid):
        self.require_session(sid)
        return self.grants.revoke(sid, gid)

    def revert_change(self, sid, cid):
        return {'id': self._workspace_service(sid).revert(cid)}

    def change_content(self, sid, cid, version):
        registry = self._workspace_registry(sid)
        record = registry.find_change(cid,sid)
        if not record or version not in (record['before_hash'],record['after_hash']):
            raise KeyError(cid)
        from artorias_shared.workspace import UnsupportedCapability, WorkspaceChangeContentPort, WorkspaceContext
        from artorias_runtime.workspace.catalog import WorkspaceCatalog
        if not any(w['id']==record['workspace_id'] for w in self.workspaces()):
            raise PermissionError('工作空间授权无效')
        workspace = WorkspaceCatalog(self.store).get(record['workspace_id'])
        fs = registry.get(workspace['kind'],workspace['location_id']).open(workspace,WorkspaceContext(sid))
        if not isinstance(fs, WorkspaceChangeContentPort):
            raise UnsupportedCapability('change_content')
        data = fs.change_content(cid,version)
        if hashlib.sha256(data).hexdigest()!=version:
            raise ValueError('备份内容校验失败')
        return data

    def workspace_artifact(self, sid, ref):
        from artorias_runtime.workspace.artifacts import read
        return read(self.store, self._workspace_registry(sid), sid, ref)

    def artifact(self, sid, execution_id, artifact_id):
        from artorias_runtime.storage.executions import ExecutionRepository
        from artorias_shared.workspace import UnsupportedCapability

        self.require_session(sid)
        row = ExecutionRepository(self.store).get(execution_id)
        if not row or row['session_id'] != sid:
            raise KeyError(execution_id)
        item = next((item for item in (row['result'] or {}).get('artifacts', [])
                     if item['id'] == artifact_id and item['action'] == 'write'), None)
        if item is None:
            raise KeyError(artifact_id)
        if any(p['artifact_id']==artifact_id for p in row['result'].get('published', [])):
            from artorias_runtime.workspace.artifacts import read
            return read(self.store, self._workspace_registry(sid), sid, artifact_id, expected=item['sha256'])['content']
        if 'runner' in row['plan']:
            raise UnsupportedCapability('remote_execution_artifact')
        for name in (execution_id, artifact_id):
            if not name or name in ('.', '..') or Path(name).name != name:
                raise KeyError(name)
        path = Path(self.store.path).parent / 'executions' / execution_id / 'artifacts' / artifact_id
        if path.resolve() != path.absolute():
            raise KeyError(artifact_id)
        return path.read_bytes()

    def review_evidence(self, sid, review_id):
        from .review_evidence import review_delivery

        self.require_session(sid)
        row, evidence = review_delivery(self.store, sid, review_id)
        reference = row['evidence_ref']
        if evidence is None:
            return {'content': row['result'], 'media_type': 'text/plain'}
        if evidence.get('change_id'):
            data = self.change_content(sid, evidence['change_id'], row['evidence_version'])
        elif execution_id := evidence.get('execution_id'):
            data = self.artifact(sid, execution_id, reference)
        else:
            data = self.change_content(sid, reference, row['evidence_version'])
        return {'content': data, 'media_type': 'application/octet-stream'}

    def timeline(self, sid, before, limit):
        from artorias_runtime.storage.timeline import page
        self.require_session(sid)
        return page(self.store, sid, before, limit)

    def turn_events(self, sid, rid, after, through, limit):
        from artorias_runtime.storage.timeline import process_page
        self.require_session(sid)
        return process_page(self.store, sid, rid, after, through, limit)

    def events(self, sid, after):
        self.require_session(sid)
        return self.store.events(sid, after)

    def create_session(self):
        user = principal.get()
        if not user:
            raise PermissionError('缺少用户身份')
        sid = uid()
        location = personal_location(user)
        root = 'personal'
        with self.store.tx() as db:
            db.execute('INSERT INTO sessions(id) VALUES(?)', (sid,))
            db.execute('INSERT INTO session_owners(session,principal) VALUES(?,?)', (sid,user))
            db.execute("""INSERT OR IGNORE INTO workspace_locations(id,kind,root,blob_root)
                VALUES(?,'cloud_storage',?,?)""", (location,'tenants/'+location+'/files','tenants/'+location+'/blobs'))
            db.execute("""INSERT OR IGNORE INTO workspaces(id,name,location_id,root)
                VALUES(?,'个人工作空间',?,?)""", (uid(),location,root))
            db.execute("""INSERT INTO session_workspaces(session,workspace_id)
                SELECT ?,id FROM workspaces WHERE location_id=? AND root=?""", (sid,location,root))
        return {'id': sid}

    def submit_message(self, session, text, request_key):
        self.require_session(session)
        if self.before_submit is not None:
            self.before_submit(principal.get(), session)
        return self.commands.submit_message(session, text, request_key)

    def cancel_run(self, run):
        self.require_run(run)
        return self.commands.cancel_run(run)

    def decide(self, run, decision, request_seq=None):
        self.require_run(run)
        return self.commands.decide(run, decision, request_seq)

    def review(self, session, review_id, decision):
        self.require_session(session)
        return self.commands.review(session, review_id, decision)

    def resume_execution(self, sid, step_id, generation, additional_calls, request_key):
        self.require_session(sid)
        return self.commands.resume_execution(sid, step_id, generation, additional_calls, request_key)
