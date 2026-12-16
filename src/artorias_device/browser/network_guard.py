"""Check actual HTTPS tunnel destinations without reading TLS or buffering media."""
import asyncio
import ipaddress
import socket
from contextlib import suppress
from urllib.parse import urlsplit


def normalized(value):
    ip = ipaddress.ip_address(value.split('%')[0])
    return getattr(ip, 'ipv4_mapped', None) or ip


def public(value):
    ip = normalized(value)
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and not ip.is_loopback and not ip.is_link_local and not ip.is_unspecified
            and not getattr(ip, 'is_site_local', False)
            and not getattr(ip, 'sixtofour', None) and not getattr(ip, 'teredo', None)
            and not (ip.version == 4 and ip in ipaddress.ip_network('192.0.0.0/24')))


def local_addresses():
    import psutil
    return {normalized(a.address) for entries in psutil.net_if_addrs().values()
            for a in entries if a.family in (socket.AF_INET, socket.AF_INET6)}


async def resolve(host, port):
    if not host or not port or '%' in host or host.rstrip('.').lower().endswith(('.local', '.localhost')):
        raise ValueError('restricted_network')
    async with asyncio.timeout(8):
        records, local = await asyncio.gather(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            asyncio.to_thread(local_addresses))
    addresses = list(dict.fromkeys(normalized(record[4][0]) for record in records))
    if not addresses or any(ip in local or not public(str(ip)) for ip in addresses):
        raise ValueError('restricted_network')
    return [str(ip) for ip in addresses]


async def check_proxy_target(site, proxy):
    """Check the browser destination, never resolve a proxy-routed hostname locally."""
    url = urlsplit(site)
    host = (url.hostname or '').rstrip('.').lower()
    if (url.scheme != 'https' or not host or url.port == 0 or '%' in host
            or host == 'localhost' or host.endswith(('.local', '.localhost'))):
        raise ValueError('restricted_network')
    try:
        ip = normalized(host)
    except ValueError:
        # Chromium canonicalizes non-standard numeric hosts. Do not send
        # ambiguous numeric forms or unqualified local names to the proxy.
        if '.' not in host or all(part.isdigit() or part.startswith('0x') for part in host.split('.')):
            raise ValueError('restricted_network') from None
    else:
        if not public(str(ip)) or ip in await asyncio.to_thread(local_addresses):
            raise ValueError('restricted_network')
        return
    # The original Playwright bypass list still controls routing. Only do
    # local DNS checks for matching direct destinations.
    for entry in proxy.get('bypass', '').lower().split(','):
        rule = entry.strip().strip('.')
        if rule and (host == rule or host.endswith('.' + rule)):
            try:
                await resolve(host, url.port or 443)
            except (OSError, TimeoutError) as exc:
                raise ValueError('browser_dns_failed') from exc
            return


async def relay(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


class TunnelGuard:
    """Direct mode only. Dial the checked numeric address."""
    def __init__(self):
        self.tasks = set()
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, '127.0.0.1', 0, limit=16384)
        port = self.server.sockets[0].getsockname()[1]
        return {'server': f'http://127.0.0.1:{port}', 'bypass': '<-loopback>'}

    def stop(self):
        if self.server:
            self.server.close()
        for task in tuple(self.tasks):
            task.cancel()

    async def connect(self, ip, port):
        return await asyncio.open_connection(ip, port)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        pipes = []
        remote = None
        try:
            async with asyncio.timeout(15):
                headers = await reader.readuntil(b'\r\n\r\n')
                method, authority, _ = headers.split(b'\r\n', 1)[0].decode('ascii').split()
                if method != 'CONNECT' or any(ch in authority for ch in '/?#@\\'):
                    return
                target = urlsplit('https://' + authority)
                addresses = await resolve(target.hostname, target.port)
                for ip in addresses:
                    try:
                        peer, remote = await self.connect(ip, target.port)
                        break
                    except OSError:
                        continue
                if remote is None:
                    return
                writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                await writer.drain()
            pipes = [asyncio.create_task(relay(reader, remote)), asyncio.create_task(relay(peer, writer))]
            await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
        except Exception:
            if remote is None:
                with suppress(Exception):
                    writer.write(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n')
        finally:
            writer.close()
            if remote:
                remote.close()
            for pipe in pipes:
                pipe.cancel()
            self.tasks.discard(task)
            await asyncio.gather(*pipes, return_exceptions=True)
