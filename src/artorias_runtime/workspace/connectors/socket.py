"""Multiplex asynchronous Gateway RPC and provide a synchronous file bridge."""
import asyncio
import json
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as connect_sync

from artorias_shared.device_channel import MAX_FRAME_BYTES, websocket_url


class GatewaySocket:
    def __init__(self, base_url, headers):
        self.url = websocket_url(base_url + '/ws')
        self.options = dict(additional_headers=headers, proxy=None,
                            max_size=MAX_FRAME_BYTES, open_timeout=5, close_timeout=2)
        self.connection = None
        self.reader = None
        self.connect_lock = asyncio.Lock()
        self.pending = {}

    @staticmethod
    def frame(key, operation, body):
        return json.dumps({'type': 'request', 'id': key, 'operation': operation, 'payload': body},
                          ensure_ascii=False)

    async def _read(self, connection):
        try:
            async for raw in connection:
                frame = json.loads(raw)
                future = self.pending.get(frame['id'])
                if future and not future.done():
                    future.set_result(frame)
        except (WebSocketException, OSError, ValueError, TypeError, KeyError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(httpx.ReadError('Gateway WebSocket closed before receipt'))
            await connection.close()

    async def rpc(self, operation, body, key=None):
        key = key or str(uuid4())
        async with self.connect_lock:
            if self.reader is None or self.reader.done():
                try:
                    self.connection = await connect(self.url, **self.options)
                except (WebSocketException, OSError, TimeoutError) as exc:
                    raise httpx.ConnectError('Gateway WebSocket connection failed') from exc
                self.reader = asyncio.create_task(self._read(self.connection))
            connection = self.connection
            future = asyncio.get_running_loop().create_future()
            if key in self.pending:
                raise ValueError('Duplicate active Gateway request ID')
            self.pending[key] = future
        try:
            async with asyncio.timeout(30):
                await connection.send(self.frame(key, operation, body))
                return await future
        except TimeoutError as exc:
            raise httpx.ReadTimeout('Gateway receipt deadline exceeded') from exc
        except (WebSocketException, OSError) as exc:
            raise httpx.ReadError('Gateway WebSocket failed before receipt') from exc
        finally:
            self.pending.pop(key, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def close(self):
        if self.connection is not None:
            await self.connection.close()
        if self.reader is not None:
            await self.reader

    def rpc_sync(self, operation, body, key=None):
        key = key or str(uuid4())
        try:
            with connect_sync(self.url, **self.options) as connection:
                connection.send(self.frame(key, operation, body))
                frame = json.loads(connection.recv(timeout=30))
                if frame.get('id') != key:
                    raise ValueError('Gateway response ID mismatch')
                return frame
        except (WebSocketException, OSError, ValueError) as exc:
            raise httpx.ReadError('Gateway WebSocket failed before receipt') from exc
