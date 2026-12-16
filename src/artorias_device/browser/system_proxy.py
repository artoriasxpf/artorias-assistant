"""Read the effective macOS web proxy when a browser context is created."""
import ctypes
import ipaddress
import plistlib
import sys
from urllib.parse import urlsplit


def macos_proxy_settings():
    cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    config = ctypes.CDLL('/System/Library/Frameworks/SystemConfiguration.framework/SystemConfiguration')
    ref = ctypes.c_void_p
    config.SCDynamicStoreCopyProxies.argtypes = [ref]
    config.SCDynamicStoreCopyProxies.restype = ref
    cf.CFPropertyListCreateData.argtypes = [ref, ref, ctypes.c_long, ctypes.c_ulong, ref]
    cf.CFPropertyListCreateData.restype = ref
    cf.CFDataGetBytePtr.argtypes = [ref]
    cf.CFDataGetBytePtr.restype = ref
    cf.CFDataGetLength.argtypes = [ref]
    cf.CFDataGetLength.restype = ctypes.c_long
    cf.CFRelease.argtypes = [ref]
    cf.CFRelease.restype = None

    settings = config.SCDynamicStoreCopyProxies(None)
    if not settings:
        return {}
    try:
        data = cf.CFPropertyListCreateData(None, settings, 200, 0, None)  # Binary plist format.
        if not data:
            raise ValueError('Could not read the macOS proxy settings')
        try:
            return plistlib.loads(ctypes.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data)))
        finally:
            cf.CFRelease(data)
    finally:
        cf.CFRelease(settings)


def system_browser_proxy(exact_origins=()):
    if sys.platform != 'darwin':
        return None
    settings = macos_proxy_settings()
    if settings.get('ProxyAutoConfigEnable') or settings.get('ProxyAutoDiscoveryEnable'):
        raise ValueError('Browser system proxy does not yet support PAC or automatic proxy discovery')
    # External browser requests use HTTPS. Plain HTTP is only allowed for loopback.
    if settings.get('HTTPSEnable'):
        protocol, prefix = 'http', 'HTTPS'
    elif settings.get('SOCKSEnable'):
        protocol, prefix = 'socks5', 'SOCKS'
    else:
        return None
    host, port = settings.get(prefix+'Proxy'), settings.get(prefix+'Port')
    if not host or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError('The enabled macOS proxy is missing a valid host or port')
    if ':' in host and not host.startswith('['):
        host = '['+host+']'
    exceptions = []
    networks = []
    for item in settings.get('ExceptionsList', ()):
        if not isinstance(item, str):
            continue
        item = item.strip()
        if '/' in item:
            address, _, prefix_length = item.partition('/')
            if ':' not in address:
                address += '.0' * (3 - address.count('.'))
            try:
                networks.append(ipaddress.ip_network(f'{address}/{prefix_length}', strict=False))
            except ValueError:
                continue
        elif item and '*' not in item.removeprefix('*.'):
            exceptions.append(item.removeprefix('*'))
    # Translate OS exceptions for simple hosts and IP ranges into Playwright's host list.
    # IP origins must be listed exactly in the allowlist, so the destination set is finite.
    for site in exact_origins:
        hostname = urlsplit(site).hostname
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            if settings.get('ExcludeSimpleHostnames') and '.' not in hostname:
                exceptions.append(hostname)
        else:
            if any(address in network for network in networks):
                exceptions.append(f'[{hostname}]' if address.version == 6 else hostname)
    exceptions.extend(('localhost', '127.0.0.1', '[::1]'))
    return {'server': f'{protocol}://{host}:{port}', 'bypass': ','.join(dict.fromkeys(exceptions))}
