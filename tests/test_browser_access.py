import asyncio
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import pytest

from artorias_device.browser import network_guard as guard
from artorias_device.browser.access_policy import Mode, decide
from artorias_device.browser.driver import BrowserDriver, BrowserError


@pytest.mark.parametrize('ip', ['127.0.0.1','10.1.1.1','172.16.1.5','192.168.1.1',
    '169.254.169.254','::1','::ffff:127.0.0.1','fc00::1','fe80::1','224.0.0.1','100.64.0.1','0.0.0.0'])
def test_restricted(ip):
    assert not guard.public(ip)


def test_modes_and_dns(tmp_path):
    assert decide(Mode.STRICT,'resource',False,True)=='deny'
    assert decide(Mode.BALANCED,'frame',False,True)=='allow'
    assert decide(Mode.OPEN,'resource',False,False)=='deny'
    assert decide(Mode.OPEN,'navigation',False,False)=='allow'
    assert decide(Mode.BALANCED,'navigation',False,True)=='ask'
    async def run():
        with patch.object(guard, 'local_addresses', return_value={guard.normalized('8.8.8.8')}), \
             patch.object(asyncio.get_running_loop(),'getaddrinfo',new=AsyncMock()) as dns:
            for ips in [('1.1.1.1','127.0.0.1'), ('8.8.8.8',), ()]:
                dns.return_value=[(0,0,0,0,(ip,443)) for ip in ips]
                with pytest.raises(ValueError,match='restricted'):
                    await guard.resolve('host.test',443)
            dns.return_value=[(0,0,0,0,('1.1.1.1',443))]
            driver=BrowserDriver(tmp_path,[],mode='balanced')
            assert await driver.navigation_approval(('s','r','u'),'https://new.test/a')=='https://new.test'
            with pytest.raises(BrowserError,match='approval'):
                await driver.open(('s','r','u'),'https://new.test',approved_origin='https://other.test')
    asyncio.run(run())


