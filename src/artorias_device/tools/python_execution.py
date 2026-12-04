"""Prepare and launch Python without going through a shell."""
import asyncio
import os
from pathlib import Path
import shutil
import sys

from artorias_shared.execution.workspace import execution_result
from .macos_python import MacOSVenvPythonBackend, PACKAGE, StageFailure
from .process import run, workspace_environment
from .seatbelt import build_profile, wrap
from .workspace_docker import WorkspaceDocker, collect


class PythonExecutor:
    def __init__(self, cache):
        self.native = MacOSVenvPythonBackend(cache)
        self.docker = WorkspaceDocker()

    def describe(self, request, backend):
        if request.dependencies and (backend != 'seatbelt' or
                any(not PACKAGE.fullmatch(name) for name in request.dependencies)):
            if backend == 'docker':
                raise ValueError('Docker 就地执行使用镜像预装依赖')
            raise ValueError('该环境不支持请求的依赖')
        if backend == 'docker':
            return dict(backend=backend, docker=self.docker.profile(), executable='python')
        if backend == 'seatbelt' and sys.platform == 'darwin':
            return dict(backend=backend, environment=self.native.profile())
        if backend == 'bubblewrap' and sys.platform.startswith('linux') and shutil.which('bwrap'):
            executable = Path('/usr/bin/python3').resolve(strict=True)
            revision = executable.stat()
            return dict(backend=backend, executable=str(executable),
                        revision=[revision.st_dev, revision.st_ino, revision.st_mtime_ns, revision.st_size])
        raise ValueError('目标执行器需要 macOS Seatbelt 或 Linux bubblewrap')

    async def execute(self, job, plan, code, import_dir, scratch, *, deadline):
        request = job.request
        directory = Path(plan['directory'])
        backend = plan['backend']
        env = workspace_environment(directory, scratch)
        env['ARTORIAS_IMPORT_DIR'] = str(import_dir)
        script = scratch.parent / 'entry.py'
        script.write_bytes(code)
        readable = [*map(Path, plan['read_roots']), scratch, script]
        writable = [*map(Path, plan['write_roots']), scratch]
        if backend == 'seatbelt':
            try:
                venv = await self.native.prepare_environment(
                    plan['environment'], request.dependencies, deadline=deadline,
                )
            except TimeoutError as exc:
                raise StageFailure(phase='prepare_environment', execution_status='timed_out',
                                   timed_out=True, error_code='timeout') from exc
            executable = venv / 'bin/python'
            readable.extend([venv, plan['environment']['python_prefix'], executable])
        else:
            executable = plan['executable']
        loader = (
            "import os,runpy,sys;sys.path[:0]=[os.environ['ARTORIAS_IMPORT_DIR'],os.getcwd()];"
            "sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        args = [str(executable), '-I', '-B', '-c', loader, str(script), *request.args]
        if backend == 'seatbelt':
            profile = build_profile(readable, writable, executables=[executable],
                                    protect_workspace=True, bound_paths=plan['read_roots'])
            wrapped, sandbox = wrap(args, profile)
            return await run(wrapped, cwd=directory, env=env, sandbox=sandbox,
                             timeout=max(0, deadline - asyncio.get_running_loop().time()))

        async with asyncio.timeout_at(deadline):
            if backend == 'docker':
                env['PATH'] = '/usr/local/bin:/usr/bin:/bin'
                result = await self.docker.run(job.execution_id, plan['docker'], args, env,
                                               directory, readable, writable)
            else:
                result = await linux_run(args, directory, env, [*readable, executable], writable)
        return execution_result(*result, sandbox=plan['sandbox'])


async def linux_run(args, cwd, env, readable, writable):
    """Private PID/network/mount namespaces; subprocesses die with the namespace."""
    cmd = ['bwrap', '--die-with-parent', '--unshare-all', '--new-session', '--cap-drop', 'ALL',
           '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    for base in ('/usr','/bin','/lib','/lib64','/etc/ld.so.cache'):
        path = Path(base)
        if path.is_symlink():
            cmd.extend(['--symlink', os.readlink(path), base])
        elif path.exists():
            cmd.extend(['--ro-bind', base, base])
    for path in map(Path, readable):
        if path not in writable and not path.is_relative_to('/usr'):
            cmd.extend(['--ro-bind',str(path),str(path)])
    for path in writable:
        cmd.extend(['--bind',str(path),str(path)])
    # Protect existing metadata in the exposed workspace. The container has no host HOME.
    for name in ('.git','.env','.aws','.ssh','.artorias'):
        path = cwd / name
        if path.is_symlink():
            raise ValueError('保护路径不能为链接')
        if path.exists():
            if name == '.git':
                cmd.extend(['--ro-bind', str(path), str(path)])
            elif path.is_dir():
                cmd.extend(['--tmpfs', str(path), '--remount-ro', str(path)])
            else:
                cmd.extend(['--ro-bind','/dev/null',str(path)])
    cmd.extend(['--chdir',str(cwd),'--',*args])
    proc = await asyncio.create_subprocess_exec(*cmd, env=env, stdin=asyncio.subprocess.DEVNULL,
              stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        return await collect(proc)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
