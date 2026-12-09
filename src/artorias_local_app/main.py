"""Local all-in-one launcher."""
from contextlib import contextmanager
import argparse
import os
import signal
import threading
import webbrowser

from .bootstrap import create_app


@contextmanager
def shutdown_on_term():
    # Uvicorn restores the previous handler and replays SIGTERM after shutdown.
    # Unwind the launcher so its managed Memory child is reaped on that path.
    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def main():
    import uvicorn
    from dotenv import load_dotenv
    from .memory_process import local_memory
    load_dotenv()
    parser = argparse.ArgumentParser(description='Artorias local assistant')
    parser.add_argument('--data', default=None)
    parser.add_argument('--port', type=int, default=int(os.getenv('ARTORIAS_PORT', '8765')))
    parser.add_argument('--no-browser', action='store_true', help='启动后不自动打开浏览器')
    parser.add_argument('--memory', '--search', dest='memory', choices=('auto','managed','external'),default='auto',
                        help='托管 Memory 子进程，或使用已配置的外部 Memory 服务')
    args = parser.parse_args()
    url = f'http://127.0.0.1:{args.port}'
    with shutdown_on_term(), local_memory(args.data or os.getenv('ARTORIAS_DATA','data'), args.memory, runtime_url=url):
        timer = None
        if not args.no_browser:
            timer = threading.Timer(0.8, lambda: webbrowser.open(url))
            timer.daemon = True
            timer.start()
        try:
            uvicorn.run(create_app(args.data), host='127.0.0.1', port=args.port)
        finally:
            if timer is not None:
                timer.cancel()
