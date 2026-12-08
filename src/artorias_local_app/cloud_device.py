"""Local UI bridge to Cloud account pairing and the outbound Device Agent."""
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import socket
from time import monotonic
from typing import Literal
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
import httpx

from artorias_device import channel, enrollment
from artorias_shared.workspace import ConnectorUnavailable

logger = logging.getLogger(__name__)


class LinkStart(BaseModel):
    api_url: str = Field(max_length=2048)
    gateway_url: str = Field(max_length=2048)


class LinkComplete(BaseModel):
    state: str = Field(min_length=20, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')
    ticket: str = Field(min_length=32, max_length=128)


class DirectoryGrant(BaseModel):
    access: Literal['read', 'write'] = 'read'
    root: str | None = Field(default=None, max_length=4096)


class CloudDevice:
    def __init__(self, data, pick_folder=None):
        self.data = data / 'cloud-device'
        self.active = self.data / 'active.json'
        self.pick_folder = pick_folder
        self.lock = asyncio.Lock()
        self.pending = None
        self.profile_path = None
        self.config = None
        self.worker = None
        self.connected = False
        self.restore_error = None

    def restore(self):
        if not self.active.exists():
            return
        try:
            identifier = json.loads(self.active.read_text())['location_id']
            if len(identifier) != 32 or any(ch not in '0123456789abcdef' for ch in identifier):
                raise ValueError('本机保存的设备 ID 无效')
            path = self.data / 'profiles' / (identifier + '.json')
            config = json.loads(path.read_text())
            if config['location_id'] != identifier or not isinstance(config['workspaces'], dict):
                raise ValueError('本机设备配置无效')
        except (OSError, KeyError, TypeError, ValueError):
            logger.warning('Could not restore the local cloud device')
            self.restore_error = '无法读取已保存的设备配置，请重新连接云端账户'
            return
        self.profile_path = path
        self.config = config
        if config.get('autostart', False):
            self.start()

    def start(self):
        if self.config is None:
            raise ValueError('请先登录并连接此设备')
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(channel.serve(self.config, on_connection=self.connection_changed))

    def connection_changed(self, connected):
        self.connected = connected

    async def close(self):
        if self.worker is not None:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        self.connected = False

    def status(self):
        config = self.config or {}
        problem = self.restore_error
        if self.worker and self.worker.done() and not self.worker.cancelled() and self.worker.exception():
            problem = '设备连接已停止，请检查 Gateway 地址或重新连接'
        return {
            'user': config.get('user'),
            'location_id': config.get('location_id'),
            'api_url': config.get('api_url') or os.getenv('ARTORIAS_LOCAL_CLOUD_URL', 'http://127.0.0.1:18765'),
            'gateway_url': config.get('gateway_url') or os.getenv('ARTORIAS_LOCAL_GATEWAY_URL', 'http://127.0.0.1:18769'),
            'running': self.worker is not None and not self.worker.done(),
            'online': self.connected,
            'error': problem,
            'native_picker': self.pick_folder is not None,
            'workspaces': [{'id': key, 'name': row['name'], 'root': row['root'], 'access': row['access'],
                            'published': row.get('published', True)}
                           for key, row in config.get('workspaces', {}).items()],
        }

    def begin(self, form, local_origin):
        api_url = enrollment.service_url(form.api_url.strip())
        gateway_url = enrollment.service_url(form.gateway_url.strip())
        if urlsplit(api_url).path:
            raise ValueError('云端网页地址请填写服务首页')
        verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.pending = (api_url, gateway_url, verifier, state, monotonic() + 600)
        query = urlencode({
            'device_link_challenge': hashlib.sha256(verifier.encode()).hexdigest(),
            'device_link_state': state,
            'device_link_origin': local_origin,
        })
        return {'url': api_url + '/?' + query, 'state': state}

    async def complete(self, form):
        async with self.lock:
            pending = self.pending
            if pending is None or pending[4] <= monotonic() or not secrets.compare_digest(pending[3], form.state):
                raise ValueError('本次连接请求已过期，请重新打开云端登录')
            api_url, gateway_url, verifier, _, _ = pending
            current = self.config or {}
            payload = {'ticket': form.ticket, 'verifier': verifier, 'name': socket.gethostname()[:100]}
            if current.get('api_url') == api_url:
                payload.update(previous_device=current['location_id'], previous_token=current['device_token'])
            try:
                async with httpx.AsyncClient(base_url=api_url, timeout=15, trust_env=False) as client:
                    response = await client.post('/api/devices/link/exchange', json=payload)
                    response.raise_for_status()
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 401:
                    raise ValueError('云端连接授权已过期，请重新登录并确认') from error
                raise ConnectorUnavailable('云端设备注册失败') from error
            except httpx.RequestError as error:
                raise ConnectorUnavailable('无法连接云端注册服务') from error
            remote = response.json()
            location = remote['location_id']
            if len(location) != 32 or any(ch not in '0123456789abcdef' for ch in location):
                raise ConnectorUnavailable('云端返回了无效的设备 ID')
            keep_running = (current.get('location_id') == location and current.get('gateway_url') == gateway_url
                            and self.worker is not None and not self.worker.done())
            if not keep_running:
                await self.close()
            self.profile_path = self.data / 'profiles' / (location + '.json')
            profile = dict(
                api_url=api_url, gateway_url=gateway_url, location_id=location,
                kind='device_fs', device_token=remote['device_token'], user=remote['user'],
                data=str(self.data / 'state' / location), autostart=True,
                workspaces=current.get('workspaces', {}) if current.get('location_id') == location else {},
            )
            if keep_running:
                self.config.update(profile)
            else:
                self.config = profile
            enrollment.save_config(self.profile_path, self.config)
            enrollment.save_config(self.active, {'location_id': location})
            self.pending = None
            self.restore_error = None
            self.start()
            return self.status()

    async def publish(self, form):
        async with self.lock:
            if self.config is None:
                raise ValueError('请先登录并连接此设备')
            folder = form.root
            if folder is None and self.pick_folder:
                folder = await asyncio.to_thread(self.pick_folder)
                if not folder:
                    return self.status()
            if folder is None:
                raise ValueError('请选择本机目录')
            root = Path(folder).expanduser().absolute()
            protected = self.data.parent.resolve()
            if root.resolve().is_relative_to(protected) or protected.is_relative_to(root.resolve()):
                raise ValueError('不能将 Artorias 的数据目录登记为工作空间')
            try:
                running = self.worker is not None and not self.worker.done()
                await asyncio.to_thread(enrollment.publish_workspace, self.profile_path, root, None,
                                        form.access, running_config=self.config if running else None)
            except httpx.HTTPError as error:
                raise ConnectorUnavailable('云端未确认工作空间登记，可选择同一目录重试') from error
            finally:
                if not running:
                    self.config = json.loads(self.profile_path.read_text())
            return self.status()

    def router(self):
        router = APIRouter(prefix='/api/cloud-device')

        @router.get('')
        def status():
            return self.status()

        @router.post('/begin')
        async def begin(form: LinkStart, request: Request):
            async with self.lock:
                return self.begin(form, str(request.base_url).rstrip('/'))

        @router.post('/complete')
        async def complete(form: LinkComplete):
            return await self.complete(form)

        @router.post('/workspace')
        async def publish(form: DirectoryGrant):
            return await self.publish(form)

        @router.post('/start')
        async def start():
            async with self.lock:
                self.start()
                self.config['autostart'] = True
                enrollment.save_config(self.profile_path, self.config)
                return self.status()

        @router.post('/stop')
        async def stop():
            async with self.lock:
                await self.close()
                if self.config:
                    self.config['autostart'] = False
                    enrollment.save_config(self.profile_path, self.config)
                return self.status()

        return router
