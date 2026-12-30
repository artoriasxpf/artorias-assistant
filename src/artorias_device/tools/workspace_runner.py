"""Execute a workspace job on the machine that owns its files."""
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
import time

from artorias_shared.ports.execution import WorkspaceRunnerPort
from artorias_shared.execution.models import CommandRequest, DirectoryAccessError, safe_relative
from artorias_shared.execution.workspace import WorkspaceJob, digest, execution_result
from .macos_python import StageFailure, redact_diagnostics
from .python_execution import PythonExecutor
from .shell import ShellExecutor


def within(root, relative):
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_relative_to(root):
        raise ValueError('目录越界或包含符号链接')
    return path


def protected(relative):
    return any(part in ('.env','.ssh','.aws','.artorias') or part.startswith('.env.')
               for part in Path(relative).parts)


def read_input(root, relative, limit):
    """Open each component relative to a pinned directory; never follow links or block on a FIFO."""
    relative = safe_relative(str(relative))
    if protected(relative):
        raise ValueError('不能暂存凭据或应用配置文件')
    with contextlib.ExitStack() as stack:
        flags = os.O_RDONLY | os.O_NOFOLLOW
        fd = os.open(root, flags | os.O_DIRECTORY)
        stack.callback(os.close,fd)
        parts = Path(relative).parts
        for part in parts[:-1]:
            fd = os.open(part,flags | os.O_DIRECTORY,dir_fd=fd)
            stack.callback(os.close,fd)
        file = os.open(parts[-1],flags | os.O_NONBLOCK,dir_fd=fd)
        stack.callback(os.close,file)
        info = os.fstat(file)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('输入文件类型或大小超出限制')
        with os.fdopen(file,'rb',closefd=False) as handle:
            data = handle.read(limit+1)
        if len(data)>limit:
            raise ValueError('输入文件超出限制')
        return data