def test_real_cross_origin_media(tmp_path,monkeypatch):
    """Only test hostnames resolve to the fixture. Other destinations fail closed."""
    from test_browser_use import browser
    if not shutil.which('openssl'):
        pytest.skip('needs openssl')
    driver=browser(tmp_path,'https://site.test')
    driver.mode=Mode.BALANCED
    cert=tmp_path/'cert.pem'
    key=tmp_path/'key.pem'
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-subj','/CN=site.test',
                    '-keyout',str(key),'-out',str(cert),'-days','1'],capture_output=True,check=True)
    video = tmp_path/'fixture.webm'
    if shutil.which('ffmpeg') and b'libvpx ' in subprocess.check_output(
            ['ffmpeg','-hide_banner','-encoders'], stderr=subprocess.DEVNULL):
        subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','testsrc2=size=160x90:rate=10',
                        '-t','2','-c:v','libvpx',str(video)],check=True)
    hits=[]
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.command,self.path,self.headers.get('Range')))
            if self.path=='/':
                body=f"""<body>site<iframe src="{cdn}/embed"></iframe>
                <script>fetch('{cdn}/api',{{method:'POST',body:'test'}}).then(r=>r.text()).then(v=>document.title=v);
                fetch('{cdn}/hop',{{headers:{{Range:'bytes=0-3'}}}}).then(r=>r.text()).then(v=>document.body.dataset.chunk=v);
                fetch('{cdn}/blocked').catch(()=>document.body.dataset.blocked='yes')</script></body>""".encode()
            elif self.path=='/fixture.webm':
                body=video.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type','video/webm')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            elif self.path=='/large':
                body=b'x'*32_000_001
            elif self.path in ('/hop','/blocked'):
                self.send_response(302)
                self.send_header('Location',cdn+'/chunk' if self.path=='/hop' else f'https://127.0.0.1:{port}/private')
                self.send_header('Access-Control-Allow-Origin','*')
                self.end_headers()
                return
            else:
                body=b'data'
            self.send_response(206 if self.path=='/chunk' else 200)
            self.send_header('Content-Type','text/html')
            self.send_header('Access-Control-Allow-Origin','*')
            self.send_header('Content-Length',str(len(body)))
            if self.path=='/chunk':
                self.send_header('Content-Range','bytes 0-3/100')
            self.end_headers()
            self.wfile.write(body)
        do_POST=do_GET
        def log_message(self,*args):
            pass

    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    port=server.server_port
    site,cdn=[f'https://{name}.test:{port}' for name in ('site','cdn')]
    driver.origins=frozenset([site])
    tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert,key)
    server.socket=tls.wrap_socket(server.socket,server_side=True)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    async def resolve(host,destination):
        if host in ('site.test','cdn.test') and destination==port:
            return ['127.0.0.1']
        raise ValueError('restricted_network')
    monkeypatch.setattr(guard,'resolve',resolve)
    monkeypatch.setattr('artorias_device.browser.driver.system_browser_proxy',lambda *_:None)
    from playwright.async_api import BrowserType
    launch=BrowserType.launch_persistent_context
    async def fixture_launch(self,*args,**kwargs):
        return await launch(self,*args,ignore_https_errors=True,**kwargs)
    monkeypatch.setattr(BrowserType,'launch_persistent_context',fixture_launch)
    scope=('s','r','u')
    async def run():
        try:
            obs=await driver.open(scope,site+'/')
            page=driver.sessions[scope].tabs[obs['tab_id']].page
            await page.wait_for_function("document.title==='data' && document.body.dataset.chunk==='data' && document.body.dataset.blocked==='yes'",timeout=6000)
            assert ('POST','/api',None) in hits
            assert ('GET','/chunk','bytes=0-3') in hits
            assert ('GET','/embed',None) in hits
            assert all(path!='/private' for _,path,_ in hits)
            if video.exists():
                await page.evaluate("""async url => {
                    const video = document.createElement('video');
                    video.muted = true;
                    document.body.append(video);
                    video.src = url;
                    await video.play();
                }""",cdn+'/fixture.webm')
                await page.wait_for_function("document.querySelector('video').currentTime > 0.3",timeout=5000)
            size=await page.evaluate('async url => (await (await fetch(url)).arrayBuffer()).byteLength',cdn+'/large')
            assert size==32_000_001
            from playwright.async_api import Error
            with pytest.raises(Error):
                await page.goto(cdn+'/unauthorized',timeout=5000)
            assert all(path!='/unauthorized' for _,path,_ in hits)
            assert await driver.navigation_approval(scope,cdn)==cdn
            await driver.open(scope,cdn+'/next',approved_origin=cdn)
            assert await driver.navigation_approval(scope,cdn) is None
            assert await driver.navigation_approval(('s','r','other'),cdn)==cdn
        finally:
            await driver.close()
    try:
        asyncio.run(run())
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize('decision', ['approve', 'reject'])
def test_new_site_approval(tmp_path,monkeypatch,decision):
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.permissions import tool_call
    from artorias_local_app import browser_service as tools
    driver=BrowserDriver(tmp_path, [], mode='balanced')
    driver.open=AsyncMock(return_value={'ok':True})
    service=tools.BrowserService(Store(tmp_path/'app.sqlite'),driver)
    run=dict(session='s',id='r',unit_id='u')
    monkeypatch.setattr(service,'assert_live',lambda run:None)
    monkeypatch.setattr(guard,'resolve',AsyncMock(return_value=['1.1.1.1']))
    payloads=[]
    def answer(payload):
        payloads.append(payload)
        return decision
    monkeypatch.setattr(tools,'interrupt',answer)
    opener=next(t for t in service.tools(run,None,None) if t.name=='browser_open')
    token=tool_call.set('open')
    try:
        url='https://other.test/index?token=secret'
        result=asyncio.run(opener.ainvoke({'url':url}))
        assert 'secret' not in str(payloads) and len(payloads)==1
        if decision=='approve':
            driver.open.assert_awaited_once_with(('s','r','u'),url,approved_origin='https://other.test')
        else:
            assert result['rejected']
            driver.open.assert_not_awaited()
        with pytest.raises(ValueError,match='changed'):
            asyncio.run(opener.ainvoke({'url':url+'2'}))
    finally:
        tool_call.reset(token)


