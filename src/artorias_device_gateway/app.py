"""Durable outbound device channel. Both peers authenticate for a single location."""
import asyncio
from contextlib import closing, contextmanager, suppress
import hmac
import json
import os
from pathlib import Path
from typing import Any, ContextManager, Protocol
import sqlite3
import time
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from artorias_shared.schema import rename_table
from artorias_shared.device_channel import CUR_OPERATIONS

OPERATIONS = {'prepare', 'start', 'cancel', 'status', 'workspace'} | CUR_OPERATIONS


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
        if store is not None:
            store.device_mailbox = self
        with self.transaction() as db:
            rename_table(db, 'gateway_devices', 'device_presence')
            rename_table(db, 'gateway_capabilities', 'device_capabilities')
            db.execute("""CREATE TABLE IF NOT EXISTS gateway_commands (
                location TEXT NOT NULL,id TEXT NOT NULL, operation TEXT NOT NULL,
                payload TEXT NOT NULL, deadline REAL NOT NULL, next_delivery REAL NOT NULL DEFAULT 0,
                receipt TEXT, PRIMARY KEY(location,id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS gateway_pending ON gateway_commands
                (location,next_delivery,deadline) WHERE receipt IS NULL""")
            db.execute("""CREATE TABLE IF NOT EXISTS device_presence (
                location TEXT PRIMARY KEY, last_seen REAL NOT NULL)""")

            db.execute("""CREATE TABLE IF NOT EXISTS device_capabilities (
                location TEXT PRIMARY KEY, bash INTEGER NOT NULL, live INTEGER NOT NULL)""")
            columns = {row[1] for row in db.execute('PRAGMA table_info(device_capabilities)')}
            if 'cur_browser' not in columns:
                db.execute('ALTER TABLE device_capabilities ADD COLUMN cur_browser INTEGER NOT NULL DEFAULT 0')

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

    def presence(self, location, bash, live, cur_browser=False):
        with self.transaction() as db:
            db.execute("""INSERT INTO device_presence(location,last_seen) VALUES(?,?)
                ON CONFLICT(location) DO UPDATE SET last_seen=excluded.last_seen""", (location,time.time()))
            db.execute('INSERT INTO device_capabilities(location,bash,live,cur_browser) VALUES(?,?,?,?) '
                       'ON CONFLICT(location) DO UPDATE SET bash=excluded.bash,live=excluded.live,cur_browser=excluded.cur_browser',
                       (location,int(bash),int(live),int(cur_browser)))

    def poll(self, location, bash=False, live=False, cur_browser=False):
        self.presence(location, bash, live, cur_browser)
        return self.claim(location)

    def claim(self, location, in_flight=(), *, allow_wait=True):
        now = time.time()
        excluded = (' AND id NOT IN (' + ','.join('?' for _ in in_flight) + ')') if in_flight else ''
        waits = '' if allow_wait else " AND operation!='wait_execution'"
        with self.transaction() as db:
            row = db.execute("""SELECT id,operation,payload,deadline FROM gateway_commands
                WHERE location=? AND receipt IS NULL AND deadline>? AND next_delivery<=?"""
                + excluded + waits + ' ORDER BY rowid LIMIT 1', (location,now,now,*in_flight)).fetchone()
            if row:
                changed = db.execute("""UPDATE gateway_commands SET next_delivery=?
                    WHERE location=? AND id=? AND receipt IS NULL AND deadline>? AND next_delivery<=?""",
                    (now+5,location,row['id'],now,now))
                if changed.rowcount:
                    return dict(dict(row),payload=json.loads(row['payload']))

    def capabilities(self, location):
        # Advertise the last reported capabilities. A disconnected device may
        # still accept queued jobs once it reconnects.
        with self.transaction() as db:
            row = db.execute('SELECT bash,live,cur_browser FROM device_capabilities WHERE location=?',
                             (location,)).fetchone()
        capabilities = {'commands': ['bash'] if row and row[0] else [],
                        'live_modes': ['workspace_ro', 'workspace_rw'] if row and row[1] else []}
        if row and row[2]:
            capabilities['cur_surfaces'] = ['browser']
        return capabilities

    def result(self, location, key):
        with self.transaction() as db:
            row = db.execute('SELECT receipt FROM gateway_commands WHERE location=? AND id=?',
                             (location,key)).fetchone()
        if not row:
            raise HTTPException(404)
        return json.loads(row[0]) if row[0] else None

    @staticmethod
    def ready(db, requests):
        ready = set()
        for offset in range(0, len(requests), 100):
            batch = requests[offset:offset+100]
            pairs = ','.join('(?,?)' for _ in batch)
            args = tuple(value for pair in batch for value in pair)
            rows = db.execute(f"""SELECT location,id FROM gateway_commands
                WHERE (location,id) IN ({pairs}) AND (receipt IS NOT NULL OR deadline<=unixepoch())""", args)
            ready.update((row[0], row[1]) for row in rows)
        return ready

    @staticmethod
    def cancel_unsent(db, requests):
        # Commands already delivered may have acted and still need reconciliation.
        db.executemany("""UPDATE gateway_commands SET deadline=0
            WHERE location=? AND id=? AND next_delivery=0 AND receipt IS NULL""", requests)

    def confirm(self, location, key, receipt):
        raw = json.dumps(receipt.model_dump(),sort_keys=True)
        with self.transaction() as db:
            updated = db.execute("""UPDATE gateway_commands SET receipt=? WHERE location=? AND id=?
                         AND (receipt IS NULL OR receipt=?)""", (raw,location,key,raw))
            if not updated.rowcount:
                raise HTTPException(409,'Unknown or conflicting receipt')


