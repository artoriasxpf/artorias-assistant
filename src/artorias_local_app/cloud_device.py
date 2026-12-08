"""Local UI bridge to Cloud account pairing and the outbound Device Agent."""
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import secrets
import socket
from typing import Literal

from pydantic import BaseModel, Field
import httpx

from artorias_device import channel, enrollment
from artorias_shared.workspace import ConnectorUnavailable

logger = logging.getLogger(__name__)


class DirectoryGrant(BaseModel):
    access: Literal['read', 'write'] = 'read'
    root: str | None = Field(default=None, max_length=4096)


class CloudDevice:
    def __init__(self, data, pick_folder=None):
        self.data = data / 'cloud-device'
        self.active = self.data / 'active.json'
        self.pick_folder = pick_folder
        self.lock = asyncio.Lock()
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

    def belongs_to(self, user_id, api_url):
        return bool(self.config and self.config['api_url'] == api_url
                    and self.config.get('user', {}).get('id') == user_id)

    def status(self, user_id, api_url):
        bound = self.belongs_to(user_id, api_url)
        config = self.config if bound else {}
        problem = self.restore_error
        if bound and self.worker and self.worker.done() and not self.worker.cancelled() and self.worker.exception():
            problem = '设备连接已停止，请检查 Gateway 地址或重新连接'
        return {
            'location_id': config.get('location_id'),
            'running': bool(bound and self.worker is not None and not self.worker.done()),
            'online': bound and self.connected,
            'error': problem,
            'native_picker': self.pick_folder is not None,
        }

    async def pair(self, api_url, gateway_url, user_id, request):
        async with self.lock:
            current = self.config or {}
            verifier = secrets.token_urlsafe(32)
            proof = await request('/api/devices/link', {'challenge': hashlib.sha256(verifier.encode()).hexdigest()})
            payload = {'ticket': proof['ticket'], 'verifier': verifier, 'name': socket.gethostname()[:100]}
            if self.belongs_to(user_id, api_url):
                payload.update(previous_device=current['location_id'], previous_token=current['device_token'])
            remote = await request('/api/devices/link/exchange', payload, authenticated=False)
            location = remote['location_id']
            if (len(location) != 32 or any(ch not in '0123456789abcdef' for ch in location)
                    or remote['user']['id'] != user_id):
                raise ConnectorUnavailable('云端返回了无效的设备配对信息')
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
            self.restore_error = None
            self.start()
            return self.status(user_id, api_url)

    async def set_running(self, user_id, api_url, running):
        async with self.lock:
            if not self.belongs_to(user_id, api_url):
                raise PermissionError('请先为当前账户绑定此设备')
            if running:
                self.start()
            else:
                await self.close()
            self.config['autostart'] = running
            enrollment.save_config(self.profile_path, self.config)
            return self.status(user_id, api_url)

    async def publish(self, form, user_id, api_url):
        async with self.lock:
            if not self.belongs_to(user_id, api_url):
                raise PermissionError('请先为当前账户绑定此设备')
            folder = form.root
            if folder is None and self.pick_folder:
                folder = await asyncio.to_thread(self.pick_folder)
                if not folder:
                    return self.status(user_id, api_url)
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
            return self.status(user_id, api_url)
