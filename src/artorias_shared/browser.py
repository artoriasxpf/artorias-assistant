"""Browser origins and failures shared by the device and runtime."""

from urllib.parse import urlsplit


def origin(url):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username is not None or p.password is not None or '\\' in p.netloc:
        raise ValueError('Only HTTP(S) URLs without credentials are allowed')
    if p.scheme == 'http' and p.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('Plain HTTP is only supported on loopback')
    host = '['+p.hostname+']' if ':' in p.hostname else p.hostname
    port = p.port
    if port is not None and port != (443 if p.scheme == 'https' else 80):
        host += ':'+str(port)
    return p.scheme+'://'+host


class BrowserError(ValueError):
    pass


class BrowserActionStopped(BrowserError):
    """An action that needs a fresh observation or reconciliation."""

    def __init__(self, reason, notice, *, execution_status='not_executed'):
        super().__init__(f'{reason}; {notice}')
        self.reason = reason
        self.notice = notice
        self.execution_status = execution_status
