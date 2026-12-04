"""Run staged Python code under a deny-by-default macOS Seatbelt profile."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from .process import run
from .seatbelt import SEATBELT, build_profile, wrap


PACKAGE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*(?:==[a-zA-Z0-9][a-zA-Z0-9.!+_-]*)?')



def redact_diagnostics(text):
    text = re.sub(r'(https?://)[^/\s@]+@', r'\1[redacted]@', text)
    return re.sub(
        r'(?i)((?:bearer\s+|(?:[\w-]*(?:token|password|secret|api[_-]?key|credential)[\w-]*)[=:]\s*))[^\s&]+',
        r'\1[redacted]', text,
    )


class StageFailure(Exception):
    def __init__(self, **result):
        self.result = result


class MacOSVenvPythonBackend:
    location = 'device'
    native = True

    def __init__(self, cache, *, location='device'):
        if location not in ('device','cloud'):
            raise ValueError('未知的 Python 执行位置')
        self.location = location
        self.cache = Path(cache).resolve()
        self.environment_lock = asyncio.Lock()

    def profile(self):
        uv = shutil.which('uv')
        if sys.platform != 'darwin' or not Path(SEATBELT).is_file() or not uv:
            raise ValueError('原生 Python 后端需要 macOS、sandbox-exec 和 uv')
        python = Path(sys._base_executable).resolve()
        info = python.stat()
        uv_binary = Path(uv).resolve()
        uv_info = uv_binary.stat()
        return {
            'id': 'python-default', 'backend': 'macos-venv', 'location': self.location,
            'python': str(python), 'python_revision': [info.st_size, info.st_mtime_ns],
            'python_prefix': str(Path(sys.base_prefix).resolve()),
            'python_version': sys.version, 'architecture': os.uname().machine,
            'uv': str(uv_binary), 'uv_revision': [uv_info.st_size, uv_info.st_mtime_ns],
        }

    async def _run_stage(self, phase, step, args, *, policy, network='none', **options):
        argv, sandbox = wrap(args, policy, network=network)
        result = await run(argv, phase=phase, sandbox=sandbox, **options)
        if result['execution_status'] != 'succeeded':
            if result['signal'] and not result['stderr_tail']:
                result['stderr_tail'] = f'进程收到信号 {result["signal"]} 后终止，未输出错误日志。'
            result.setdefault('error_code', 'timeout' if result['timed_out'] else 'nonzero_exit')
            raise StageFailure(**result, step=step)
        return result

    async def prepare_environment(self, profile, dependencies, *, deadline):
        identity = json.dumps([profile, sorted(set(dependencies))], sort_keys=True)
        key = hashlib.sha256(identity.encode()).hexdigest()
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        await asyncio.wait_for(self.environment_lock.acquire(), max(0, deadline - loop.time()))
        try:
            # Use a unique final path for venv launchers with absolute shebangs.
            marker = self.cache / (key + '.json')
            if marker.exists():
                current = json.loads(marker.read_text())
                candidate = self.cache / current / 'venv'
                if (candidate / 'bin/python').is_file():
                    return candidate
            base = Path(tempfile.mkdtemp(prefix=key + '-', dir=self.cache))
            try:
                env = base / 'venv'
                temporary = base / 'tmp'
                temporary.mkdir()
                python = profile['python']
                uv = profile['uv']
                req = base / 'requirements.in'
                req.write_text('\n'.join(sorted(set(dependencies))) + '\n')
                lock = base / 'requirements.lock'
                policy = build_profile(
                    [base, python, uv, profile['python_prefix']], [base], executables=[python, uv],
                    install=bool(dependencies), allow_fork=True,
                )
                install_env = {
                    'PATH': '/usr/bin:/bin', 'HOME': str(base), 'TMPDIR': str(temporary),
                    'UV_CACHE_DIR': str(base / 'cache'), 'UV_PYTHON_DOWNLOADS': 'never',
                }
                commands = [('create_venv', [uv, '--no-config', 'venv', '--python', python, env])]
                if dependencies:
                    common = ['--no-build', '--index-url', 'https://pypi.org/simple']
                    commands += [
                        ('resolve_dependencies', [uv, '--no-config', 'pip', 'compile', req, '--python', python,
                         '--generate-hashes', '--output-file', lock, *common]),
                        ('install_dependencies', [uv, '--no-config', 'pip', 'sync', lock, '--python', env / 'bin/python',
                         '--require-hashes', '--link-mode', 'copy', *common]),
                    ]
                for step, command in commands:
                    await self._run_stage(
                        'prepare_environment', step, command, policy=policy, cwd=base, env=install_env,
                        timeout=min(120, deadline - loop.time()),
                        network='outbound' if dependencies else 'none',
                    )
                shutil.rmtree(base / 'cache', ignore_errors=True)
                pending = base / 'ready.json'
                pending.write_text(json.dumps(base.name))
                pending.replace(marker)
                return env
            except BaseException:
                shutil.rmtree(base, ignore_errors=True)
                raise
        finally:
            self.environment_lock.release()