def gateway_app(mailbox, credentials, *, timeout=20, authenticate_registered=None):
    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    devices: dict[str, asyncio.Event] = {}
    requests: dict[tuple[str, str], set[asyncio.Event]] = {}

    def signal(location, key=None):
        if location in devices:
            devices[location].set()
        for waiter in requests.get((location, key), ()):
            waiter.set()

    def authenticated(location, role, request):
        token = credentials.get(location, {}).get(role)
        header = request.headers.get('authorization', '')
        if token:
            return hmac.compare_digest(header.encode(), ('Bearer ' + token).encode())
        return authenticate_registered is not None and authenticate_registered(location, role, header)

    def authorize(location, role, request):
        if not authenticated(location, role, request):
            raise HTTPException(401)

    async def dispatch_command(location, operation, key, payload, *, allow_wait=False):
        if operation not in OPERATIONS and not (allow_wait and operation == 'wait_execution'):
            raise HTTPException(404)
        deadline = time.time() + timeout
        event = asyncio.Event()
        waiters = requests.setdefault((location, key), set())
        waiters.add(event)
        try:
            await asyncio.to_thread(mailbox.enqueue, location, key, operation, payload, deadline)
            signal(location)
            while True:
                event.clear()
                if result := await asyncio.to_thread(mailbox.result, location, key):
                    return result
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise HTTPException(504, {'request_id': key, 'message': 'Device receipt pending; outcome unconfirmed'})
                try:
                    # Reconcile receipts written via another Gateway process.
                    await asyncio.wait_for(event.wait(), min(remaining, 1))
                except TimeoutError:
                    pass
        finally:
            waiters.remove(event)
            if not waiters:
                requests.pop((location, key), None)

    @app.websocket('/routes/{location}/ws')
    async def runtime_socket(socket: WebSocket, location: str):
        if not authenticated(location, 'runtime', socket):
            await socket.close(code=1008)
            return
        await socket.accept()
        jobs = set()
        sending = asyncio.Lock()

        async def reply(key, operation, payload):
            try:
                result = await dispatch_command(location, operation, key, payload, allow_wait=True)
            except HTTPException as exc:
                result = {'status': exc.status_code, 'body': {'detail': exc.detail}}
            async with sending:
                await socket.send_json({'type': 'response', 'id': key, **result})

        try:
            while True:
                frame = await socket.receive_json()
                key = str(UUID(frame['id']))
                if (frame['type'] != 'request' or not isinstance(frame['operation'], str)
                        or not isinstance(frame['payload'], dict)):
                    raise ValueError('Invalid runtime frame')
                if len(jobs) >= 32:
                    async with sending:
                        await socket.send_json({'type': 'response', 'id': key, 'status': 429,
                                                'body': {'detail': 'Too many concurrent requests'}})
                    continue
                task = asyncio.create_task(reply(key, frame['operation'], frame['payload']))
                jobs.add(task)
                task.add_done_callback(jobs.discard)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except (KeyError, TypeError, ValueError):
            await socket.close(code=1008)
        finally:
            for job in jobs:
                job.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.gather(*jobs, return_exceptions=True)

    @app.websocket('/devices/{location}/ws')
    async def device_socket(socket: WebSocket, location: str):
        if not authenticated(location, 'device', socket):
            await socket.close(code=1008)
            return
        if location in devices:
            # The previous connection may still be timing out after a network break.
            await socket.accept()
            await socket.close(code=1013)
            return
        wake = devices[location] = asyncio.Event()
        sending = asyncio.Lock()
        in_flight = {}

        async def send_commands():
            while True:
                wake.clear()
                while len(in_flight) < 32:
                    waiting = sum(op == 'wait_execution' for op in in_flight.values())
                    command = await asyncio.to_thread(mailbox.claim, location, tuple(in_flight),
                                                      allow_wait=waiting < 16)
                    if not command:
                        break
                    in_flight[command['id']] = command['operation']
                    async with sending:
                        await socket.send_json({'type': 'command', **command})
                try:
                    # Runtime replicas can insert deferred commands directly in the shared DB.
                    await asyncio.wait_for(wake.wait(), 1)
                except TimeoutError:
                    pass

        async def receive_frames():
            hello = await asyncio.wait_for(socket.receive_json(), 10)
            if hello['type'] != 'hello':
                raise ValueError('Expected device hello')
            bash, live = hello.get('bash') is True, hello.get('live') is True
            await asyncio.to_thread(mailbox.presence, location, bash, live, hello.get('cur_browser') is True)

            async def receive_receipts():
                while True:
                    frame = await asyncio.wait_for(socket.receive_json(), 25)
                    if frame['type'] == 'heartbeat':
                        await asyncio.to_thread(mailbox.presence, location, bash, live, hello.get('cur_browser') is True)
                        continue
                    if frame['type'] != 'receipt':
                        raise ValueError('Invalid device frame')
                    key = str(UUID(frame['id']))
                    receipt = Receipt.model_validate(frame['receipt'])
                    await asyncio.to_thread(mailbox.confirm, location, key, receipt)
                    in_flight.pop(key, None)
                    signal(location, key)
                    async with sending:
                        await socket.send_json({'type': 'ack', 'id': key})

            tasks = [asyncio.create_task(coro()) for coro in (send_commands, receive_receipts)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        try:
            await socket.accept()
            await receive_frames()
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except (KeyError, TypeError, ValueError, TimeoutError, ValidationError, HTTPException):
            await socket.close(code=1008)
        finally:
            devices.pop(location, None)

    @app.post('/routes/{location}/{operation}')
    async def dispatch(location: str, operation: str, request: Request, payload: dict,
                       x_request_id: UUID | None = Header(None)):
        authorize(location,'runtime',request)
        key = str(x_request_id or uuid4())
        result = await dispatch_command(location, operation, key, payload)
        return JSONResponse(result['body'], result['status'], headers={'X-Request-ID': key})

    @app.get('/routes/{location}/receipts/{key}')
    def result(location: str,key: UUID,request: Request):
        authorize(location,'runtime',request)
        return mailbox.result(location,str(key))

    @app.get('/routes/{location}/presence')
    def presence(location: str,request: Request):
        authorize(location,'runtime',request)
        with mailbox.transaction() as db:
            row = db.execute('SELECT last_seen FROM device_presence WHERE location=?',(location,)).fetchone()
        seen = row[0] if row else None
        return {'location_id':location,'last_seen':seen,'online':seen is not None and time.time()-seen<15}

    @app.get('/routes/{location}/capabilities')
    def capabilities(location: str, request: Request):
        authorize(location,'runtime',request)
        return mailbox.capabilities(location)

    @app.get('/devices/{location}/next')
    def poll(location: str, request: Request, bash: bool=False, live: bool=False, cur_browser: bool=False):
        authorize(location,'device',request)
        return mailbox.poll(location,bash,live,cur_browser)

    @app.post('/devices/{location}/receipts/{key}')
    async def confirm(location: str,key: UUID,receipt: Receipt,request: Request):
        authorize(location,'device',request)
        await asyncio.to_thread(mailbox.confirm, location, str(key), receipt)
        signal(location, str(key))
        return {'accepted':True}
    return app


def create_app(*, store: MailboxStore | None = None, authenticate_registered=None):
    routes = []
    if path := os.getenv('ARTORIAS_GATEWAY_ROUTES'):
        with open(path) as handle:
            routes = json.load(handle)
    credentials = {route['location_id']:{role:os.environ[route[role+'_token_env']]
                    for role in ('runtime','device')} for route in routes}
    tokens = [v for pair in credentials.values() for v in pair.values()]
    if ((not tokens and authenticate_registered is None) or len(credentials) != len(routes)
            or any(len(token) < 32 for token in tokens) or len(set(tokens)) != len(tokens)):
        raise ValueError('Gateway requires unique locations and distinct credentials of at least 32 characters')
    path = Path(os.environ.get('ARTORIAS_DATA','data'))/'app.sqlite'
    path.parent.mkdir(parents=True, exist_ok=True)
    if store is None and os.getenv('ARTORIAS_POSTGRES_DSN'):
        raise ValueError('Launch PostgreSQL Gateway with artorias_cloud_app.gateway:create_app')
    return gateway_app(Mailbox(path, store=store), credentials, authenticate_registered=authenticate_registered)