class DeviceRunner(WorkspaceRunnerPort):
    supports_local_background = True
    def __init__(self, data, resolve_workspace, *, external_access=None):
        self.data = Path(data).resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        self.resolve_workspace = resolve_workspace
        self.external_access = external_access
        choice = os.getenv('ARTORIAS_WORKSPACE_SANDBOX','auto')
        if choice not in ('auto','seatbelt','bubblewrap','docker'):
            raise ValueError('未知的 workspace 沙箱')
        if choice == 'auto':
            choice = ('seatbelt' if sys.platform=='darwin' else
                      'bubblewrap' if shutil.which('bwrap') else 'docker')
        self.sandbox = choice
        self.python = PythonExecutor(self.data / 'venvs')
        self.shell = ShellExecutor()
        self.active = {}
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, spec TEXT, plan TEXT, status TEXT, result TEXT)')

    @contextlib.contextmanager
    def db(self):
        with contextlib.closing(sqlite3.connect(self.data / 'runner.sqlite')) as db, db:
            yield db

    def capabilities(self):
        live = {
            'seatbelt': sys.platform=='darwin' and Path('/usr/bin/sandbox-exec').is_file(),
            'bubblewrap': sys.platform.startswith('linux') and bool(shutil.which('bwrap')),
            'docker': bool(shutil.which('docker')),
        }[self.sandbox]
        return dict(commands=['bash'] if self.sandbox == 'seatbelt' and self.shell.capabilities()['shell'] else [],
                    live_modes=['workspace_ro','workspace_rw'] if live else [])

    def directory_scope(self, req, cwd):
        if not (req.read_roots or req.write_roots):
            return []
        scope = []
        writable = [cwd, *map(Path, req.write_roots)] if req.mode == 'workspace_rw' else []
        for access, roots in (('read', req.read_roots), ('write', req.write_roots)):
            for root in map(Path, roots):
                if self.sandbox != 'seatbelt' or sys.platform != 'darwin':
                    raise DirectoryAccessError(str(root), access, 'external_directory_unsupported',
                                               '此执行后端不支持额外就地目录')
                if (protected(root) or '.git' in root.parts or root.is_relative_to(self.data)
                        or self.data.is_relative_to(root)):
                    raise DirectoryAccessError(str(root), access, 'protected_directory', '该目录包含受保护的路径')
                if access == 'read' and any(root.is_relative_to(path) or path.is_relative_to(root)
                                            for path in writable):
                    raise DirectoryAccessError(str(root), access, 'directory_access_overlap',
                                               '只读目录与沙箱中的写入范围重叠')
                try:
                    if self.external_access is None:
                        raise PermissionError('执行端未授权额外目录')
                    self.external_access(root, access)
                    if root.resolve(strict=True) != root:
                        raise DirectoryAccessError(str(root), access, 'directory_path_changed',
                                                   '目录必须使用规范路径，不能经过符号链接')
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    fd = os.open(root, flags)
                    try:
                        info = os.fstat(fd)
                        with os.scandir(fd) as entries:
                            next(entries, None)
                        if access == 'write' and not os.access(root, os.W_OK | os.X_OK):
                            raise PermissionError('执行账户无目录写权限')
                    finally:
                        os.close(fd)
                except FileNotFoundError as error:
                    raise DirectoryAccessError(str(root), access, 'directory_not_found', '声明的目录不存在') from error
                except NotADirectoryError as error:
                    raise DirectoryAccessError(str(root), access, 'not_a_directory', '声明的路径不是目录') from error
                except PermissionError as error:
                    raise DirectoryAccessError(str(root), access, 'directory_permission_denied',
                                               '执行端无法访问或枚举声明的目录') from error
                except DirectoryAccessError:
                    raise
                except (OSError, ValueError) as error:
                    raise DirectoryAccessError(str(root), access, 'directory_unavailable',
                                               f'声明的目录不可用：{error}') from error
                scope.append(dict(path=str(root), access=access, identity=[info.st_dev, info.st_ino]))
        return scope

    def describe(self, job: WorkspaceJob) -> dict:
        req = job.request
        root = Path(self.resolve_workspace(job)).resolve(strict=True)
        cwd = within(root, req.working_directory or '.')
        if protected(cwd.relative_to(root)) or '.git' in cwd.relative_to(root).parts:
            raise ValueError('不能将保护目录作为执行根')
        if not cwd.is_dir() or self.data.is_relative_to(root) or root.is_relative_to(self.data):
            raise ValueError('执行目录不可用或与执行器数据重叠')
        st = cwd.stat()
        binding: dict = dict(policy_version=2, directory=str(cwd), workspace_root=str(root),
                       identity=[st.st_dev, st.st_ino], mode=req.mode)
        scope = self.directory_scope(req, cwd)
        binding['directories'] = scope
        binding['read_roots'] = list(dict.fromkeys([str(cwd), *(item['path'] for item in scope)]))
        binding['write_roots'] = list(dict.fromkeys(
            [str(cwd), *(item['path'] for item in scope if item['access'] == 'write')]
        )) if req.mode == 'workspace_rw' else []
        binding['sandbox'] = dict(backend=self.sandbox, enforcement='full', network='none')
        if isinstance(req, CommandRequest):
            if self.sandbox != 'seatbelt' or not self.shell.capabilities()['shell']:
                raise ValueError('run_command 首期仅支持 macOS Seatbelt')
            executable, executable_sha = self.shell.executable()
            binding.update(kind='command', command=req.command,
                           command_hash=hashlib.sha256(req.command.encode()).hexdigest(),
                           executable=executable, executable_sha256=executable_sha,
                           backend='seatbelt')
            return binding
        code, _ = self.python_source(req, cwd)
        return dict(binding, script_sha256=hashlib.sha256(code).hexdigest(),
                    **self.python.describe(req, self.sandbox))

    @staticmethod
    def python_source(req, cwd):
        if req.path is None:
            return req.code.encode(), cwd
        entry = within(cwd, req.path)
        if entry.suffix != '.py' or not entry.is_file():
            raise ValueError('入口必须是 Python 文件')
        return read_input(cwd, req.path, 1_000_000), entry.parent

    async def prepare(self, job):
        spec = job.model_dump_json(exclude_unset=True)
        try:
            previous,raw,_,_ = self.row(job.execution_id)
        except KeyError:
            pass
        else:
            if json.loads(previous) != json.loads(spec):
                raise ValueError('同一执行 ID 的请求发生变化')
            return json.loads(raw)
        binding = self.describe(job)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT spec,plan FROM jobs WHERE id=?', (job.execution_id,)).fetchone()
            if row:
                if json.loads(row[0]) != json.loads(spec):
                    raise ValueError('同一执行 ID 的请求发生变化')
                return json.loads(row[1])
            plan: dict = dict(binding, expires=time.time() + 3600)
            plan['plan_hash'] = digest([json.loads(spec), plan])
            db.execute('INSERT INTO jobs VALUES(?,?,?, ?,NULL)',
                       (job.execution_id, spec, json.dumps(plan), 'prepared'))
        return plan

    def row(self, eid):
        with self.db() as db:
            row = db.execute('SELECT spec,plan,status,result FROM jobs WHERE id=?', (eid,)).fetchone()
        if row is None:
            raise KeyError(eid)
        return row

    async def status(self, eid):
        _, raw, state, result = self.row(eid)
        if state == 'running' and eid not in self.active:
            state = 'unknown'
        if result:
            return json.loads(result)
        plan = json.loads(raw)
        mode = plan['mode']
        phase = 'execute' if state in ('running', 'unknown') else 'prepare_execution'
        return dict(execution_result(status=state, sandbox=plan.get('sandbox'), phase=phase),
                    execution_id=eid, mode=mode, working_directory=plan['directory'],
                    effects='workspace_may_have_changed' if state=='unknown' and mode=='workspace_rw' else 'none')

    def verify_binding(self, job, plan):
        current = self.describe(job)
        if current == {key: value for key, value in plan.items() if key not in ('expires', 'plan_hash')}:
            return
        for previous, actual in zip(plan.get('directories', []), current.get('directories', [])):
            if previous != actual:
                raise DirectoryAccessError(previous['path'], previous['access'], 'directory_path_changed',
                                           '额外目录在审批后发生变化，请重新提交执行请求')
        raise ValueError('执行计划已过期或 workspace 已变化')

    async def start(self, eid, plan_hash):
        spec, raw, state, _ = self.row(eid)
        plan = json.loads(raw)
        if plan['plan_hash'] != plan_hash:
            raise ValueError('批准的执行计划不匹配')
        if state == 'prepared':
            job = WorkspaceJob.model_validate_json(spec)
            if plan['expires'] < time.time():
                raise ValueError('执行计划已过期或 workspace 已变化')
            self.verify_binding(job, plan)
            with self.db() as db:
                claimed = db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='prepared'", (eid,)).rowcount
            if claimed:
                self.active[eid] = asyncio.create_task(self.run(job, plan))
        return await self.status(eid)

    async def cancel(self, eid):
        with self.db() as db:
            db.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND status='prepared'", (eid,))
        task = self.active.get(eid)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if task.cancelled():
                _, raw, _, _ = self.row(eid)
                plan = json.loads(raw)
                result = execution_result(status='cancelled', sandbox=plan['sandbox'], phase='prepare_execution')
                self.finish(eid, dict(result, execution_id=eid, mode=plan['mode'],
                                      working_directory=plan['directory']))
        return await self.status(eid)

    def finish(self, eid, result):
        with self.db() as db:
            db.execute('UPDATE jobs SET status=?,result=? WHERE id=?',
                       (result['execution_status'],json.dumps(result),eid))
        self.active.pop(eid, None)

    async def run(self, job, plan):
        req = job.request
        eid = job.execution_id
        effects = 'none'
        phase = 'prepare_execution'
        loop = asyncio.get_running_loop()
        deadline = loop.time() + req.timeout_seconds
        try:
            root = plan['workspace_root']
            # Lease the workspace root to coordinate with workspace file tools.
            # The lease has no bearing on the filesystem permissions of the process.
            leases = {root: 'write' if req.mode == 'workspace_rw' else 'read'}
            for item in plan['directories']:
                if leases.get(item['path']) != 'write':
                    leases[item['path']] = item['access']
            with contextlib.ExitStack() as stack:
                tmp = stack.enter_context(tempfile.TemporaryDirectory(dir=self.data))
                async with asyncio.timeout_at(deadline):
                    for path, access in sorted(leases.items()):
                        lock = stack.enter_context((self.data / ('lock-' + digest(path))).open('a'))
                        flag = fcntl.LOCK_EX if access == 'write' else fcntl.LOCK_SH
                        while True:
                            try:
                                fcntl.flock(lock, flag | fcntl.LOCK_NB)
                                break
                            except BlockingIOError:
                                await asyncio.sleep(.1)
                    self.verify_binding(job, plan)
                if loop.time() >= deadline:
                    raise TimeoutError
                phase = 'execute'
                effects = 'workspace_may_have_changed' if req.mode == 'workspace_rw' else 'none'
                result = await self.launch(job, plan, Path(tmp), deadline=deadline)
        except asyncio.CancelledError:
            result = dict(execution_status='cancelled')
        except StageFailure as exc:
            result = exc.result
        except TimeoutError:
            result = dict(execution_status='timed_out', timed_out=True)
        except DirectoryAccessError as exc:
            result = dict(exc.details, execution_status='failed', phase='prepare_execution', script_attempted=False)
        except Exception as exc:
            result = dict(execution_status='failed', error=str(exc)[:2000])
        workspace_effects = effects if result.get('phase', phase) == 'execute' else 'none'
        result = {**execution_result(sandbox=plan.get('sandbox'), phase=phase), **result, 'effects': workspace_effects}
        for key in ('stdout_tail', 'stderr_tail'):
            result[key] = redact_diagnostics(result[key])
        self.finish(eid, dict(result, execution_id=eid, mode=req.mode, working_directory=plan['directory']))

    async def launch(self, job, plan, tmp, *, deadline):
        req = job.request
        directory = Path(plan['directory'])
        scratch = tmp / 'scratch'
        scratch.mkdir()
        if isinstance(req, CommandRequest):
            result = await self.shell.execute(
                plan['command'], cwd=directory, scratch=scratch,
                read_roots=plan['read_roots'], write_roots=plan['write_roots'],
                timeout=max(0, deadline - asyncio.get_running_loop().time()),
            )
            if result['signal'] and not result['timed_out']:
                result['error'] = f'命令被信号 {result["signal"]} 终止'
            return result
        try:
            code, import_dir = self.python_source(req, directory)
        except (OSError, ValueError) as exc:
            raise StageFailure(phase='prepare_execution', execution_status='failed',
                               error=str(exc)) from exc
        if hashlib.sha256(code).hexdigest() != plan['script_sha256']:
            raise StageFailure(phase='prepare_execution', execution_status='failed',
                               error='入口内容与批准版本不一致')
        return await self.python.execute(job, plan, code, import_dir, scratch, deadline=deadline)
