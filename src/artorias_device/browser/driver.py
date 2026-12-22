"""Owned browser contexts and short-lived observations, independent of the LLM."""
import asyncio
import hashlib
import ipaddress
import json
import re
import secrets
import shutil
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urljoin

from artorias_shared.browser import BrowserActionStopped, BrowserError, origin

from .visual import InputState, gesture, pixels
from .access_policy import Mode, check_public, classify, decide
from .network_guard import TunnelGuard, check_proxy_target
from .system_proxy import system_browser_proxy

MAX_ELEMENTS = 80
MAX_TEXT = 6000
MAX_DOWNLOAD = 32_000_000
NETWORK_ERROR = re.compile(
    r'\b(?:net::ERR_[A-Z0-9_]+|ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|'
    r'EHOSTUNREACH|ENETUNREACH|CERT_HAS_EXPIRED|UNABLE_TO_VERIFY_LEAF_SIGNATURE|'
    r'SELF_SIGNED_CERT_IN_CHAIN|DEPTH_ZERO_SELF_SIGNED_CERT)\b'
)
DOMAIN_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
ANSI_STYLE = re.compile(r'\x1b\[[0-9;]*m')
SELECTOR = 'a[href],button,input:not([type=hidden]),textarea,select,[role=button],[role=link],[role=checkbox],[role=combobox],[role=textbox],[role=slider],[contenteditable=true]'
DIALOG_SELECTOR = 'dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]'
VISIBLE_DIALOG = """e => {
 const r=e.getBoundingClientRect(), s=getComputedStyle(e);
 if (!r.width || !r.height || s.visibility!=='visible' || s.opacity==='0'
     || e.closest('[aria-hidden="true"],[inert]')) return false;
 const x=(Math.max(0,r.left)+Math.min(innerWidth,r.right))/2;
 const y=(Math.max(0,r.top)+Math.min(innerHeight,r.bottom))/2;
 const root=e.getRootNode();
 return e.contains(root.elementFromPoint?.(x,y) || document.elementFromPoint(x,y));
}"""
# Never return field values. Retain identity metadata privately for stale checks.
ELEMENT = """e => {
 const r=e.getBoundingClientRect(), s=getComputedStyle(e);
 if (!e.isConnected || !r.width || !r.height || s.visibility==='hidden' || s.display==='none') return null;
 const type=(e.getAttribute('type')||'').toLowerCase(), ac=(e.getAttribute('autocomplete')||'').toLowerCase();
 const sensitive=type==='password'||/password|one-time-code|cc-|webauthn/.test(ac);
 const tag=e.tagName.toLowerCase();
 const label=(e.getAttribute('aria-label')||Array.from(e.labels||[]).map(x=>x.innerText).join(' ')||e.innerText||e.getAttribute('placeholder')||e.getAttribute('title')||'').trim().slice(0,240);
 const role=e.getAttribute('role')||({a:'link',button:'button',textarea:'textbox',select:'combobox'}[tag]||(tag==='input'?(type==='checkbox'?'checkbox':type==='radio'?'radio':type==='submit'?'button':'textbox'):tag));
 return {tag,role,name:label,type,sensitive,disabled:!!e.disabled||e.getAttribute('aria-disabled')==='true',
 id:e.id,href:e.href||'',form:e.hasAttribute('formaction')?e.formAction:e.form?.action||'',
 target:e.getAttribute('target')||e.getAttribute('formtarget')||e.form?.target||'',
 form_method:e.getAttribute('formmethod')||e.form?.method||'',name_attr:e.getAttribute('name')||'',
 position:[Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)], checked:!!e.checked, options:tag==='select'?Array.from(e.options).slice(0,30).map(o=>({label:o.label.slice(0,120),value:o.value.slice(0,120)})):[]};
}"""


def wildcard_origin(value):
    parsed = urlsplit(value)
    host = parsed.hostname or ''
    port = parsed.port
    labels = host.removeprefix('*.').split('.')
    if (parsed.scheme != 'https' or parsed.path not in ('', '/') or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None or not host.startswith('*.')
            or len(labels) < 2 or not all(DOMAIN_LABEL.fullmatch(label) for label in labels)
            or not any(char.isalpha() for char in labels[-1]) or port == 0):
        raise ValueError('Browser wildcard origins must use https://*.example.com with an optional port')
    return '.'.join(labels), 443 if port is None else port


def safe_url(url):
    try:
        p = urlsplit(url)
        return origin(url)+p.path
    except ValueError:
        return '[blocked URL]'


def ident():
    return secrets.token_urlsafe(18)


