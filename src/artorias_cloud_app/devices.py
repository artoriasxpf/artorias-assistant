"""Account-owned device registration and device-authenticated workspace publication."""
import hashlib
import hmac
import secrets
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from artorias_shared.ids import uid


class DeviceRegistration(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)


class WorkspaceRegistration(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    access: Literal['read', 'write']


class LinkRequest(BaseModel):
    challenge: str = Field(pattern=r'^[a-f0-9]{64}$')


class LinkExchange(DeviceRegistration):
    ticket: str = Field(min_length=32, max_length=128)
    verifier: str = Field(min_length=32, max_length=128)
    previous_device: str | None = None
    previous_token: str | None = Field(default=None, repr=False)


class DeviceDirectory:
    def __init__(self, store):
        self.store = store
        with store.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS cloud_devices(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
                credential_hash TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS cloud_device_links(
                ticket_hash TEXT PRIMARY KEY, owner TEXT NOT NULL, challenge TEXT NOT NULL,
                expires INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS cloud_device_workspaces(
                workspace_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, access TEXT NOT NULL
            )""")

    @staticmethod
    def _register(db, owner, name):
        location = uid()
        token = secrets.token_urlsafe(32)
        db.execute('INSERT INTO cloud_devices(id,owner,name,credential_hash) VALUES(?,?,?,?)',
                   (location, owner, name, hashlib.sha256(token.encode()).hexdigest()))
        db.execute("INSERT INTO workspace_locations(id,kind,root,blob_root) VALUES(?,'device_fs','/','')",
                   (location,))
        db.execute('INSERT INTO device_location_owners(location,principal) VALUES(?,?)', (location, owner))
        return {'device_id': location, 'location_id': location, 'name': name, 'device_token': token}

    def register(self, owner, name):
        with self.store.tx() as db:
            return self._register(db, owner, name)

    def issue_link(self, owner, challenge):
        ticket = secrets.token_urlsafe(32)
        with self.store.tx() as db:
            db.execute('DELETE FROM cloud_device_links WHERE expires<=?', (int(time.time()),))
            db.execute('INSERT INTO cloud_device_links(ticket_hash,owner,challenge,expires) VALUES(?,?,?,?)',
                       (hashlib.sha256(ticket.encode()).hexdigest(), owner, challenge, int(time.time()) + 300))
        return ticket

    def exchange_link(self, form):
        ticket_hash = hashlib.sha256(form.ticket.encode()).hexdigest()
        challenge = hashlib.sha256(form.verifier.encode()).hexdigest()
        with self.store.tx() as db:
            row = db.execute("""DELETE FROM cloud_device_links
                WHERE ticket_hash=? AND challenge=? AND expires>?
                RETURNING owner""", (ticket_hash, challenge, int(time.time()))).fetchone()
            if row is None:
                raise HTTPException(401, '设备连接授权无效或已过期')
            user = db.execute('SELECT id,username FROM users WHERE id=?', (row['owner'],)).fetchone()
            if user is None:
                raise HTTPException(401, '云端账号不可用')
            previous = db.execute('SELECT id,name,credential_hash FROM cloud_devices WHERE id=? AND owner=?',
                                  (form.previous_device, user['id'])).fetchone()
            if previous and form.previous_token and hmac.compare_digest(
                previous['credential_hash'], hashlib.sha256(form.previous_token.encode()).hexdigest(),
            ):
                device = {'location_id': previous['id'], 'name': previous['name'],
                          'device_token': form.previous_token}
            else:
                device = self._register(db, user['id'], form.name)
            return {**device, 'user': dict(user)}

    def exists(self, location):
        return bool(self.store.query('SELECT 1 FROM cloud_devices WHERE id=?', (location,)))

    def authenticate(self, location, authorization):
        scheme, _, token = authorization.partition(' ')
        if scheme.lower() != 'bearer' or not token:
            return False
        rows = self.store.query('SELECT credential_hash FROM cloud_devices WHERE id=?', (location,))
        return bool(rows) and hmac.compare_digest(
            rows[0]['credential_hash'], hashlib.sha256(token.encode()).hexdigest(),
        )

    def publish_workspace(self, location, workspace_id, form):
        with self.store.tx() as db:
            db.execute("""INSERT OR IGNORE INTO workspaces(id,location_id,name,root) VALUES(?,?,?,?)""",
                       (workspace_id, location, form.name, workspace_id))
            binding = db.execute('SELECT location_id,root FROM workspaces WHERE id=?', (workspace_id,)).fetchone()
            if binding[0] != location or binding[1] != workspace_id:
                raise HTTPException(409, 'Workspace ID 已被使用')
            db.execute('UPDATE workspaces SET name=? WHERE id=?', (form.name, workspace_id))
            db.execute("""INSERT INTO cloud_device_workspaces(workspace_id,device_id,access) VALUES(?,?,?)
                ON CONFLICT(workspace_id) DO UPDATE SET access=excluded.access""",
                (workspace_id, location, form.access))
        return {'id': workspace_id, 'location_id': location, 'name': form.name, 'access': form.access}

    def router(self, identities):
        router = APIRouter(prefix='/api/devices')

        def require_owner(authorization):
            owner = identities.identify(authorization)
            if owner is None or not identities.is_registered(owner):
                raise HTTPException(401, '请登录云端账户')
            return owner

        @router.post('', status_code=201)
        def register(form: DeviceRegistration, response: Response, authorization: str = Header(default='')):
            response.headers['Cache-Control'] = 'no-store'
            return self.register(require_owner(authorization), form.name)

        @router.post('/link')
        def issue(form: LinkRequest, response: Response, authorization: str = Header(default='')):
            response.headers['Cache-Control'] = 'no-store'
            return {'ticket': self.issue_link(require_owner(authorization), form.challenge)}

        @router.post('/link/exchange')
        def exchange(form: LinkExchange, response: Response):
            response.headers['Cache-Control'] = 'no-store'
            return self.exchange_link(form)

        @router.get('')
        def devices(authorization: str = Header(default='')):
            owner = require_owner(authorization)
            rows = self.store.query('SELECT id AS device_id,name FROM cloud_devices WHERE owner=? ORDER BY name,id',
                                    (owner,))
            workspaces = self.store.query("""SELECT w.id,w.name,ww.access,ww.device_id FROM cloud_device_workspaces ww
                JOIN workspaces w ON w.id=ww.workspace_id JOIN cloud_devices d ON d.id=ww.device_id
                WHERE d.owner=? ORDER BY w.name,w.id""", (owner,)) if rows else []
            by_device = {row['device_id']: [] for row in rows}
            for workspace in workspaces:
                by_device[workspace.pop('device_id')].append(workspace)
            seen = {}
            if rows and self.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gateway_devices'"):
                seen = {row['location']: row['last_seen'] for row in self.store.query("""SELECT g.location,g.last_seen
                    FROM gateway_devices g JOIN cloud_devices d ON d.id=g.location WHERE d.owner=?""", (owner,))}
            cutoff = time.time() - 15
            return [{**row, 'online': seen.get(row['device_id'], 0) > cutoff, 'workspaces': by_device[row['device_id']]}
                    for row in rows]

        @router.put('/{location}/workspaces/{workspace_id}')
        def publish(location: UUID, workspace_id: UUID, form: WorkspaceRegistration,
                    authorization: str = Header(default='')):
            if not self.authenticate(location.hex, authorization):
                raise HTTPException(401, '设备凭证不匹配')
            return self.publish_workspace(location.hex, workspace_id.hex, form)

        return router
