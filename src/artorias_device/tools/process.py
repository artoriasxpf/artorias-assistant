"""Run native processes with bounded streaming output and process-group cleanup."""
import asyncio
import os
import signal

from artorias_shared.execution.workspace import execution_result


def workspace_environment(cwd, scratch, *, path='/usr/bin:/bin'):
    return dict(HOME=str(scratch), TMPDIR=str(scratch), PATH=path, ARTORIAS_WORK_DIR=str(cwd),
                GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_TERMINAL_PROMPT='0')


def _signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
        return True
    except ProcessLookupError:
        return False


async def _drain(stream, tail, limit):
    truncated = False
    while chunk := await stream.read(8192):
        tail.extend(chunk)
        if len(tail) > limit:
            del tail[:len(tail) - limit]
            truncated = True
    return truncated


async def run(argv, *, cwd, env, timeout, sandbox, phase='execute', output_limit=65536):
    if timeout <= 0:
        return execution_result(timed_out=True, sandbox=sandbox, phase=phase)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
        )
    except OSError as exc:
        error_phase = 'process_start' if phase == 'execute' else phase
        return dict(execution_result(stderr=str(exc), sandbox=sandbox, phase=error_phase),
                    error_code='process_start_failed')
    stdout, stderr = bytearray(), bytearray()
    complete = asyncio.gather(proc.wait(), _drain(proc.stdout, stdout, output_limit),
                              _drain(proc.stderr, stderr, output_limit))
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(complete), timeout)
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        if _signal_group(proc.pid, signal.SIGTERM):
            try:
                await asyncio.wait_for(asyncio.shield(complete), 1)
            except asyncio.TimeoutError:
                pass
            # The group can outlive its leader even after the pipes have closed.
            _signal_group(proc.pid, signal.SIGKILL)
        try:
            _, stdout_cut, stderr_cut = await asyncio.wait_for(asyncio.shield(complete), 1)
        except asyncio.TimeoutError:
            # A detached child can keep an inherited pipe open after the group dies.
            complete.cancel()
            await asyncio.gather(complete, return_exceptions=True)
            stdout_cut = stderr_cut = True

    return execution_result(proc.returncode, stdout.decode('utf-8', 'replace'),
                            stderr.decode('utf-8', 'replace'), stdout_cut or stderr_cut,
                            timed_out=timed_out, sandbox=sandbox, phase=phase)
