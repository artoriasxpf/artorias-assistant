"""Gateway transport and durable mailbox access for the workspace runner."""
import asyncio
import json
import os
from urllib.parse import urlsplit

import httpx

from artorias_shared.execution.models import DirectoryAccessError
from artorias_shared.execution.workspace import WorkspaceJob
from artorias_shared.ports.execution import WorkspaceRunnerPort, WorkspaceRunnerUpdatesPort
from .socket import GatewaySocket


class GatewayRunnerClient(WorkspaceRunnerPort, WorkspaceRunnerUpdatesPort):
    def __init__(self, url, token, *, transport=None, local_background=False):
        endpoint = urlsplit(url)
        if endpoint.scheme != 'https' and not (endpoint.scheme == 'http' and endpoint.hostname in ('127.0.0.1','::1')):
            raise ValueError('Runner 需要 HTTPS 或回环隧道')
        if not token:
            raise ValueError('Runner token 为空')
        self.mailbox = None
        self.location = None
        self.url = url.rstrip('/')
        self.headers = {'Authorization': 'Bearer ' + token}
        transport = transport or ('websocket' if '/routes/' in endpoint.path else 'http')
        if transport not in ('websocket', 'http'):
            raise ValueError('Unknown runner transport')
        if local_background and (transport != 'http' or endpoint.hostname not in ('127.0.0.1','::1')):
            raise ValueError('独立本地后台 Runner 仅允许回环 HTTP 地址')
        self.supports_local_background = bool(local_background)
        self.socket = GatewaySocket(self.url, self.headers) if transport == 'websocket' else None

    async def close(self):
        if self.socket is not None:
            await self.socket.close()

    def workspace_rpc(self, body, request_id=None):
        if self.socket is not None:
            result = self.socket.rpc_sync('workspace', body, request_id)
            return httpx.Response(result['status'], content=json.dumps(result['body']))
        headers = dict(self.headers)
        if request_id is not None:
            headers['X-Request-ID'] = request_id
        with httpx.Client(timeout=30, trust_env=False) as client:
            return client.post(self.url + '/workspace', headers=headers, json=body)

    def capabilities(self):
        if self.mailbox:
            return self.mailbox.capabilities(self.location)
        with httpx.Client(trust_env=False, timeout=2) as client:
            try:
                response = client.get(self.url + '/capabilities', headers=self.headers)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPError:
                return {'commands': [], 'live_modes': []}

    async def rpc(self, method, body):
        receipt = None
        if self.mailbox and method != 'cancel':
            from artorias_runtime.scheduler.device_wait import exchange
            receipt = exchange(self.mailbox, self.location, method, body)
        if receipt is None and self.socket is not None:
            receipt = await self.socket.rpc(method, body)
        if receipt is None:
            async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
                response = await client.post(self.url + '/' + method, headers=self.headers, json=body)
        else:
            response = httpx.Response(receipt['status'], json=receipt['body'])

        if response.is_error:
            if response.status_code == 403:
                raise PermissionError(response.text[:500])
            if response.status_code == 409:
                try:
                    detail = response.json().get('detail')
                except ValueError:
                    detail = None
                if isinstance(detail, str) and detail.startswith('execution_not_found: '):
                    raise KeyError(detail.removeprefix('execution_not_found: '))
                if isinstance(detail, str) and detail.startswith('execution_permission_denied: '):
                    raise PermissionError(detail.removeprefix('execution_permission_denied: '))
                if isinstance(detail, dict) and {'path', 'access', 'error_code', 'error'} <= detail.keys():
                    raise DirectoryAccessError(detail['path'], detail['access'], detail['error_code'], detail['error'])
            raise ValueError(f'Runner {method} 失败 ({response.status_code}): {response.text[:500]}')
        return response.json()

    async def cur(self, operation, body):
        # CUR owns its persistent delegation ID. Transport receipts can be retried
        # independently without resuming a main-agent tool checkpoint.
        async with httpx.AsyncClient(trust_env=False, timeout=25) as client:
            response = await client.post(self.url + '/' + operation, headers=self.headers, json=body)
            response.raise_for_status()
            return response.json()

    async def prepare(self, job: WorkspaceJob) -> dict:
        return await self.rpc('prepare', job.model_dump(exclude_unset=True))

    async def start(self, eid, plan_hash):
        return await self.rpc('start', dict(execution_id=eid, plan_hash=plan_hash))

    async def status(self, eid):
        return await self.rpc('status', dict(execution_id=eid))

    @property
    def deferred(self) -> bool:
        return self.mailbox is not None

    async def wait_for_update(self, eid: str) -> dict:
        if self.mailbox:
            from artorias_runtime.scheduler.device_wait import active
            if active.get():
                return await self.rpc('wait_execution', {'execution_id': eid})
        await asyncio.sleep(.3)
        return await self.status(eid)

    async def cancel(self, eid):
        return await self.rpc('cancel', dict(execution_id=eid))


def configured_runners() -> dict[tuple[str, str], GatewayRunnerClient]:
    config = os.getenv('ARTORIAS_RUNNER_ROUTES')
    if not config:
        return {}
    with open(config) as handle:
        entries = json.load(handle)
    return {(e['kind'], e['location_id']): GatewayRunnerClient(e['url'], os.environ[e['token_env']], transport=e.get('transport'), local_background=e.get('local_background', False)) for e in entries}


