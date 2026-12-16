"""One policy for explicit navigation, embedded frames and page dependencies."""
from enum import Enum
from urllib.parse import urlsplit

from . import network_guard


class Mode(str, Enum):
    STRICT = 'strict'
    BALANCED = 'balanced'
    OPEN = 'open'


def classify(request):
    if not request.is_navigation_request():
        return 'resource'
    try:
        frame = request.frame
        return 'navigation' if frame == frame.page.main_frame else 'frame'
    except Exception:
        # Popups and early navigations can precede creation of a Frame.
        return 'navigation'


async def check_public(site):
    url = urlsplit(site)
    if url.scheme != 'https':
        raise ValueError('restricted_network')
    try:
        await network_guard.resolve(url.hostname, url.port if url.port is not None else 443)
    except (OSError, TimeoutError) as exc:
        raise ValueError('browser_dns_failed') from exc


def decide(mode, kind, authorized, trusted_page):
    if mode == Mode.STRICT:
        return 'allow' if authorized else 'deny'
    if kind == 'navigation':
        return 'allow' if authorized or mode == Mode.OPEN else 'ask'
    if kind in ('frame', 'resource') and trusted_page:
        return 'allow'
    return 'deny'
