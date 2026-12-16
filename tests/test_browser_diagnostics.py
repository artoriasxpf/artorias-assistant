import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from artorias_device.browser.driver import BrowserDriver, BrowserError
from artorias_device.browser.system_proxy import system_browser_proxy


URL = 'https://example.test/'
SCOPE = ('session', 'run', 'unit')


class BrowserDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.driver = BrowserDriver(self.root.name, [URL])
        self.addAsyncCleanup(self.driver.close)
        resolver = patch('artorias_device.browser.driver.system_browser_proxy', return_value=None)
        public = patch('artorias_device.browser.driver.check_public', new=AsyncMock())
        public.start()
        self.addCleanup(public.stop)
        self.resolve_proxy = resolver.start()
        self.addCleanup(resolver.stop)
        self.playwright = Mock(stop=AsyncMock())
        self.launch = AsyncMock()
        self.playwright.chromium.launch_persistent_context = self.launch
        self.driver._playwright = self.playwright

    def context(self, pages=()):
        handlers = {}
        context = Mock(pages=pages, route=AsyncMock(), route_web_socket=AsyncMock(),
                       close=AsyncMock(), on=Mock(side_effect=handlers.__setitem__))
        return context, handlers

    async def test_session_state_and_concurrent_creation(self):
        self.assertEqual((await self.driver.tabs(SCOPE))['state'], 'not_created')
        self.launch.assert_not_awaited()
        with self.assertRaisesRegex(BrowserError, 'browser_session_not_created'):
            await self.driver.observe(SCOPE, 'old-tab')

        first, handlers = self.context()
        second, _ = self.context()
        self.launch.side_effect = [first, second]
        left, right = await asyncio.gather(
            self.driver._session(SCOPE, create=True), self.driver._session(SCOPE, create=True))
        self.assertIs(left, right)
        self.launch.assert_awaited_once()
        self.assertNotIn('proxy', self.launch.await_args.kwargs)
        self.assertEqual((await self.driver.tabs(SCOPE))['state'], 'ready')

        handlers['close']()
        self.assertEqual((await self.driver.tabs(SCOPE))['state'], 'disconnected')
        with self.assertRaisesRegex(BrowserError, 'browser_session_disconnected'):
            await self.driver.observe(SCOPE, 'old-tab')
        reopened = await self.driver._session(SCOPE, create=True)
        self.assertIs(reopened.context, second)
        self.assertFalse(left.root.exists())

    async def test_navigation_preserves_the_actual_network_reason(self):
        page = Mock(url='about:blank', close=AsyncMock(side_effect=RuntimeError('closed')))
        page.main_frame.page = page
        context, _ = self.context([page])
        self.launch.return_value = context
        request = Mock(url=URL+'?token=private', method='GET', frame=page.main_frame,
                       is_navigation_request=Mock(return_value=True))
        route = Mock(request=request, abort=AsyncMock(),
                     fetch=AsyncMock(side_effect=RuntimeError('getaddrinfo ENOTFOUND '+request.url)))

        async def goto(*args, **kwargs):
            await context.route.call_args.args[1](route)
            raise RuntimeError('Page.goto: net::ERR_FAILED at '+request.url)

        page.goto = goto
        with self.assertRaisesRegex(BrowserError, 'browser_navigation_failed; upstream request: ENOTFOUND') as error:
            await self.driver.open(SCOPE, request.url)
        self.assertNotIn('private', str(error.exception))
        route.abort.assert_awaited_once()

    async def test_setup_failure_releases_profile(self):
        context, _ = self.context()
        context.route.side_effect = RuntimeError('cannot configure routing')
        self.launch.return_value = context
        with self.assertRaisesRegex(BrowserError, 'browser_setup_failed'):
            await self.driver._session(SCOPE, create=True)
        context.close.assert_awaited_once()
        self.assertEqual(list(self.driver.root.iterdir()), [])
        self.assertEqual((await self.driver.tabs(SCOPE))['state'], 'not_created')

    async def test_launch_permission_failure_has_a_safe_reason(self):
        self.launch.side_effect = RuntimeError(
            '[err] [FATAL:mach_port_rendezvous_mac.cc] Permission denied (/private/profile)')
        with self.assertRaisesRegex(BrowserError, 'macOS denied Chromium access to its Mach port') as error:
            await self.driver._session(SCOPE, create=True)
        self.assertNotIn('/private/profile', str(error.exception))
        self.assertEqual(list(self.driver.root.iterdir()), [])

    async def test_failed_download_retains_its_reason(self):
        from artorias_runtime.permissions import fingerprint, tool_call
        from artorias_runtime.storage.sqlite import Store
        from artorias_runtime.tools.browser import BrowserService, Transfer

        store = Store(self.driver.root/'app.sqlite')
        service = BrowserService(store, self.driver)
        args = Transfer(tab_id='tab', observation_id='obs', element_ref='e1', path='file.txt')
        run = dict(session=SCOPE[0], id=SCOPE[1], unit_id=SCOPE[2])

        async def failed():
            raise BrowserError('download_too_large')

        with store.tx() as db:
            db.execute('''INSERT INTO browser_download_jobs
                       (id,session_id,run_id,unit_id,call_id,intent_hash,status,result)
                       VALUES(?,?,?,?,?,?,?,?)''',
                       ('download', *SCOPE, 'call', fingerprint(args.model_dump()), 'running', None))
        task = asyncio.create_task(failed())
        self.driver.jobs['download'] = (SCOPE, task)
        await asyncio.wait({task})
        token = tool_call.set('call')
        try:
            receipt = await service.download(run, None, args)
            self.assertEqual(receipt['effect_status'], 'unknown')
            self.assertEqual(receipt['reason'], 'download_too_large')
            self.assertEqual(await service.download(run, None, args), receipt)
        finally:
            tool_call.reset(token)

    async def test_new_context_uses_current_system_proxy(self):
        first, _ = self.context()
        second, _ = self.context()
        self.launch.side_effect = [first, second]
        await self.driver._session(SCOPE, create=True)
        self.assertNotIn('proxy', self.launch.await_args.kwargs)

        proxy = {'server': 'http://127.0.0.1:8118', 'bypass': 'localhost,127.0.0.1,[::1]'}
        self.resolve_proxy.return_value = proxy
        await self.driver._session(('session', 'run', 'other-unit'), create=True)
        self.assertEqual(self.launch.await_args.kwargs['proxy'], proxy)

    def test_macos_fixed_proxy_and_automatic_proxy_configuration(self):
        settings = {'HTTPSEnable': 1, 'HTTPSProxy': '127.0.0.1', 'HTTPSPort': 8118,
                    'ExceptionsList': ['*.local', 'intranet.example.test', '10/8'], 'ExcludeSimpleHostnames': 1}
        with patch('artorias_device.browser.system_proxy.sys.platform', 'darwin'):
            with patch('artorias_device.browser.system_proxy.macos_proxy_settings', return_value=settings):
                self.assertEqual(system_browser_proxy(['https://intranet', 'https://10.42.0.1']), {
                    'server': 'http://127.0.0.1:8118',
                    'bypass': '.local,intranet.example.test,intranet,10.42.0.1,localhost,127.0.0.1,[::1]',
                })
                settings['ProxyAutoConfigEnable'] = 1
                with self.assertRaisesRegex(ValueError, 'PAC'):
                    system_browser_proxy()

    def test_wildcard_origin_respects_the_host_boundary_and_port(self):
        driver = BrowserDriver(self.root.name, ['https://example.test', 'https://*.media.example.test',
                                               'https://*.other.test:8443'])
        for url in ['https://example.test/', 'https://cdn.media.example.test/',
                    'https://one.two.media.example.test:443/', 'https://cdn.other.test:8443/']:
            self.assertEqual(driver.check(url), url)
        for url in ['https://media.example.test/', 'https://cdn.media.example.test.evil.test/',
                    'https://other.test:8443/', 'https://cdn.other.test/', 'https://cdn.media.example.test:0/']:
            with self.assertRaisesRegex(BrowserError, 'origin_not_allowed'):
                driver.check(url)
        for value in ['https://*', 'https://*.test', 'https://cdn.*.test', 'http://*.example.test',
                      'https://*.example.test/path']:
            with self.assertRaisesRegex(ValueError, 'wildcard origins'):
                BrowserDriver(self.root.name, [value])

    async def test_network_route_enforces_the_wildcard_boundary(self):
        driver = BrowserDriver(self.root.name, ['https://*.example.test'])
        driver._playwright = self.playwright
        self.addAsyncCleanup(driver.close)
        context, _ = self.context()
        self.launch.return_value = context
        await driver._session(SCOPE, create=True)
        handler = context.route.call_args.args[1]
        response = Mock(status=200, headers={}, body=AsyncMock(return_value=b'ok'), dispose=AsyncMock())
        request = Mock(url='https://cdn.example.test/', method='GET',
                       is_navigation_request=Mock(return_value=False))
        route = Mock(request=request, fetch=AsyncMock(return_value=response), fulfill=AsyncMock(), abort=AsyncMock())
        await handler(route)
        route.fetch.assert_awaited_once_with(max_redirects=0, timeout=15000)
        route.fulfill.assert_awaited_once()

        request.url = 'https://cdn.example.test.evil.test/'
        route.fetch.reset_mock()
        await handler(route)
        route.abort.assert_awaited_once()
        route.fetch.assert_not_awaited()