def test_connect_guard_rejects_localhost_and_private_dns():
    pytest.importorskip('psutil')
    async def run():
        tunnel=guard.TunnelGuard()
        tunnel.connect=AsyncMock()
        options=await tunnel.start()
        port=int(options['server'].rsplit(':',1)[1])
        try:
            for authority in ('127.0.0.1:443','[::1]:443','192.168.1.1:443','169.254.169.254:443'):
                reader,writer=await asyncio.open_connection('127.0.0.1',port)
                writer.write(f'CONNECT {authority} HTTP/1.1\r\n\r\n'.encode())
                await writer.drain()
                assert b'403' in await reader.readline()
                writer.close()
                await writer.wait_closed()
            tunnel.connect.assert_not_called()
        finally:
            tunnel.stop()
    asyncio.run(run())


@pytest.mark.parametrize('mode', list(Mode))
@pytest.mark.parametrize('protocol', ['http', 'socks5'])
def test_browser_preserves_proxy_hostname(tmp_path, monkeypatch, mode, protocol):
    """A loopback proxy records the real wire request and declines the connection."""
    from test_browser_use import browser
    driver = browser(tmp_path, 'https://site.test')
    driver.mode = mode
    targets = []
    dns = AsyncMock(side_effect=AssertionError('unexpected local DNS'))
    monkeypatch.setattr(guard, 'resolve', dns)

    async def record(reader, writer):
        try:
            if protocol == 'http':
                raw = await reader.readuntil(b'\r\n\r\n')
                targets.append(raw.split(b' ')[1].decode())
                writer.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
            else:
                _, count = await reader.readexactly(2)
                await reader.readexactly(count)
                writer.write(b'\x05\x00')
                await writer.drain()
                header = await reader.readexactly(4)
                if header[3] != 3:
                    return
                length = (await reader.readexactly(1))[0]
                name = (await reader.readexactly(length)).decode()
                port = int.from_bytes(await reader.readexactly(2), 'big')
                targets.append(f'{name}:{port}')
                writer.write(b'\x05\x02\x00\x01' + bytes(6))
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def run():
        listener = await asyncio.start_server(record, '127.0.0.1', 0)
        port = listener.sockets[0].getsockname()[1]
        config = {'server': f'{protocol}://127.0.0.1:{port}', 'bypass': 'localhost,.direct.test'}
        monkeypatch.setattr('artorias_device.browser.driver.system_browser_proxy', lambda *_: config)
        scope = ('s','r','u')
        async with listener:
            try:
                if protocol == 'http':
                    assert (await driver.open(scope, 'https://site.test/'))['http_status'] == 403
                else:
                    with pytest.raises(BrowserError, match='browser_navigation_failed'):
                        await driver.open(scope, 'https://site.test/')
                assert 'site.test:443' in targets
                assert driver.sessions[scope].guard is None
                dns.assert_not_awaited()
                if mode == Mode.BALANCED:
                    assert await driver.navigation_approval(scope,'https://other.test') == 'https://other.test'
            finally:
                await driver.close()
    asyncio.run(run())


def test_proxy_checks_target_without_resolving_proxy_endpoint():
    proxy = {'server':'http://127.0.0.1:8119','bypass':'localhost,.direct.test,example.org'}
    async def run():
        with patch.object(guard,'resolve',new=AsyncMock()) as dns:
            for host in ['localhost','a.local','127.0.0.1','192.168.1.1','[::1]','127.1','169.254.169.254']:
                with pytest.raises(ValueError,match='restricted_network'):
                    await guard.check_proxy_target('https://'+host,proxy)
            await guard.check_proxy_target('https://cdn.test',proxy)
            dns.assert_not_awaited()
            await guard.check_proxy_target('https://assets.direct.test',proxy)
            dns.assert_awaited_once_with('assets.direct.test',443)
            dns.side_effect = ValueError('restricted_network')
            with pytest.raises(ValueError,match='restricted_network'):
                await guard.check_proxy_target('https://example.org',proxy)
    asyncio.run(run())
