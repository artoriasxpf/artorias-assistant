"""Interactive registration of a local device and its explicitly selected directories."""
import argparse
from contextlib import closing, contextmanager, nullcontext
from getpass import getpass
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
from urllib.parse import urlsplit

import httpx

from artorias_shared.ids import uid


def service_url(value):
    parts = urlsplit(value)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('服务地址不能包含凭证或查询参数')
    if parts.scheme != 'https' and not (parts.scheme == 'http' and parts.hostname in ('127.0.0.1', '::1')):
        raise ValueError('请使用 HTTPS 或本机回环隧道连接云端')
    if not parts.hostname:
        raise ValueError('缺少云端服务地址')
    return value.rstrip('/')


def save_config(path, config):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as stream:
        try:
            json.dump(config, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)


def register(config_path, api_url, gateway_url, name, data, account_token):
    api_url, gateway_url = service_url(api_url), service_url(gateway_url)
    # Reserve the file so simultaneous enrollment cannot overwrite this device's credential.
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.touch(mode=0o600, exist_ok=False)
    try:
        with httpx.Client(base_url=api_url, trust_env=False, timeout=15) as client:
            result = client.post('/api/devices', json={'name': name},
                                 headers={'Authorization': 'Bearer ' + account_token.strip()})
            result.raise_for_status()
        remote = result.json()
        config = {'location_id': remote['location_id'], 'device_token': remote['device_token'],
                  'kind': 'device_fs', 'gateway_url': gateway_url, 'api_url': api_url,
                  'data': str(data.resolve()), 'workspaces': {}}
        save_config(config_path, config)
        return config['location_id']
    except BaseException:
        if config_path.stat().st_size == 0:
            config_path.unlink()
        raise


@contextmanager
def device_config_lock(data):
    # Offline CLI changes and the running device must acquire the same lock.
    data.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data / 'channel-lock.sqlite', timeout=0)) as lock:
        try:
            lock.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as error:
            raise ValueError('请先停止 Device，再登记或修改工作空间') from error
        yield


def publish_workspace(config_path, folder, name, access, *, running_config=None):
    config = json.loads(config_path.read_text())
    root = folder.expanduser().absolute()
    if not root.is_dir() or root.resolve() != root or root == Path('/'):
        raise ValueError('请选择存在的规范目录，路径不能经过符号链接')
    data = Path(config['data']).resolve()
    if (root.is_relative_to(data) or data.is_relative_to(root) or config_path.resolve().is_relative_to(root)
            or '.git' in root.parts):
        raise ValueError('工作空间与 Device 的配置或数据目录重叠')
    with device_config_lock(data) if running_config is None else nullcontext():
        config = json.loads(config_path.read_text())
        workspaces = config['workspaces']
        workspace_id = next((key for key, entry in workspaces.items() if entry['root'] == str(root)), None)
        workspace_id = workspace_id or uid()
        workspaces[workspace_id] = {'root': str(root), 'access': access, 'name': name or root.name, 'published': False}
        save_config(config_path, config)
        if running_config is not None:
            # Device and its Runner resolve each new operation against this mapping.
            running_config['workspaces'] = workspaces
        with httpx.Client(base_url=service_url(config['api_url']), trust_env=False, timeout=15) as client:
            result = client.put(f"/api/devices/{config['location_id']}/workspaces/{workspace_id}",
                                headers={'Authorization': 'Bearer ' + config['device_token']},
                                json={'name': workspaces[workspace_id]['name'], 'access': access})
            result.raise_for_status()
        workspaces[workspace_id]['published'] = True
        save_config(config_path, config)
    return workspace_id


def parse_cli(arguments):
    parser = argparse.ArgumentParser(prog='artorias-device')
    parser.add_argument('--config', type=Path,
                        default=Path(os.getenv('ARTORIAS_RUNNER_CONFIG', '~/.config/artorias/device.json')).expanduser())
    actions = parser.add_subparsers(dest='action')
    enroll = actions.add_parser('register')
    enroll.add_argument('--api-url', required=True)
    enroll.add_argument('--gateway-url', required=True)
    enroll.add_argument('--name', default=socket.gethostname())
    enroll.add_argument('--data', type=Path)
    workspace = actions.add_parser('workspace')
    workspace.add_argument('--folder', type=Path)
    workspace.add_argument('--name')
    workspace.add_argument('--access', choices=('read', 'write'), default='read')
    actions.add_parser('run')
    args = parser.parse_args(arguments)
    args.config = args.config.expanduser().absolute()
    if args.action == 'register':
        token = os.getenv('ARTORIAS_ACCOUNT_TOKEN') or getpass('云端账户 Bearer token: ')
        data = args.data.expanduser() if args.data else args.config.parent / 'device-state'
        print('Device ID:', register(args.config, args.api_url, args.gateway_url, args.name, data, token))
        return None
    if args.action == 'workspace':
        if args.folder is None:
            from .folder_picker import pick_folder
            path = pick_folder()
            if not path:
                return None
            args.folder = Path(path)
        print('Workspace ID:', publish_workspace(args.config, args.folder, args.name, args.access))
        return None
    return args.config
