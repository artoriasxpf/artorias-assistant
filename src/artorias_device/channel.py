"""Outbound device worker for a user machine or a cloud VM."""
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

import httpx
from artorias_shared.device_channel import READ, WRITE, pack, unpack
from artorias_shared.execution.models import DirectoryAccessError
from artorias_shared.execution.workspace import WorkspaceJob
from artorias_shared.workspace import UnsupportedCapability, WorkspaceContext
from .configured_runner import build_runner
from .storage.journal import SQLiteWorkspaceJournal
from .workspace.connector import DeviceWorkspaceConnector


class Device:
    def __init__(self, config):
        self.config = config
        self.data = Path(config['data']).resolve()
        self.data.mkdir(parents=True,exist_ok=True)
        self.runner = build_runner(config)
        self.path = self.data/'runner.sqlite'
        journal = SQLiteWorkspaceJournal(self.path)
        self.connector = DeviceWorkspaceConnector(journal,runner_data=self.data)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS delivery_receipts (
                request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT, acknowledged INTEGER DEFAULT 0)""")

    def file_operation(self, payload):
        operation = payload['method']
        if operation not in READ | WRITE:
            raise UnsupportedCapability(operation)
        wid = payload['workspace_id']
        entry = self.config['workspaces'][wid]
        access = entry.get('access') if isinstance(entry,dict) else 'write'
        if access not in ('read','write') or (operation in WRITE and access != 'write'):
            raise PermissionError('此设备未授权修改工作空间')
        root = Path(entry['root'] if isinstance(entry,dict) else entry)
        if not root.is_absolute() or root.resolve()!=root or root.is_relative_to(self.data) or self.data.is_relative_to(root):
            raise ValueError('设备工作空间根目录无效')
        workspace = dict(id=wid,kind=self.config['kind'],location_id=self.config['location_id'],
                         root=str(root),blob_root=str(self.data/'blobs'),create_root=False)
        fs = self.connector.open(workspace, WorkspaceContext(**payload['context']))
        if operation == 'change_content':
            change_id, version = payload['args']
            record = fs.journal.committed(change_id,fs.session,str(fs.root))
            if not record or not version or version not in (record['before_hash'],record['after_hash']):
                raise PermissionError('该版本不属于本会话的变更')
            return pack(fs._blob(version))
        result = getattr(fs,operation)(*unpack(payload['args']), **unpack(payload['kwargs']))
        if operation in WRITE:
            change_id = result.get('change_id') if isinstance(result,dict) else result
            change = fs.journal.committed(change_id,fs.session,str(fs.root)) if isinstance(change_id,str) else None
            return {'result':pack(result),'before_hash':change['before_hash'] if change else None,
                    'after_hash':change['after_hash'] if change else None}
        return pack(result)

    async def execute(self, message):
        op, body = message['operation'], message['payload']
        if op == 'prepare':
            return await self.runner.prepare(WorkspaceJob.model_validate(body))
        if op == 'start':
            return await self.runner.start(body['execution_id'],body['plan_hash'])
        if op in ('status', 'wait_execution'):
            return await self.runner.status(body['execution_id'])
        if op == 'cancel':
            return await self.runner.cancel(body['execution_id'])
        if op == 'workspace':
            return await asyncio.to_thread(self.file_operation,body)
        raise ValueError('未知设备操作')

    async def receive(self, msg):
        key = msg['id']
        if msg['operation'] == 'wait_execution' and time.time() < msg['deadline']:
            # This operation is read-only. Let the mailbox retry while the
            # process is active without tying up the device's polling loop.
            try:
                status = await self.runner.status(msg['payload']['execution_id'])
            except (KeyError, ValueError):
                status = None
            if status and status['execution_status'] == 'running':
                return None
        digest = hashlib.sha256(json.dumps([msg['operation'],msg['payload']],sort_keys=True).encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            fresh = db.execute('INSERT OR IGNORE INTO delivery_receipts(request_id,digest) VALUES(?,?)',(key,digest))
            if not fresh.rowcount:
                prior,receipt = db.execute('SELECT digest,receipt FROM delivery_receipts WHERE request_id=?',(key,)).fetchone()
                if prior != digest:
                    raise ValueError('Request ID reused with different content')
                if receipt:
                    return json.loads(receipt)
        if not fresh.rowcount:
            result = {'status':409,'body':{'detail':'设备在执行期间中断，结果需核对'}}
        elif time.time() >= msg['deadline']:
            result = {'status':409,'body':{'detail':'指令已过期'}}
        else:
            try:
                result = {'status':200,'body':await self.execute(msg)}
            except DirectoryAccessError as exc:
                result = {'status':409,'body':{'detail':exc.details}}
            except KeyError as exc:
                detail = (f'execution_not_found: {exc.args[0]}'
                          if msg['operation'] in ('start', 'status', 'wait_execution', 'cancel')
                          else str(exc))
                result = {'status':409,'body':{'detail':detail}}
            except FileNotFoundError as exc:
                result = {'status':409,'body':{'detail':f'file_not_found: {exc}'}}
            except Exception as exc:
                result = {'status':403 if isinstance(exc,PermissionError) else 409,'body':{'detail':str(exc)[:1000]}}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE delivery_receipts SET receipt=? WHERE request_id=?',(json.dumps(result),key))
        return result

    async def sync(self, client):
        location = self.config['location_id']
        with closing(sqlite3.connect(self.path)) as db:
            pending = db.execute('SELECT request_id,receipt FROM delivery_receipts WHERE receipt IS NOT NULL AND acknowledged=0 LIMIT 1').fetchone()
        if pending:
            key,raw = pending
            response = await client.post(f'/devices/{location}/receipts/{key}', json=json.loads(raw))
            response.raise_for_status()
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE delivery_receipts SET acknowledged=1 WHERE request_id=?',(key,))
            return True
        caps = self.runner.capabilities()
        response = await client.get(f'/devices/{location}/next', params={
            'bash': 'bash' in caps['commands'], 'live': bool(caps['live_modes'])})
        response.raise_for_status()
        if msg := response.json():
            await self.receive(msg)
            return True
        return False


async def serve(config):
    url = config['gateway_url']
    endpoint = urlsplit(url)
    if endpoint.scheme!='https' and not (endpoint.scheme=='http' and endpoint.hostname in ('127.0.0.1','::1')):
        raise ValueError('设备连接需要 HTTPS 或本机回环地址')
    data = Path(config['data']).resolve()
    data.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(data/'channel-lock.sqlite', timeout=0)) as lock:
        lock.execute('BEGIN EXCLUSIVE')
        device = Device(config)
        with closing(sqlite3.connect(device.path)) as db, db:
            db.execute('UPDATE delivery_receipts SET receipt=? WHERE receipt IS NULL',
                       (json.dumps({'status':409,'body':{'detail':'设备中断，操作结果需核对'}}),))
        async with httpx.AsyncClient(base_url=url,trust_env=False,headers={
            'Authorization':'Bearer '+os.environ[config['token_env']]}) as client:
            delay = 1
            while True:
                try:
                    busy = await device.sync(client)
                    delay = 1
                    if not busy:
                        await asyncio.sleep(.5)
                except (httpx.TransportError,httpx.HTTPStatusError) as exc:
                    if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code<500:
                        raise
                    await asyncio.sleep(delay)
                    delay = min(15,2*delay)


def main():
    config = json.loads(Path(os.environ['ARTORIAS_RUNNER_CONFIG']).read_text())
    asyncio.run(serve(config))
