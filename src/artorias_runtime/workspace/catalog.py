"""Workspace bindings, ownership and directory grants."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
from artorias_shared.ids import uid


@dataclass(frozen=True)
class WorkspaceAccess:
    access: str
    allow_external: bool


def personal_location(owner):
    return 'cloud-user-' + hashlib.sha256(owner.encode()).hexdigest()


class WorkspaceCatalog:
    def __init__(self, store):
        self.store = store
        self.data = Path(store.path).resolve().parent
        with store.tx() as c:
            c.executescript('''
CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY, location_id TEXT NOT NULL, name TEXT NOT NULL, root TEXT NOT NULL, UNIQUE(location_id,root));
CREATE TABLE IF NOT EXISTS session_workspaces(session TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, access TEXT NOT NULL DEFAULT 'write' CHECK(access IN ('read','write')));
CREATE TABLE IF NOT EXISTS task_workspaces(task TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, access TEXT NOT NULL DEFAULT 'write' CHECK(access IN ('read','write')));
CREATE TABLE IF NOT EXISTS run_workspace_bindings(run TEXT NOT NULL, task TEXT NOT NULL DEFAULT '', workspace_id TEXT NOT NULL, access TEXT NOT NULL DEFAULT 'write' CHECK(access IN ('read','write')), PRIMARY KEY(run,task));
CREATE TABLE IF NOT EXISTS workspace_grants(id TEXT PRIMARY KEY, location_id TEXT NOT NULL, scope_run TEXT NOT NULL DEFAULT '', root TEXT NOT NULL, access TEXT NOT NULL CHECK(access IN ('read','write')));
CREATE TABLE IF NOT EXISTS resource_changes(change_id TEXT PRIMARY KEY, task_id TEXT, workspace_id TEXT, location_id TEXT NOT NULL, backend TEXT NOT NULL, root TEXT NOT NULL, blob_root TEXT NOT NULL);
''')
            for table in ('session_workspaces', 'task_workspaces', 'run_workspace_bindings'):
                if 'access' not in {row[1] for row in c.execute(f'PRAGMA table_info({table})')}:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN access TEXT NOT NULL DEFAULT 'write' CHECK(access IN ('read','write'))")
            if 'step_key' not in {row[1] for row in c.execute('PRAGMA table_info(resource_changes)')}:
                c.execute('ALTER TABLE resource_changes ADD COLUMN step_key TEXT')
            # Stable device identity survives process restarts; use explicit configuration for deployments.
            device=c.execute("SELECT id FROM workspace_locations WHERE kind='device_fs' AND device_id IS NULL AND blob_root<>'' LIMIT 1").fetchone()
            self.device_id=device[0] if device else os.getenv('ARTORIAS_DEVICE_ID') or 'device_'+uid()
            c.execute('INSERT OR IGNORE INTO workspace_locations(id,kind,root,blob_root) VALUES(?,?,?,?)', (self.device_id,'device_fs','/',str(self.data/'blobs')))
            c.execute('INSERT OR IGNORE INTO workspace_locations(id,kind,root,blob_root) VALUES(?,?,?,?)', ('cloud-default','cloud_storage',str(self.data/'cloud/files'),str(self.data/'cloud/blobs')))
            if not c.execute("SELECT 1 FROM workspaces WHERE location_id='cloud-default' AND root='personal'").fetchone():
                c.execute('INSERT INTO workspaces(id,name,location_id,root) VALUES(?,?,?,?)',(uid(),'默认云端空间','cloud-default','personal'))
                c.execute('INSERT INTO workspace_grants(id,location_id,root,access,scope_run) VALUES(?,?,?,?,?)',(uid(),'cloud-default','personal','write',''))
    def register(self, name, root, kind='device_fs', *, _legacy=False, persistent=True):
        if kind not in ('device_fs','cloud_storage'): raise ValueError('未知空间类型')
        if kind=='device_fs':
            root=str(Path(root).expanduser().resolve())
            if not _legacy:self._safe_root(root)
            location=self.device_id
        else:
            root=root.strip('/')
            if not root or '..' in Path(root).parts or '\\' in root: raise ValueError('非法云端逻辑路径')
            location='cloud-default'
        with self.store.tx() as c:
            old=c.execute('SELECT id FROM workspaces WHERE location_id=? AND root=?',(location,root)).fetchone()
            wid=old[0] if old else uid()
            c.execute('INSERT OR IGNORE INTO workspaces(id,name,location_id,root) VALUES(?,?,?,?)',(wid,name,location,root))
            if persistent and not c.execute("SELECT 1 FROM workspace_grants WHERE location_id=? AND root=? AND access='write' AND scope_run=''",(location,root)).fetchone():
                c.execute('INSERT INTO workspace_grants(id,location_id,root,access,scope_run) VALUES(?,?,?,?,?)',(uid(),location,root,'write',''))
        return self.get(wid)
    def _safe_root(self, root):
        p=Path(root)
        if p==self.data or p in self.data.parents or self.data in p.parents:
            raise ValueError('不能授权应用数据目录及其祖先目录')
    def get(self, wid):
        rows=self.store.query('SELECT w.*,l.kind,l.device_id,l.blob_root,l.root AS location_root FROM workspaces w JOIN workspace_locations l ON l.id=w.location_id WHERE w.id=?',(wid,))
        if not rows:raise KeyError(wid)
        return rows[0]

    def owner(self, session):
        rows = self.store.query('SELECT principal FROM session_owners WHERE session=?', (session,))
        return rows[0]['principal'] if rows else None

    def for_owner(self, owner):
        return self.store.query("""SELECT w.id,w.location_id,w.root,w.name,l.kind,a.access AS published_access
            FROM workspaces w JOIN workspace_locations l ON l.id=w.location_id
            LEFT JOIN devices d ON d.id=l.device_id
            LEFT JOIN device_workspace_access a ON a.workspace_id=w.id AND a.device_id=d.id
            WHERE (d.owner_user_id=? AND a.access IN ('read','write')) OR w.location_id=?
            ORDER BY w.name,w.id""", (owner, personal_location(owner)))

    def access_for(self, workspace, owner):
        return self._access_for(self.store.query, workspace, owner)

    @staticmethod
    def _access_for(query, workspace, owner):
        if owner is None:
            if workspace.get('device_id') is not None:
                raise PermissionError('设备工作空间需要所属账户')
            return WorkspaceAccess(access='write', allow_external=True)
        if workspace['location_id'] == personal_location(owner):
            return WorkspaceAccess(access='write', allow_external=False)
        rows = query("""SELECT a.access FROM device_workspace_access a
            JOIN workspace_locations l ON l.device_id=a.device_id
            JOIN devices d ON d.id=l.device_id
            WHERE l.id=? AND a.workspace_id=? AND d.owner_user_id=?""",
                                (workspace['location_id'], workspace.get('id'), owner))
        if not rows or rows[0]['access'] not in ('read', 'write'):
            raise PermissionError('工作空间未发布或不属于当前账户')
        return WorkspaceAccess(access=rows[0]['access'], allow_external=False)

    @classmethod
    def describe_binding(cls, db, workspace, session):
        owner = db.execute('SELECT principal FROM session_owners WHERE session=?', (session,)).fetchone()
        try:
            policy = cls._access_for(lambda sql, args: db.execute(sql, args).fetchall(),
                                     workspace, owner['principal'] if owner else None)
        except PermissionError:
            return {'status': 'unavailable'}
        restricted = db.execute("""SELECT 1 FROM session_workspaces
            WHERE session=? AND workspace_id=? AND access='read'""", (session, workspace['id'])).fetchone()
        access = 'read' if restricted or 'read' in (policy.access, workspace['binding_access']) else 'write'
        return {**{key: workspace[key] for key in ('id', 'name', 'kind', 'location_id', 'root')},
                'status': 'bound', 'access': access, 'allow_external_paths': policy.allow_external}

    @classmethod
    def describe_task(cls, db, task, session):
        workspace = db.execute("""SELECT w.*,l.kind,l.device_id,b.access AS binding_access
            FROM task_workspaces b JOIN workspaces w ON w.id=b.workspace_id
            JOIN workspace_locations l ON l.id=w.location_id WHERE b.task=?""", (task,)).fetchone()
        return cls.describe_binding(db, dict(workspace), session) if workspace else {'status': 'unknown'}

    def _binding(self, row):
        return dict(self.get(row['workspace_id']), binding_access=row['access'])

    def binding_for_change(self, record, workspace, owner):
        if workspace is None:
            return None
        if record.get('run'):
            task = record.get('task_id') or ''
            rows = self.store.query("""SELECT workspace_id,access FROM run_workspace_bindings
                WHERE run=? AND task IN (?, '') ORDER BY CASE WHEN task=? THEN 0 ELSE 1 END LIMIT 1""",
                                    (record['run'], task, task))
            if rows and rows[0]['workspace_id'] == workspace['id']:
                return dict(workspace, binding_access=rows[0]['access'])
            return None
        # Older device receipts have no Run reference. Their published Workspace
        # and session-scoped journal still identify the original scope.
        return workspace if not self.access_for(workspace, owner).allow_external else None

    def current(self, session):
        self.store.require(session)
        rows=self.store.query('SELECT workspace_id,access FROM session_workspaces WHERE session=?',(session,))
        if rows:return self._binding(rows[0])
        if self.owner(session) is not None:
            raise PermissionError('当前账户会话尚未绑定工作空间')
        # Import v0.4 binding exactly, without moving any files or backups.
        tables=self.store.query("SELECT name FROM sqlite_master WHERE type='table' AND name='workspace_bindings'")
        legacy=self.store.query('SELECT root FROM workspace_bindings WHERE session=?',(session,)) if tables else []
        root=legacy[0]['root'] if legacy else os.getenv('ARTORIAS_WORKSPACE')
        if root:
            w=self.register('本地工作空间',root,_legacy=bool(legacy))
        else:
            # Private managed default; not offered as a general authorization root.
            root=str(self.data/'workspaces'/'default')
            with self.store.tx() as c:
                old=c.execute('SELECT id FROM workspaces WHERE location_id=? AND root=?',(self.device_id,root)).fetchone()
                wid=old[0] if old else uid()
                c.execute('INSERT OR IGNORE INTO workspaces(id,name,location_id,root) VALUES(?,?,?,?)',(wid,'默认本地空间',self.device_id,root))
                if not old:c.execute('INSERT INTO workspace_grants(id,location_id,root,access,scope_run) VALUES(?,?,?,?,?)',(uid(),self.device_id,root,'write',''))
            w=self.get(wid)
        with self.store.tx() as c:
            c.execute('INSERT OR IGNORE INTO session_workspaces(session,workspace_id) VALUES(?,?)',(session,w['id']))
            c.execute('CREATE TABLE IF NOT EXISTS workspace_bindings(session TEXT PRIMARY KEY, root TEXT NOT NULL)')
            c.execute('INSERT OR IGNORE INTO workspace_bindings(session,root) VALUES(?,?)',(session,root))
        return self._binding(self.store.query('SELECT workspace_id,access FROM session_workspaces WHERE session=?',(session,))[0])

    def select(self, session, wid, access=None):
        self.store.require(session);w=self.get(wid)
        owner = self.owner(session)
        maximum = self.access_for(w, owner).access
        if access not in (None, 'read', 'write'):
            raise ValueError('access 必须为 read 或 write')
        if access == 'write' and maximum == 'read':
            raise PermissionError('工作空间仅授权读取')
        # A device's live publication is checked on use. Only an explicit binding
        # restriction is persisted, so publish changes can take effect for existing sessions.
        binding_access = access or 'write'
        if self.store.query("SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'"):
            for task in self.store.query('SELECT id FROM tasks WHERE session=?',(session,)):
                self.task_binding(task['id'],session)
        previous=self.store.query('SELECT workspace_id FROM session_workspaces WHERE session=?',(session,))
        with self.store.tx() as c:
            c.execute('''INSERT INTO session_workspaces(session,workspace_id,access) VALUES(?,?,?)
                       ON CONFLICT(session) DO UPDATE SET workspace_id=excluded.workspace_id,access=excluded.access''',
                      (session,wid,binding_access))
        self.store.emit(session,None,'workspace.selected',{
            'previous_workspace_id':previous[0]['workspace_id'] if previous else None,
            'workspace_id':wid,'kind':w['kind']})
        return w
    def snapshot_run(self, run, session, task='', workspace=None):
        query = 'SELECT workspace_id,access FROM run_workspace_bindings WHERE run=? AND task=?'
        existing = self.store.query(query, (run, task))
        if existing:
            return self._binding(existing[0])
        workspace = workspace or self.current(session)
        with self.store.tx() as db:
            db.execute('INSERT OR IGNORE INTO run_workspace_bindings(run,task,workspace_id,access) VALUES(?,?,?,?)',
                       (run,task,workspace['id'],workspace.get('binding_access', 'write')))
        return self._binding(self.store.query(query, (run, task))[0])
    def authorized_task_binding(self, task, session, run=None):
        from artorias_runtime.tasks.access import require_execution_task, require_task

        with self.store.snapshot() as db:
            row = require_execution_task(db, session, run, task) if run else require_task(db, session, task)
        workspace = self.task_binding(task, row['session'])
        self.access_for(workspace, self.owner(session))
        return workspace

    def task_binding(self, task, session):
        query = 'SELECT workspace_id,access FROM task_workspaces WHERE task=?'
        rows=self.store.query(query,(task,))
        if rows:return self._binding(rows[0])
        # Legacy Task: use its Session's imported v0.4 root before switching Session.
        workspace=self.current(session)
        with self.store.tx() as c:
            c.execute('INSERT OR IGNORE INTO task_workspaces(task,workspace_id,access) VALUES(?,?,?)',
                      (task,workspace['id'],workspace['binding_access']))
        return self._binding(self.store.query(query,(task,))[0])
    def grant(self, root, access='write', run: str | None = ''):
        if access not in ('read','write'):raise ValueError('非法权限')
        raw=Path(root).expanduser()
        if not raw.is_absolute() or '..' in raw.parts:raise ValueError('授权必须使用绝对路径')
        root=str(raw.resolve());self._safe_root(root)
        with self.store.tx() as c:c.execute('INSERT INTO workspace_grants(id,location_id,root,access,scope_run) VALUES(?,?,?,?,?)',(uid(),self.device_id,root,access,run))
        return {'location_id':self.device_id,'root':root,'access':access,'scope_run':run}
    def authorize(self, location, target, action, run):
        grants=self.store.query("SELECT * FROM workspace_grants WHERE location_id=? AND (scope_run='' OR scope_run=?)",(location,run or ''))
        candidates=[]
        for grant in grants:
            if action=='write' and grant['access']!='write':continue
            base=Path(grant['root']);p=Path(target)
            if p==base or base in p.parents:candidates.append(grant)
        if not candidates:raise PermissionError('目标未授权；请使用 project_authorize 请求访问权限')
        return max(candidates,key=lambda g:len(Path(g['root']).parts))
