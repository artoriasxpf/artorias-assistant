"""Manage the per-user macOS launchd service, separately from the desktop UI."""
import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import socket
import sys
import tempfile

LABEL = 'com.artorias.assistant.runtime'


def definition(root, log, *, port=8765):
    root = Path(root).resolve()
    return {
        'Label': LABEL,
        'ProgramArguments': [str(root/'.venv/bin/artorias-assistant'), '--no-browser',
                             '--memory', 'auto', '--port', str(port)],
        'WorkingDirectory': str(root),
        'EnvironmentVariables': {'PATH': ':'.join([str(root/'.venv/bin'), str(Path.home()/'.local/bin'),
                                                   '/opt/homebrew/bin','/usr/local/bin','/usr/bin','/bin'])},
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': 15,
        'ExitTimeOut': 45,
        'StandardOutPath': str(log),
        'StandardErrorPath': str(log),
    }


def write_plist(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            plistlib.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class Resident:
    def __init__(self, root, home=None, *, launch=None):
        self.root = Path(root).resolve()
        self.home = Path(home or Path.home())
        self.log = self.home/'Library/Logs/Artorias.log'
        self.plist = self.home/'Library/Application Support/Artorias'/f'{LABEL}.plist'
        self.login = self.home/'Library/LaunchAgents'/f'{LABEL}.plist'
        self.domain = f'gui/{os.getuid()}'
        self.target = f'{self.domain}/{LABEL}'
        self.launch = launch or self._launch

    @staticmethod
    def _launch(*args):
        return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True, timeout=60)

    def loaded(self):
        return self.launch('print', self.target).returncode == 0

    def _call(self, *args):
        result = self.launch(*args)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f'launchctl {args[0]} failed')

    def _check_owner(self):
        for path in (self.plist, self.login):
            if path.exists():
                current = plistlib.loads(path.read_bytes())
                if current.get('WorkingDirectory') != str(self.root) or current.get('Label') != LABEL:
                    raise RuntimeError('已有其他项目路径的 Artorias 服务，请从原项目停止服务')

    @staticmethod
    def port_in_use():
        with socket.socket() as probe:
            probe.settimeout(.5)
            return probe.connect_ex(('127.0.0.1',8765)) == 0

    def start(self):
        self._check_owner()
        if self.loaded():
            if not (self.plist.exists() or self.login.exists()):
                raise RuntimeError('已有未知来源的 Artorias 服务')
            return
        if self.port_in_use():
            raise RuntimeError('8765 已有外部服务，请先从原启动方式停止它')
        command = self.root/'.venv/bin/artorias-assistant'
        if not os.access(command, os.X_OK):
            raise RuntimeError('请先安装项目依赖并构建 Artorias')
        self.log.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.log, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        config = definition(self.root, self.log)
        write_plist(self.plist, config)
        self._call('enable', self.target)
        self._call('bootstrap', self.domain, str(self.login if self.login.exists() else self.plist))

    def enable_login(self):
        self.start()
        write_plist(self.login, definition(self.root, self.log))

    def disable_login(self):
        self._check_owner()
        self.login.unlink(missing_ok=True)

    def stop(self):
        self._check_owner()
        if self.loaded() and not (self.plist.exists() or self.login.exists()):
            raise RuntimeError('已有未知来源的 Artorias 服务')
        if not self.loaded() and self.port_in_use():
            raise RuntimeError('当前服务由外部进程运行，请从原启动方式停止它')
        # Keep current launchd process running until bootout has been requested.
        self.disable_login()
        if self.loaded():
            self._call('bootout', self.target)
        self.plist.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['start','stop','enable-login','disable-login','status'])
    parser.add_argument('--root', type=Path, default=Path.cwd())
    args = parser.parse_args()
    if sys.platform != 'darwin':
        parser.exit(1, 'launchd service management requires macOS\n')
    service = Resident(args.root)
    try:
        if args.action == 'status':
            print(f'loaded={service.loaded()} login={service.login.exists()}')
        else:
            getattr(service, args.action.replace('-','_'))()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, str(exc)+'\n')


if __name__ == '__main__':
    main()
