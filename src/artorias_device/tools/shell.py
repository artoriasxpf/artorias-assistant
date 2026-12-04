"""Prepare Bash invocations for the shared macOS execution infrastructure."""
import hashlib
import sys
from pathlib import Path

from .process import workspace_environment, run
from .seatbelt import SEATBELT, build_profile, wrap

SHELL_EXECUTABLE = '/bin/bash'
SHELL_PATH = '/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin'
SHELL_SYSTEM_READ = (
    '/Library/Apple', '/usr/share', '/private/etc/ld.so.cache', '/private/etc/paths',
    '/private/etc/paths.d', '/private/var/db/dyld', '/usr/libexec', '/opt/homebrew', '/usr/local',
)


class SeatbeltSandbox:
    name = 'seatbelt'

    def available(self):
        return sys.platform == 'darwin' and Path(SEATBELT).is_file()

    def profile(self, *, read_roots, write_roots, cwd):
        return build_profile(
            read_roots, write_roots, allow_exec_all=True, allow_fork=True, protect_workspace=True,
            system_read=[*SHELL_SYSTEM_READ, *SHELL_PATH.split(':')], device_read=['/private/etc/hosts'],
            bound_paths=[cwd, *read_roots, *write_roots],
        )

    def wrap(self, argv, **scope):
        return wrap(argv, self.profile(**scope))


class ShellExecutor:
    def __init__(self, sandbox=None):
        self.sandbox = sandbox or SeatbeltSandbox()

    def capabilities(self):
        return {'shell': self.sandbox.available(), 'backend': self.sandbox.name}

    def executable(self):
        return SHELL_EXECUTABLE, hashlib.sha256(Path(SHELL_EXECUTABLE).read_bytes()).hexdigest()

    async def execute(self, command, *, cwd, scratch, read_roots, write_roots, timeout):
        if not self.sandbox.available():
            raise RuntimeError('Seatbelt sandbox is unavailable; refusing to run without confinement')
        argv, sandbox = self.sandbox.wrap(
            [SHELL_EXECUTABLE, '-c', command], cwd=cwd,
            read_roots=[*read_roots, scratch], write_roots=[*write_roots, scratch],
        )
        env = workspace_environment(cwd, scratch, path=SHELL_PATH)
        env.update(LANG='en_US.UTF-8', LC_ALL='en_US.UTF-8')
        return await run(argv, cwd=cwd, env=env, timeout=timeout, sandbox=sandbox)
