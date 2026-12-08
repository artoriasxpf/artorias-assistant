"""User-scoped control operations on the shared business database."""
import hashlib
from artorias_shared.ids import uid
from artorias_shared.identity import principal


class UserCommands:
    def __init__(self, store, commands, *, registry=None, before_submit=None):
        self.registry = registry
        self.before_submit = before_submit
        self.store = store
        self.commands = commands

    def require_session(self, sid):
        if not self.store.query('SELECT 1 FROM session_owners WHERE session=? AND principal=?',
                                (sid, principal.get())):
            raise KeyError(sid)

    def require_run(self, rid):
        if not self.store.query("""SELECT 1 FROM runs r JOIN session_owners o ON r.session=o.session
            WHERE r.id=? AND o.principal=?""", (rid, principal.get())):
            raise KeyError(rid)

    def sessions(self):
        return self.store.query("""SELECT s.* FROM sessions s JOIN session_owners o ON o.session=s.id
            WHERE o.principal=? ORDER BY s.rowid DESC""", (principal.get(),))

    def workspace(self, sid):
        self.require_session(sid)
        return self.store.query("""SELECT w.id,w.name,w.location_id,w.root,l.kind FROM session_workspaces s
            JOIN workspaces w ON w.id=s.workspace_id JOIN workspace_locations l ON l.id=w.location_id
            WHERE s.session=?""", (sid,))[0]

    def workspaces(self):
        user = principal.get()
        personal = 'cloud-user-' + hashlib.sha256(user.encode()).hexdigest()
        return self.store.query("""SELECT w.id,w.location_id,w.root,w.name,l.kind FROM workspaces w
            JOIN workspace_locations l ON l.id=w.location_id
            LEFT JOIN device_location_owners o ON o.location=w.location_id
            WHERE o.principal=? OR w.location_id=? ORDER BY w.name,w.id""",(user,personal))

    def select_workspace(self, sid, wid):
        self.require_session(sid)
        if not any(item['id']==wid for item in self.workspaces()):
            raise KeyError(wid)
        from artorias_runtime.workspace.catalog import WorkspaceCatalog
        WorkspaceCatalog(self.store).select(sid,wid)
        return self.workspace(sid)

    def _changes(self, sid):
        self.require_session(sid)
        if self.registry is None:
            from artorias_shared.workspace import ConnectorUnavailable
            raise ConnectorUnavailable('未配置设备网关')
        return self.registry

    def changes(self, sid):
        return self._changes(sid).list_changes(sid)

    def revert_change(self, sid, cid):
        registry = self._changes(sid)
        from artorias_runtime.workspace.routing import WorkspaceService
        return {'id':WorkspaceService(self.store,sid,registry=registry).revert(cid)}

    def change_content(self, sid, cid, version):
        registry = self._changes(sid)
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
        location = 'cloud-user-' + hashlib.sha256(user.encode()).hexdigest()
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
