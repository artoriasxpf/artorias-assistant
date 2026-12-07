"""Durable outbound device channel. Both peers authenticate for a single location."""
import asyncio
from contextlib import closing, contextmanager
import hmac
import json
import os
from pathlib import Path
from typing import Any, ContextManager, Protocol
import sqlite3
import time
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

OPERATIONS = {'prepare', 'start', 'cancel', 'status', 'workspace'}


class Receipt(BaseModel):
    status: int = Field(ge=200, le=599)
    body: object


class MailboxStore(Protocol):
    """Transaction provider shared by the mailbox and its deployment adapter."""
    def tx(self) -> ContextManager[Any]: ...


class Mailbox:
    def __init__(self, path, *, store: MailboxStore | None = None):
        self.path = path
        self.store = store
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS gateway_commands (
                location TEXT NOT NULL,id TEXT NOT NULL, operation TEXT NOT NULL,
                payload TEXT NOT NULL, deadline REAL NOT NULL, next_delivery REAL NOT NULL DEFAULT 0,
                receipt TEXT, PRIMARY KEY(location,id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS gateway_pending ON gateway_commands
                (location,next_delivery,deadline) WHERE receipt IS NULL""")
            db.execute("""CREATE TABLE IF NOT EXISTS gateway_devices (
                location TEXT PRIMARY KEY, last_seen REAL NOT NULL)""")

            db.execute("""CREATE TABLE IF NOT EXISTS gateway_capabilities (
                location TEXT PRIMARY KEY, bash INTEGER NOT NULL, live INTEGER NOT NULL)""")

    @contextmanager
    def transaction(self):
        if self.store is not None:
            with self.store.tx() as db:
                yield db
            return
        with closing(sqlite3.connect(self.path,timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            yield db

    def enqueue(self, location, key, operation, payload, deadline):
        raw = json.dumps(payload, sort_keys=True, separators=(',',':'))
        with self.transaction() as db:
            db.execute("""INSERT OR IGNORE INTO gateway_commands(location,id,operation,payload,deadline)
                VALUES(?,?,?,?,?)""", (location,key,operation,raw,deadline))
            prior = db.execute('SELECT operation,payload FROM gateway_commands WHERE location=? AND id=?',
                               (location,key)).fetchone()
            if prior['operation'] != operation or prior['payload'] != raw:
                raise HTTPException(409,'Request ID already has different parameters')
            db.execute("""UPDATE gateway_commands SET deadline=? WHERE location=? AND id=?
                AND receipt IS NULL AND next_delivery=0 AND deadline<?""",(deadline,location,key,time.time()))

    def deferred(self, location, key, operation, payload, *, run_id):
        # Keep the original deadline on graph replay, including after expiry.
        with self.transaction() as db:
            db.execute("""INSERT OR IGNORE INTO gateway_commands(location,id,operation,payload,deadline)
                VALUES(?,?,?,?,?)""",
                (location,key,operation,json.dumps(payload,sort_keys=True,separators=(',',':')),time.time()+86400))
            db.execute('INSERT OR IGNORE INTO device_dispatches(location,request_id,run_id) VALUES(?,?,?)',
                       (location,key,run_id))
            row = db.execute('SELECT receipt,deadline FROM gateway_commands WHERE location=? AND id=?',
                             (location,key)).fetchone()
        if row['receipt']:
            return json.loads(row['receipt'])
        if row['deadline'] <= time.time():
            return {'status':409,'body':{'detail':'设备等待已过期，请按请求 ID 核对','request_id':key}}

    def poll(self, location, bash=False, live=False):
        now = time.time()
        with self.transaction() as db:
            db.execute("""INSERT INTO gateway_devices(location,last_seen) VALUES(?,?)
                ON CONFLICT(location) DO UPDATE SET last_seen=excluded.last_seen""", (location,now))
            db.execute('INSERT INTO gateway_capabilities(location,bash,live) VALUES(?,?,?) '
                       'ON CONFLICT(location) DO UPDATE SET bash=excluded.bash,live=excluded.live',
                       (location,int(bash),int(live)))
            row = db.execute("""SELECT id,operation,payload,deadline FROM gateway_commands
                WHERE location=? AND receipt IS NULL AND deadline>? AND next_delivery<=?
                ORDER BY rowid LIMIT 1""",(location,now,now)).fetchone()
            if row:
                db.execute('UPDATE gateway_commands SET next_delivery=? WHERE location=? AND id=?',
                           (now+5,location,row['id']))
                return dict(dict(row),payload=json.loads(row['payload']))

    def capabilities(self, location):
        # Advertise the last reported capabilities. A disconnected device may
        # still accept queued jobs once it reconnects.
        with self.transaction() as db:
            row = db.execute('SELECT bash,live FROM gateway_capabilities WHERE location=?',
                             (location,)).fetchone()
        return {'commands': ['bash'] if row and row[0] else [],
                'live_modes': ['workspace_ro', 'workspace_rw'] if row and row[1] else []}

    def result(self, location, key):
        with self.transaction() as db:
            row = db.execute('SELECT receipt FROM gateway_commands WHERE location=? AND id=?',
                             (location,key)).fetchone()
        if not row:
            raise HTTPException(404)
        return json.loads(row[0]) if row[0] else None

    def confirm(self, location, key, receipt):
        raw = json.dumps(receipt.model_dump(),sort_keys=True)
        with self.transaction() as db:
            updated = db.execute("""UPDATE gateway_commands SET receipt=? WHERE location=? AND id=?
                         AND (receipt IS NULL OR receipt=?)""", (raw,location,key,raw))
            if not updated.rowcount:
                raise HTTPException(409,'Unknown or conflicting receipt')


def gateway_app(mailbox, credentials, *, timeout=20):
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    def authorize(location, role, request):
        token = credentials.get(location, {}).get(role)
        if not token or not hmac.compare_digest(request.headers.get('authorization','').encode(),
                                                ('Bearer '+token).encode()):
            raise HTTPException(401)

    @app.post('/routes/{location}/{operation}')
    async def dispatch(location: str, operation: str, request: Request, payload: dict,
                       x_request_id: UUID | None = Header(None)):
        authorize(location,'runtime',request)
        if operation not in OPERATIONS:
            raise HTTPException(404)
        key = str(x_request_id or uuid4())
        deadline = time.time()+timeout
        mailbox.enqueue(location,key,operation,payload,deadline)
        while time.time()<deadline:
            result = mailbox.result(location,key)
            if result is not None:
                return JSONResponse(result['body'],result['status'],headers={'X-Request-ID':key})
            await asyncio.sleep(.1)
        raise HTTPException(504,{'request_id':key,'message':'Device receipt pending; outcome unconfirmed'})

    @app.get('/routes/{location}/receipts/{key}')
    def result(location: str,key: UUID,request: Request):
        authorize(location,'runtime',request)
        return mailbox.result(location,str(key))

    @app.get('/routes/{location}/presence')
    def presence(location: str,request: Request):
        authorize(location,'runtime',request)
        with mailbox.transaction() as db:
            row = db.execute('SELECT last_seen FROM gateway_devices WHERE location=?',(location,)).fetchone()
        seen = row[0] if row else None
        return {'location_id':location,'last_seen':seen,'online':seen is not None and time.time()-seen<15}

    @app.get('/routes/{location}/capabilities')
    def capabilities(location: str, request: Request):
        authorize(location,'runtime',request)
        return mailbox.capabilities(location)

    @app.get('/devices/{location}/next')
    def poll(location: str,request: Request, bash: bool=False, live: bool=False):
        authorize(location,'device',request)
        return mailbox.poll(location,bash,live)

    @app.post('/devices/{location}/receipts/{key}')
    def confirm(location: str,key: UUID,receipt: Receipt,request: Request):
        authorize(location,'device',request)
        mailbox.confirm(location,str(key),receipt)
        return {'accepted':True}
    return app


def create_app(*, store: MailboxStore | None = None):
    with open(os.environ['ARTORIAS_GATEWAY_ROUTES']) as handle:
        routes = json.load(handle)
    credentials = {route['location_id']:{role:os.environ[route[role+'_token_env']]
                    for role in ('runtime','device')} for route in routes}
    tokens = [v for pair in credentials.values() for v in pair.values()]
    if not tokens or len(credentials)!=len(routes) or min(map(len,tokens))<32 or len(set(tokens))!=len(tokens):
        raise ValueError('Gateway requires unique locations and distinct credentials of at least 32 characters')
    path = Path(os.environ.get('ARTORIAS_DATA','data'))/'app.sqlite'
    path.parent.mkdir(parents=True, exist_ok=True)
    if store is None and os.getenv('ARTORIAS_POSTGRES_DSN'):
        raise ValueError('Launch PostgreSQL Gateway with artorias_cloud_app.gateway:create_app')
    return gateway_app(Mailbox(path, store=store), credentials)
