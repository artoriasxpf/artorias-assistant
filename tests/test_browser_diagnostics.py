import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from artorias_device.browser.driver import BrowserDriver, BrowserError, DIALOG_SELECTOR
from artorias_device.browser.system_proxy import system_browser_proxy
from artorias_shared.browser import BrowserActionStopped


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

    async def observed_page(self, elements, dialogs=()):
        page = Mock(url=URL, is_closed=Mock(return_value=False),
                    title=AsyncMock(return_value='Page'), wait_for_timeout=AsyncMock())
        page.mouse.wheel = AsyncMock()
        body = Mock(evaluate=AsyncMock(return_value='Initial text'))
        page.locator.return_value = body
        page.query_selector_all = AsyncMock(side_effect=lambda selector: dialogs if selector==DIALOG_SELECTOR else elements)
        context, _ = self.context([page])
        self.launch.return_value = context
        session = await self.driver._session(SCOPE, create=True)
        tab = next(iter(session.tabs.values()))
        observation = await self.driver.observe(SCOPE, tab.ref)
        return page, body, tab, observation

    def button(self, name):
        state = dict(role='button', name=name, type='', tag='button', disabled=False, sensitive=False,
                     position=[0, 0, 100, 30], href='', form='', options=[])
        return Mock(evaluate=AsyncMock(side_effect=lambda _: dict(state)), click=AsyncMock()), state

    async def test_click_and_scroll_allow_unrelated_page_changes(self):
        button, state = self.button('Pause')
        elements = [button]
        page, body, tab, observation = await self.observed_page(elements)
        await self.driver.describe_target(SCOPE, tab.ref, observation['observation_id'], 'e1')
        elements.append(self.button('New suggestion')[0])
        body.evaluate.return_value = '0:02 / 33:24'
        state['position'] = [0, 160, 100, 30]
        clicked = await self.driver.act(SCOPE, 'click', tab.ref, observation['observation_id'], 'e1')
        button.click.assert_awaited_once_with(timeout=3000)

        body.evaluate.return_value = 'Tooltip appeared'
        scrolled = await self.driver.act(SCOPE, 'scroll', tab.ref, clicked['observation']['observation_id'], amount=-600)
        page.mouse.wheel.assert_awaited_once_with(0, -600)
        self.assertEqual(scrolled['observation']['text'], 'Tooltip appeared')

    async def test_changed_target_is_refused_after_approval_and_returns_a_new_observation(self):
        from artorias_runtime.permissions import tool_call
        from artorias_runtime.storage.sqlite import Store
        from artorias_local_app.browser_service import BrowserService

        button, state = self.button('Open link')
        state['href'] = URL+'old?private=one'
        _, _, tab, observation = await self.observed_page([button])
        service = BrowserService(Store(self.driver.root/'runtime.sqlite'), self.driver)
        run = dict(session=SCOPE[0], id=SCOPE[1], unit_id=SCOPE[2], task_id='task', task_step_id='step')
        tool = next(tool for tool in service.tools(run, None, Mock()) if tool.name=='browser_click')

        def approve(_):
            state['href'] = URL+'old?private=two'
            return 'approve'

        token = tool_call.set('call')
        try:
            with patch.object(service, 'assert_live'), patch('artorias_local_app.browser_service.interrupt', side_effect=approve):
                result = await tool.ainvoke(dict(tab_id=tab.ref, observation_id=observation['observation_id'], element_ref='e1'))
        finally:
            tool_call.reset(token)
        button.click.assert_not_awaited()
        self.assertEqual(result['execution_status'], 'not_executed')
        self.assertEqual(result['reason'], 'stale_target')
        self.assertNotEqual(result['observation']['observation_id'], observation['observation_id'])
        self.assertNotIn('private=', str(result))

    async def test_scroll_requires_the_same_page(self):
        page, _, tab, observation = await self.observed_page([])
        page.url = URL+'?different=1'
        with self.assertRaisesRegex(BrowserActionStopped, 'page_navigated'):
            await self.driver.act(SCOPE, 'scroll', tab.ref, observation['observation_id'], amount=-600)
        page.mouse.wheel.assert_not_awaited()

    async def test_active_dialog_controls_are_observed_before_the_background(self):
        close, _ = self.button('Close')
        dialog = Mock(evaluate=AsyncMock(return_value=True), query_selector_all=AsyncMock(return_value=[close]))
        background = [self.button(f'Button {i}')[0] for i in range(85)]
        _, _, _, observation = await self.observed_page(background, [dialog])
        self.assertTrue(observation['dialog_open'])
        self.assertTrue(observation['truncated'])
        self.assertEqual(observation['elements'][0]['name'], 'Close')
        self.assertTrue(observation['elements'][0]['in_dialog'])

    async def test_click_timeout_preserves_the_safe_phase_and_dispatch_status(self):
        button, _ = self.button('Share')
        _, _, tab, observation = await self.observed_page([button])
        for trace, reason, status in [
            ('attempting click action\n - <div token="secret"> intercepts pointer events',
             'target_obscured', 'not_executed'),
            ('attempting click action\n - element is not stable', 'target_unstable', 'not_executed'),
            ('attempting click action\n - performing click action\n - waiting for scheduled navigations to finish',
             'click_navigation_timeout', 'unknown'),
            ('', 'click_timeout', 'unknown'),
        ]:
            with self.subTest(reason=reason):
                button.click.side_effect = TimeoutError('ElementHandle.click: Timeout 3000ms exceeded.\nCall log:\n - '+trace)
                with self.assertRaises(BrowserActionStopped) as error:
                    await self.driver.act(SCOPE, 'click', tab.ref, observation['observation_id'], 'e1')
                self.assertEqual(error.exception.reason, reason)
                self.assertEqual(error.exception.execution_status, status)
                self.assertNotIn('secret', str(error.exception))
                observation = await self.driver.observe(SCOPE, tab.ref)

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
        from artorias_local_app.browser_service import BrowserService, Transfer

        store = Store(self.driver.root/'app.sqlite')
        service = BrowserService(store, self.driver)
        args = Transfer(tab_id='tab', observation_id='obs', element_ref='e1', path='file.txt')
        run = dict(session=SCOPE[0], id=SCOPE[1], unit_id=SCOPE[2])

        async def failed():
            raise BrowserError('download_too_large')

        with service.state.transaction() as db:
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
