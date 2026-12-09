"""Own the Search subprocess for a local desktop deployment."""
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
def local_search(data, mode):
    if mode == 'auto':
        mode = 'external' if os.getenv('ARTORIAS_SEARCH_URL') else 'managed'
    if mode == 'external' or os.getenv('ARTORIAS_SEARCH_MODE') == 'embedded':
        yield None
        return
    if find_spec('artorias_search_service') is None:
        raise RuntimeError('本地托管 Search 需要安装 search extra：uv sync --extra search')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        listener.listen()
        port = listener.getsockname()[1]
        url = f'http://127.0.0.1:{port}'
        token = secrets.token_urlsafe(32)
        settings = {'ARTORIAS_SEARCH_URL':url,'ARTORIAS_SEARCH_TOKEN':token}
        old = {k:os.environ.get(k) for k in settings}
        child_env = dict(os.environ,**settings)
        child_env.setdefault('ARTORIAS_SEARCH_DB',str(Path(data).resolve()/'search'/'search.sqlite'))
        args = [sys.executable,'-m','uvicorn','artorias_search_service.api.app:create_app','--factory']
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
                        raise RuntimeError(f'Search 启动失败，退出码 {child.returncode}')
                    try:
                        if client.get(url+'/readyz').is_success:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(.1)
                else:
                    raise RuntimeError('Search 在 20 秒内未就绪')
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
