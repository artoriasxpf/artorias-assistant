"""Own the Memory subprocess for a local desktop deployment."""
from contextlib import contextmanager
from importlib.util import find_spec
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time

import httpx


@contextmanager
def local_memory(data, mode, *, runtime_url=None):
    if mode == 'auto':
        mode = 'external' if (os.getenv('ARTORIAS_MEMORY_URL') or os.getenv('ARTORIAS_SEARCH_URL')) else 'managed'
    if mode == 'external' or os.getenv('ARTORIAS_SEARCH_MODE') == 'embedded':
        yield None
        return
    if find_spec('artorias_memory_service') is None:
        raise RuntimeError('本地托管 Memory 需要安装 memory extra：uv sync --extra memory')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        listener.listen()
        port = listener.getsockname()[1]
        url = f'http://127.0.0.1:{port}'
        token = secrets.token_urlsafe(32)
        settings = {'ARTORIAS_MEMORY_URL': url, 'ARTORIAS_SEARCH_URL': url, 'ARTORIAS_SEARCH_TOKEN': token}
        if runtime_url and os.getenv('ARTORIAS_MEMORY_ENABLED') == '1':
            settings.update(
                ARTORIAS_MEMORY_SOURCE_URL=runtime_url,
                ARTORIAS_MEMORY_SOURCE_TOKEN=os.getenv('ARTORIAS_MEMORY_SOURCE_TOKEN') or secrets.token_urlsafe(32),
            )
        old = {k:os.environ.get(k) for k in settings}
        child_env = dict(os.environ,**settings)
        child_env.setdefault('ARTORIAS_SEARCH_DB',str(Path(data).resolve()/'search'/'search.sqlite'))
        args = [sys.executable,'-m','uvicorn','artorias_memory_service.api.app:create_app','--factory']
        if os.name=='posix':
            child = subprocess.Popen(args+['--fd',str(listener.fileno())],pass_fds=(listener.fileno(),),env=child_env)
        else:
            listener.close()
            child = subprocess.Popen(args+['--host','127.0.0.1','--port',str(port)],env=child_env)
        listener.close()
        try:
            with httpx.Client(trust_env=False,timeout=.5,headers={'Authorization':'Bearer '+token}) as client:
                deadline = time.monotonic()+20
                while time.monotonic()<deadline:
                    if child.poll() is not None:
                        raise RuntimeError(f'Memory 启动失败，退出码 {child.returncode}')
                    try:
                        if client.get(url+'/readyz').is_success:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(.1)
                else:
                    raise RuntimeError('Memory 在 20 秒内未就绪')
            os.environ.update(settings)
            yield child
        finally:
            for k,v in old.items():
                if v is None:
                    os.environ.pop(k,None)
                else:
                    os.environ[k]=v
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