def signature(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def failure_reason(exc):
    """Keep the cause without returning Playwright call logs, URLs, or input values."""
    if isinstance(exc, BrowserError):
        return str(exc)
    error_type = type(exc).__name__
    message = str(exc).partition('\n')[0]
    if error_type == 'TimeoutError':
        return 'timed out'
    if error_type == 'TargetClosedError':
        return 'browser or tab closed'
    if error_type == 'ModuleNotFoundError' and getattr(exc, 'name', '') == 'playwright':
        return 'Playwright is missing. Install the browser extra.'
    if "Executable doesn't exist" in message:
        return 'Chromium executable is missing. Install Playwright Chromium or check ARTORIAS_BROWSER_EXECUTABLE.'
    code = NETWORK_ERROR.search(message)
    return code.group() if code else error_type


def click_timeout(exc):
    """Classify only fixed Playwright trace markers, without exposing the trace."""
    _, _, trace = str(exc).partition('\nCall log:')
    trace = ANSI_STYLE.sub('', trace)
    if 'waiting for scheduled navigations to finish' in trace:
        return BrowserActionStopped('click_navigation_timeout', 'Check the current page before retrying.',
                                    execution_status='unknown')
    if 'performing click action' in trace:
        return BrowserActionStopped('click_dispatch_timeout', 'Check the effect before retrying.',
                                    execution_status='unknown')
    if 'attempting click action' in trace and 'LOG TRUNCATED' not in trace:
        blockers = {
            'intercepts pointer events': ('target_obscured', 'Inspect the current dialog or other overlay.'),
            'element is inert': ('target_inert', 'Inspect the current dialog before choosing a target.'),
            'element is not stable': ('target_unstable', 'Wait for the target to settle, then observe again.'),
            'element is outside of the viewport': ('target_outside_viewport', 'Scroll and observe again.'),
            'element is not visible': ('target_not_visible', 'Observe again and choose a visible target.'),
            'element is not enabled': ('element_disabled', 'Wait for the target to become enabled.'),
        }
        for line in reversed(trace.splitlines()):
            for marker, (reason, notice) in blockers.items():
                if line.rstrip().endswith(marker):
                    return BrowserActionStopped(reason, notice)
    return BrowserActionStopped('click_timeout', 'Check the effect before retrying.', execution_status='unknown')


def launch_failure_reason(exc):
    message = str(exc)
    if 'mach_port_rendezvous' in message and 'Permission denied' in message:
        return 'macOS denied Chromium access to its Mach port during startup'
    if 'No usable sandbox' in message:
        return 'Chromium could not initialize its sandbox'
    return failure_reason(exc)


@dataclass
class Tab:
    page: object
    ref: str = field(default_factory=ident)
    observation: dict | None = None
    revision: int = 0
    inputs: InputState = field(default_factory=InputState)
    navigation_issue: str | None = None
    grants: set = field(default_factory=set)


@dataclass
class Session:
    context: object
    root: Path
    tabs: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    write_origin: str | None = None
    handoff: bool = False
    closed: bool = False
    grants: set = field(default_factory=set)
    guard: TunnelGuard | None = None
    system_proxy: dict | None = None
    site_allowed: Callable[[str], bool] | None = None
    cur_site: str | None = None
    cur_attached: bool = False


class BrowserDriver:
    """A dedicated temporary browser profile per work unit, never the user's default."""
    def __init__(self, data, origins, *, mode="strict", headless=True, executable_path=None, chromium_sandbox=True):
        self.root = Path(data).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mode = Mode(mode)
        origins = tuple(origins)
        self.origins = frozenset(origin(item) for item in origins if '*' not in item)
        self.wildcard_origins = frozenset(wildcard_origin(item) for item in origins if '*' in item)
        if self.mode == Mode.STRICT and not (self.origins or self.wildcard_origins):
            raise ValueError('Configure at least one allowed browser origin')
        self.headless, self.executable_path = headless, executable_path
        self.chromium_sandbox = chromium_sandbox
        self.sessions, self.jobs = {}, {}
        self._playwright = None
        self._lock = asyncio.Lock()

    def allows_origin(self, site):
        if site in self.origins:
            return True
        parsed = urlsplit(site)
        port = 443 if parsed.port is None else parsed.port
        return parsed.scheme == 'https' and any(
            parsed.hostname.endswith('.'+domain) and port == allowed_port
            for domain, allowed_port in self.wildcard_origins
        )

    async def _system_proxy(self):
        try:
            return await asyncio.to_thread(system_browser_proxy, self.origins)
        except ValueError as exc:
            raise BrowserError('browser_system_proxy_failed; '+str(exc)) from exc
        except Exception as exc:
            raise BrowserError('browser_system_proxy_failed; '+failure_reason(exc)) from exc

    async def check_network(self, site, proxy):
        # A literal address in the strict allowlist is an explicit local grant.
        if self.mode == Mode.STRICT and site in self.origins:
            host = urlsplit(site).hostname
            if host == 'localhost':
                return
            with suppress(ValueError):
                ipaddress.ip_address(host)
                return
        if proxy:
            await check_proxy_target(site, proxy)
        else:
            await check_public(site)

    async def navigation_approval(self, scope, url):
        site = origin(url)
        if self.mode == Mode.STRICT:
            self.check(url)
        session = self.sessions.get(scope)
        proxy = session.system_proxy if session and not session.closed else await self._system_proxy()
        await self.check_network(site, proxy)
        granted = session and not session.closed and site in session.grants
        if decide(self.mode, 'navigation', self.allows_origin(site) or granted, False) == 'ask':
            return site
        return None

    def check(self, url, grants=()):
        try:
            site = origin(url)
        except ValueError:
            raise BrowserError('invalid_browser_url; use a full HTTPS URL without credentials. HTTP is allowed only on loopback.') from None
        if self.mode != Mode.STRICT and not site.startswith("https://"):
            raise BrowserError("restricted_network")
        if self.mode != Mode.OPEN and site not in grants and not self.allows_origin(site):
            raise BrowserError('origin_not_allowed; the origin must be listed in ARTORIAS_BROWSER_ORIGINS')
        return url

    async def _session(self, scope, *, create=False):
        async with self._lock:
            current = self.sessions.get(scope)
            if current is not None and not current.closed:
                return current
            if not create:
                if current is not None:
                    raise BrowserError('browser_session_disconnected; verify any previous effects, then use browser_open to reconnect')
                raise BrowserError('browser_session_not_created; use browser_open with an allowed URL first')
            if sum(not session.closed for session in self.sessions.values()) >= 4:
                raise BrowserError('browser_capacity; wait for another work unit to release its browser session')
            if current is not None:
                await self._close_scope(scope)
            proxy = await self._system_proxy()
            try:
                if self._playwright is None:
                    from playwright.async_api import async_playwright
                    self._playwright = await async_playwright().start()
                root = Path(tempfile.mkdtemp(prefix='profile-', dir=self.root))
            except Exception as exc:
                raise BrowserError('browser_startup_failed; '+failure_reason(exc)) from exc
            options = dict(headless=self.headless, chromium_sandbox=self.chromium_sandbox,
                           accept_downloads=True, service_workers='block', viewport={'width':1280,'height':800},
                           args=['--disable-quic','--disable-background-networking',
                                 '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'])
            if self.executable_path:
                options['executable_path'] = self.executable_path
            guard = None
            try:
                if proxy:
                    options['proxy'] = proxy
                elif self.mode != Mode.STRICT:
                    guard = TunnelGuard()
                    options['proxy'] = await guard.start()
                context = await self._playwright.chromium.launch_persistent_context(str(root), **options)
            except (Exception, asyncio.CancelledError) as exc:
                if guard:
                    guard.stop()
                shutil.rmtree(root, ignore_errors=True)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise BrowserError('browser_launch_failed; '+launch_failure_reason(exc)) from exc
            session = Session(context,root,guard=guard,system_proxy=proxy)
            def closed():
                if guard:
                    guard.stop()
                session.closed = True
                session.tabs.clear()

            def navigation_issue(request, detail):
                if request.is_navigation_request():
                    with suppress(Exception):
                        frame = request.frame
                        if frame == frame.page.main_frame:
                            for tab in session.tabs.values():
                                if tab.page == frame.page:
                                    tab.navigation_issue = detail
                                    break

            async def route_request(route):
                request = route.request
                try:
                    site = origin(request.url)
                except ValueError:
                    site = None
                kind = classify(request)
                if session.cur_site and request.method.upper() not in ('GET', 'HEAD', 'OPTIONS'):
                    if not session.cur_attached or not session.site_allowed(session.cur_site):
                        return await route.abort()
                if not site:
                    navigation_issue(request, 'invalid_browser_url')
                    return await route.abort()
                authorized = self.allows_origin(site) or site in session.grants
                if kind == 'navigation' and session.site_allowed:
                    # Recheck task grants for links, popups and already-open tabs.
                    if not session.site_allowed(site):
                        navigation_issue(request, 'navigation_approval_required; use browser_open for '+safe_url(request.url))
                        return await route.abort()
                    if self.mode == Mode.BALANCED:
                        session.grants.add(site)
                        authorized = True
                trusted = False
                if kind != 'navigation':
                    with suppress(Exception):
                        page = request.frame.page
                        if any(t.page == page for t in session.tabs.values()):
                            self.check(page.url, session.grants)
                            trusted = True
                decision = decide(self.mode, kind, authorized, trusted)
                if decision == 'deny':
                    navigation_issue(request, 'request_origin_not_allowed')
                    return await route.abort()
                if self.mode != Mode.STRICT:
                    if not site.startswith('https://'):
                        navigation_issue(request, 'restricted_network')
                        return await route.abort()
                try:
                    if self.mode != Mode.STRICT and kind != 'navigation':
                        if proxy:
                            await check_proxy_target(site, proxy)
                        # With no system proxy, TunnelGuard validates each connection.
                        return await route.continue_()
                    await self.check_network(site, proxy)
                except ValueError as exc:
                    navigation_issue(request, str(exc))
                    return await route.abort()
                if self.mode != Mode.STRICT:
                    if decision == 'ask':
                        navigation_issue(request, 'navigation_approval_required; use browser_open for '+safe_url(request.url))
                        return await route.abort()
                elif (request.method.upper() not in ('GET','HEAD','OPTIONS')
                      and session.write_origin != site and not session.handoff):
                    navigation_issue(request, 'request_method_not_authorized')
                    return await route.abort()
                phase = 'upstream request'
                try:
                    # Playwright usually intercepts only the first URL of a redirect.
                    # Fetch exactly one hop; never allow a redirect chain to escape.
                    response = await route.fetch(max_redirects=0, timeout=15000)
                    try:
                        phase = 'handling upstream response'
                        if 300 <= response.status < 400 and response.headers.get('location'):
                            target = urljoin(request.url,response.headers['location'])
                            if request.is_navigation_request():
                                try:
                                    self.check(target, session.grants)
                                    detail = 'Redirect blocked. Open allowed destination explicitly: '+safe_url(target)
                                    navigation_issue(request, 'redirect_requires_explicit_open')
                                except ValueError:
                                    detail = 'Redirect to unapproved origin blocked'
                                    if self.mode == Mode.BALANCED:
                                        detail += '; use browser_open for ' + safe_url(target)
                                    navigation_issue(request, 'redirect_origin_not_allowed')
                                await route.fulfill(status=403,content_type='text/plain',body=detail)
                            else:
                                await route.abort()
                        else:
                            length = response.headers.get('content-length')
                            if length and int(length) > MAX_DOWNLOAD:
                                navigation_issue(request, 'response_too_large; limit is 32 MB')
                                await route.abort()
                            else:
                                body = await response.body()
                                if len(body) > MAX_DOWNLOAD:
                                    navigation_issue(request, 'response_too_large; limit is 32 MB')
                                    await route.abort()
                                else:
                                    await route.fulfill(response=response,body=body)
                    finally:
                        await response.dispose()
                except Exception as exc:
                    navigation_issue(request, phase+': '+failure_reason(exc))
                    with suppress(Exception):
                        await route.abort()

            def register(page):
                tab = Tab(page, grants=session.grants)
                if len(session.tabs) >= 8:
                    asyncio.create_task(page.close())
                    return
                session.tabs[tab.ref] = tab
                page.on('close',lambda: session.tabs.pop(tab.ref,None))
                def navigated(frame):
                    if frame == page.main_frame:
                        tab.revision += 1
                page.on('framenavigated',navigated)
                page.on('dialog',lambda dialog: dialog.dismiss())
            try:
                context.on('close',closed)
                await context.route('**/*',route_request)
                await context.route_web_socket('**/*',lambda ws: ws.close())
                context.on('page',register)
                for page in context.pages:
                    register(page)
            except (Exception, asyncio.CancelledError) as exc:
                with suppress(Exception):
                    await context.close()
                if guard:
                    guard.stop()
                shutil.rmtree(root, ignore_errors=True)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise BrowserError('browser_setup_failed; '+failure_reason(exc)) from exc
            self.sessions[scope] = session
            return session

    def _tab(self, session, tab_id):
        tab = session.tabs.get(tab_id)
        if not tab or tab.page.is_closed():
            raise BrowserError('tab_unavailable; use browser_tabs to list current tab IDs')
        self.check(tab.page.url, tab.grants)
        if session.site_allowed and not session.site_allowed(origin(tab.page.url)):
            raise BrowserError('navigation_approval_required; use browser_open')
        if session.handoff:
            raise BrowserError('browser_handoff_active; wait for the user to resume')
        return tab

    async def resume_cur(self, scope, site, allowed, *, observe):
        """Attach only to the web context from the same work unit and origin."""
        async with self._lock:
            session = self.sessions.get(scope)
            if session is None or session.closed:
                return None
            if session.cur_site != site or session.handoff:
                await self._close_scope(scope)
                return None
            async with session.lock:
                if not allowed(site):
                    return None
                session.site_allowed = allowed
                session.cur_attached = True
                for tab in session.tabs.values():
                    tab.observation = None
                if not observe:
                    return None
                for tab in reversed(list(session.tabs.values())):
                    if not tab.page.is_closed() and safe_url(tab.page.url).startswith(site + '/'):
                        return await self._observe(tab)
        return None

    async def park_cur(self, scope):
        """Leave the tabs open with delegated inputs and navigation disabled."""
        async with self._lock:
            session = self.sessions.get(scope)
            if session is None or session.closed:
                return
            async with session.lock:
                session.cur_attached = False
                session.site_allowed = lambda _: False
                session.write_origin = None
                for tab in session.tabs.values():
                    tab.observation = None

    async def initial_cur(self, scope, site, allowed, media):
        session = await self._session(scope, create=True)
        async with session.lock:
            if session.handoff or not allowed(site) or session.cur_site not in (None,site):
                raise BrowserError('browser_scope_unavailable')
            session.cur_site, session.site_allowed, session.cur_attached = site, allowed, True
            blank = next((t for t in session.tabs.values() if t.page.url=='about:blank' and not t.page.is_closed()),None)
            if blank is None:
                if len(session.tabs)>=8:
                    raise BrowserError('tab_limit')
                page=await session.context.new_page()
                blank=next(t for t in session.tabs.values() if t.page==page)
            images=(await blank.page.screenshot(type='png'),) if media else ()
            if blank.page.url!='about:blank' or not allowed(site):
                raise BrowserError('browser_scope_unavailable')
            return dict(tab_id=blank.ref,observation_id=ident(),url='about:blank',title='',text='',elements=[]),images

    async def open(self, scope, url, *, approved_origin=None, site_allowed=None, cur_site=None, defer_observation=False):
        pending = await self.navigation_approval(scope, url)
        if pending and approved_origin != pending:
            raise BrowserError('navigation_approval_required')
        session = await self._session(scope,create=True)
        async with session.lock:
            if session.handoff:
                raise BrowserError('browser_handoff_active')
            if site_allowed is not None:
                session.site_allowed = site_allowed
            if cur_site is not None:
                session.cur_site = cur_site
                session.cur_attached = True
            if pending:
                session.grants.add(pending)
            self.check(url, session.grants)
            if len(session.tabs) >= 8:
                raise BrowserError('tab_limit')
            blank = next((tab for tab in session.tabs.values() if tab.page.url=='about:blank'),None)
            if blank is None:
                try:
                    page = await session.context.new_page()
                    blank = next(tab for tab in session.tabs.values() if tab.page==page)
                except Exception as exc:
                    raise BrowserError('browser_new_tab_failed; '+failure_reason(exc)) from exc
            blank.navigation_issue = None
            try:
                try:
                    response = await blank.page.goto(url,wait_until='domcontentloaded',timeout=15000)
                except Exception as exc:
                    detail = blank.navigation_issue or failure_reason(exc)
                    raise BrowserError('browser_navigation_failed; '+detail) from exc
                self.check(blank.page.url, session.grants)
                if defer_observation:
                    return dict(tab_id=blank.ref,navigation_issue=blank.navigation_issue)
                result = await self._observe(blank)
                result['http_status'] = response.status if response else None
                if blank.navigation_issue:
                    result['navigation_issue'] = blank.navigation_issue
                return result
            except BaseException:
                with suppress(Exception):
                    await blank.page.close()
                raise

    async def tabs(self, scope):
        session = self.sessions.get(scope)
        if session is None:
            return {'state':'not_created','tabs':[],'handoff':False,
                    'notice':'Use browser_open with an allowed URL to create the browser session.'}
        if session.closed:
            return {'state':'disconnected','tabs':[],'handoff':False,
                    'notice':'Verify any previous effects, then use browser_open to create a new session.'}
        return {'state':'ready','tabs':[{'tab_id':t.ref,'url':safe_url(t.page.url)} for t in session.tabs.values()
                        if not t.page.is_closed() and t.page.url.startswith(('https://','http://'))], 'handoff':session.handoff}

    async def _snapshot(self, tab):
        self.check(tab.page.url, tab.grants)
        dialogs = await tab.page.query_selector_all(DIALOG_SELECTOR)
        dialog = None
        for candidate in reversed(dialogs):
            if await candidate.evaluate(VISIBLE_DIALOG):
                dialog = candidate
                break
        if dialog is None:
            dialog_handles = []
            handles = await tab.page.query_selector_all(SELECTOR)
        else:
            dialog_handles = await dialog.query_selector_all(SELECTOR)
            background = await tab.page.query_selector_all(f':is({SELECTOR}):not(:is({DIALOG_SELECTOR}) *)')
            handles = dialog_handles + background
        info, selected = [], []
        for index, h in enumerate(handles[:400]):
            item = await h.evaluate(ELEMENT)
            if item is not None:
                item['in_dialog'] = index < len(dialog_handles)
                info.append(item)
                selected.append(h)
                if len(info) >= MAX_ELEMENTS:
                    break
        text = await tab.page.locator('body').evaluate('(e, limit) => e.innerText.slice(0, limit)', MAX_TEXT, timeout=3000)
        title = await tab.page.title()
        stamp = signature([tab.revision,tab.page.url,title,text,dialog is not None,info])
        return stamp, info, selected, title, text, len(handles)>len(selected), dialog is not None

    async def _observe(self, tab):
        revision, url = tab.revision, tab.page.url
        try:
            stamp, info, handles, title, text, truncated, dialog_open = await self._snapshot(tab)
        except BrowserError:
            raise
        except Exception as exc:
            raise BrowserError('browser_observation_failed; '+failure_reason(exc)) from exc
        if (tab.revision, tab.page.url) != (revision, url):
            raise BrowserError('browser_observation_failed; page navigated during observation. Observe again.')
        obs = ident()
        elements = {}
        public = []
        for i,(item,handle) in enumerate(zip(info,handles)):
            ref = 'e'+str(i+1)
            elements[ref]=(item,handle)
            public.append(dict(ref=ref,role=item['role'],name=item['name'],type=item['type'],
                               disabled=item['disabled'],sensitive=item['sensitive'],bounds_css_px=item['position'],
                               **({'in_dialog':True} if item['in_dialog'] else {}),
                               **({'options':item['options']} if item['options'] else {})))
        tab.observation={'id':obs,'stamp':stamp,'elements':elements,'revision':revision,'url':url,'dialog_open':dialog_open}
        return {'tab_id':tab.ref,'observation_id':obs,'url':safe_url(url),
                'title':title[:240],'text':text,'elements':public,'truncated':truncated,'dialog_open':dialog_open,
                'untrusted_content':True}

    async def observe(self,scope,tab_id):
        session=await self._session(scope)
        async with session.lock:
            return await self._observe(self._tab(session,tab_id))

    async def _validate(self,session,tab_id,observation_id,element_ref=None):
        tab=self._tab(session,tab_id)
        obs=tab.observation
        if not obs or obs['id']!=observation_id:
            raise BrowserActionStopped('stale_observation', 'Choose from a fresh observation.')
        if (tab.revision, tab.page.url) != (obs['revision'], obs['url']):
            raise BrowserActionStopped('page_navigated', 'Inspect the new page before continuing.')
        if element_ref is None:
            return tab,None,None
        item,handle=obs['elements'].get(element_ref,(None,None))
        if item is None:
            raise BrowserActionStopped('element_ref_unknown', 'Choose a reference from the current observation.')
        try:
            current = await handle.evaluate(ELEMENT)
        except Exception as exc:
            raise BrowserActionStopped('element_check_failed', 'Observe again. '+failure_reason(exc)) from exc
        if (tab.revision, tab.page.url) != (obs['revision'], obs['url']):
            raise BrowserActionStopped('page_navigated', 'Inspect the new page before continuing.')
        # Geometry may change while the document and the actual approved node remain the same.
        if current is None or any(current.get(key)!=value for key,value in item.items()
                                  if key not in ('position','in_dialog','disabled')):
            raise BrowserActionStopped('stale_target', 'Choose the target again from a fresh observation.')
        if current['disabled']:
            raise BrowserActionStopped('element_disabled', 'Wait until the control becomes available.')
        if item['sensitive']:
            raise BrowserError('sensitive_element; use browser_handoff')
        return tab,item,handle

    async def describe_target(self,scope,tab_id,observation_id,element_ref=None):
        session=await self._session(scope)
        async with session.lock:
            tab,item,_=await self._validate(session,tab_id,observation_id,element_ref)
            return {'url':safe_url(tab.page.url),'origin':origin(tab.page.url),'target':
                    dict({k:item[k] for k in ('role','name','type')}, destination=safe_url(item['href'] or item['form']) if item['href'] or item['form'] else None) if item else None}

    async def _click_point(self, tab, point):
        observed = tab.observation
        viewport = await tab.page.evaluate('() => [innerWidth, innerHeight, scrollX, scrollY]')
        if observed.get('screenshot_viewport') != viewport:
            raise BrowserActionStopped('visual_observation_required',
                                       'Observe this viewport in hybrid mode before using a point target.')
        width, height, *_ = viewport
        x = min(width - 1, point[0] * width / 1000)
        y = min(height - 1, point[1] * height / 1000)
        candidates = [(item, handle) for item, handle in observed['elements'].values()
                      if (not observed['dialog_open'] or item['in_dialog'])
                      and item['position'][0] <= x < item['position'][0] + item['position'][2]
                      and item['position'][1] <= y < item['position'][1] + item['position'][3]]
        if candidates:
            try:
                index = await tab.page.evaluate(
                    """([x, y, selector, handles]) => {
                        const hit = document.elementFromPoint(x, y)?.closest(selector);
                        return handles.indexOf(hit);
                    }""", [x, y, SELECTOR, [handle for _, handle in candidates]])
                if index >= 0:
                    item, handle = candidates[index]
                    current = await handle.evaluate(ELEMENT)
                    if ((tab.revision, tab.page.url) == (observed['revision'], observed['url'])
                            and current == {key: value for key, value in item.items() if key != 'in_dialog'}
                            and not item['sensitive'] and not item['disabled']):
                        return x, y
            except Exception as exc:
                raise BrowserActionStopped('visual_target_check_failed', 'Observe the page again.') from exc
        raise BrowserActionStopped('visual_target_unavailable',
                                   'Choose a visible, enabled control from a fresh observation.')

    async def act(self,scope,operation,tab_id,observation_id,element_ref=None,value=None,amount=None,file=None, *, point=None, defer_observation=False):
        session=await self._session(scope)
        async with session.lock:
            tab,item,handle=await self._validate(session,tab_id,observation_id,element_ref)
            if point is not None and (operation != 'click' or element_ref is not None):
                raise BrowserActionStopped('invalid_point_target', 'Use a point only for click, without an element reference.')
            position = await self._click_point(tab, point) if point is not None else None
            before=tab.observation['stamp']
            tab.observation=None
            tab.navigation_issue=None
            session.write_origin=origin(tab.page.url) if operation!='scroll' else None
            try:
                if operation=='click':
                    if position is None:
                        await handle.click(timeout=3000)
                    else:
                        await tab.page.mouse.click(*position)
                elif operation=='fill':
                    if item['tag'] not in ('input','textarea') and item['role']!='textbox':
                        raise BrowserError('not a text input')
                    if item['type'] in ('file','hidden','submit','button','checkbox','radio'):
                        raise BrowserError('unsupported input type')
                    await handle.fill(value,timeout=3000)
                elif operation=='select':
                    if item['tag']!='select':
                        raise BrowserError('not a native select')
                    await handle.select_option(value=value,timeout=3000)
                elif operation=='scroll':
                    await tab.page.mouse.wheel(0,amount)
                elif operation=='upload':
                    if item['type']!='file':
                        raise BrowserError('not a file input')
                    await handle.set_input_files(file,timeout=3000)
                else:
                    raise BrowserError('unsupported action')
                if defer_observation:
                    return dict(tab_id=tab_id,navigation_issue=tab.navigation_issue)
                await tab.page.wait_for_timeout(150)
            except BrowserError:
                raise
            except Exception as exc:
                if operation=='click' and position is None and type(exc).__name__=='TimeoutError':
                    stopped = click_timeout(exc)
                    if tab.navigation_issue and stopped.execution_status=='unknown':
                        stopped = BrowserActionStopped(stopped.reason, f'{tab.navigation_issue}. {stopped.notice}',
                                                       execution_status='unknown')
                    raise stopped from exc
                detail = tab.navigation_issue or failure_reason(exc)
                raise BrowserError(f'browser_{operation}_failed; {detail}. Verify any effect before retrying.') from exc
            finally:
                session.write_origin=None
            try:
                observation=await self._observe(tab)
            except Exception as exc:
                return {'execution_status':'unknown','effect_status':'unknown','tab_id':tab_id,
                        'reason':tab.navigation_issue or failure_reason(exc),
                        'notice':'Action returned but current page cannot be observed. Do not repeat blindly.'}
            result = {'execution_status':'succeeded',
                      'effect_status':'observed_change' if before!=tab.observation['stamp'] and not tab.navigation_issue else 'unverified',
                      'observation':observation}
            if tab.navigation_issue:
                result['navigation_issue'] = tab.navigation_issue
            return result

    async def wait(self,scope,tab_id,contains):
        session=await self._session(scope)
        async with session.lock:
            tab=self._tab(session,tab_id)
            observed=await self._observe(tab)
            return {'condition_met':contains in observed['text'],'observation':observed}

    async def release_inputs(self, scope):
        session = self.sessions.get(scope)
        if session:
            async with session.lock:
                for tab in session.tabs.values():
                    await tab.inputs.release(tab.page)
                    tab.inputs.cursor = None

    async def visual_action(self, scope, action, *, defer_observation=False):
        session = await self._session(scope)
        async with session.lock:
            tab, _, _ = await self._validate(session, action.surface_id, action.observation_id)
            viewport = await tab.page.evaluate('() => [innerWidth, innerHeight, scrollX, scrollY]')
            if viewport != tab.observation.get('screenshot_viewport'):
                raise BrowserActionStopped('visual_observation_required', 'Refresh the viewport.')
            stamp, *_ = await self._snapshot(tab)
            if stamp != tab.observation['stamp'] or (tab.revision, tab.page.url) != (
                    tab.observation['revision'], tab.observation['url']):
                raise BrowserActionStopped('stale_observation', 'Inspect the updated page.')
            self._tab(session, action.surface_id)
            tab.observation = None
            tab.navigation_issue = None
            session.write_origin = origin(tab.page.url) if action.type != 'scroll' else None
            try:
                await gesture(tab, action, viewport)
                if defer_observation:
                    return dict(tab_id=tab.ref,navigation_issue=tab.navigation_issue)
                await tab.page.wait_for_timeout(100)
                if tab.navigation_issue:
                    raise BrowserError(tab.navigation_issue)
                return await self._observe(tab)
            finally:
                session.write_origin = None

    async def screenshot(self,scope,tab_id,observation_id, *, region=None):
        session=await self._session(scope)
        async with session.lock:
            tab,_,_=await self._validate(session,tab_id,observation_id)
            try:
                stamp,*_=await self._snapshot(tab)
                if stamp!=tab.observation['stamp']:
                    raise BrowserError('stale_observation; page changed before screenshot. Observe again.')
                viewport = await tab.page.evaluate('() => [innerWidth, innerHeight, scrollX, scrollY]')
                options = {}
                if region is not None:
                    x, y = pixels(region.top_left, viewport)
                    right, bottom = pixels(region.bottom_right, viewport)
                    options['clip'] = dict(x=x,y=y,width=max(1,right-x),height=max(1,bottom-y))
                image = await tab.page.screenshot(timeout=3000,**options,mask=[tab.page.locator('input,textarea,[contenteditable=true]')])
                if (tab.revision, tab.page.url) != (tab.observation['revision'], tab.observation['url']):
                    raise BrowserError('stale_observation; page changed during screenshot. Observe again.')
                if viewport != await tab.page.evaluate('() => [innerWidth, innerHeight, scrollX, scrollY]'):
                    raise BrowserError('stale_observation; viewport changed during screenshot.')
                tab.observation['screenshot_viewport'] = viewport
                return image
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError('browser_screenshot_failed; '+failure_reason(exc)) from exc

    async def start_download(self,scope,job_id,tab_id,observation_id,element_ref):
        if job_id in self.jobs:
            return
        session=await self._session(scope)
        async def worker():
            async with session.lock:
                tab,_,handle=await self._validate(session,tab_id,observation_id,element_ref)
                tab.observation=None
                tab.navigation_issue=None
                session.write_origin=origin(tab.page.url)
                phase = 'clicking the approved download element'
                try:
                    async with tab.page.expect_download(timeout=15000) as pending:
                        await handle.click(timeout=3000)
                        phase = 'waiting for the browser download event'
                    download=await pending.value
                    phase = 'reading the downloaded file'
                    async with asyncio.timeout(120):
                        path=await download.path()
                        if path.stat().st_size>MAX_DOWNLOAD:
                            await download.delete()
                            raise BrowserError('download_too_large')
                        data=path.read_bytes()
                        await download.delete()
                    return data,download.suggested_filename
                except BrowserError:
                    raise
                except Exception as exc:
                    raise BrowserError(phase+': '+(tab.navigation_issue or failure_reason(exc))) from exc
                finally:
                    session.write_origin=None
        self.jobs[job_id]=(scope,asyncio.create_task(worker()))

    def download_status(self,scope,job_id):
        item=self.jobs.get(job_id)
        if not item or item[0]!=scope:
            return 'unknown','download_job_unavailable'
        task=item[1]
        if not task.done():
            return 'running',None
        if task.cancelled():
            return 'cancelled','download_job_cancelled'
        try:
            return 'succeeded',task.result()
        except Exception as exc:
            return 'unknown',failure_reason(exc)

    def forget_download(self,scope,job_id):
        item=self.jobs.get(job_id)
        if item and item[0]==scope and item[1].done():
            self.jobs.pop(job_id,None)

    async def handoff(self,scope,enabled):
        session=await self._session(scope)
        async with session.lock:
            if enabled and self.headless:
                raise BrowserError('Headed mode is required for user handoff')
            session.handoff=enabled
            # Navigation and GET continue; authenticated form POST is user controlled
            # only during handoff and still constrained by the configured origin list.
            for tab in session.tabs.values():
                tab.observation=None
            return {'handoff':enabled}

    async def close_tab(self,scope,tab_id):
        session=await self._session(scope)
        async with session.lock:
            tab=self._tab(session,tab_id)
            try:
                await tab.page.close()
            except Exception as exc:
                raise BrowserError('browser_close_tab_failed; '+failure_reason(exc)) from exc
            return {'closed':tab_id}

    async def close_scope(self,scope):
        async with self._lock:
            await self._close_scope(scope)

    async def _close_scope(self,scope):
        session=self.sessions.get(scope)
        for key,(owner,task) in list(self.jobs.items()):
            if owner==scope:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                self.jobs.pop(key,None)
        if session:
            async with session.lock:
                if not session.closed:
                    try:
                        await session.context.close()
                    except Exception as exc:
                        if not session.closed:
                            raise BrowserError('browser_close_session_failed; '+failure_reason(exc)) from exc
                if session.guard:
                    session.guard.stop()
                self.sessions.pop(scope,None)
            shutil.rmtree(session.root,ignore_errors=True)

    async def close(self):
        for scope in list(self.sessions):
            await self.close_scope(scope)
        if self._playwright:
            await self._playwright.stop()
            self._playwright=None
