"""Owned browser contexts and short-lived observations, independent of the LLM."""
import asyncio
import hashlib
import json
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urljoin

MAX_ELEMENTS = 80
MAX_TEXT = 6000
MAX_DOWNLOAD = 32_000_000
SELECTOR = 'a[href],button,input:not([type=hidden]),textarea,select,[role=button],[role=link],[role=checkbox],[role=combobox],[role=textbox],[contenteditable=true]'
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
 id:e.id,href:e.href||'',form:e.form?.action||'',name_attr:e.getAttribute('name')||'',
 position:[Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)], checked:!!e.checked, options:tag==='select'?Array.from(e.options).slice(0,30).map(o=>({label:o.label.slice(0,120),value:o.value.slice(0,120)})):[]};
}"""


def origin(url):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Only HTTP(S) URLs without credentials are allowed')
    if p.scheme == 'http' and p.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('Plain HTTP is only supported on loopback')
    host = '['+p.hostname+']' if ':' in p.hostname else p.hostname
    port = p.port
    if port and port != (443 if p.scheme == 'https' else 80):
        host += ':'+str(port)
    return p.scheme+'://'+host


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


class BrowserError(ValueError):
    pass


@dataclass
class Tab:
    page: object
    ref: str = field(default_factory=ident)
    observation: dict | None = None
    revision: int = 0


@dataclass
class Session:
    context: object
    root: Path
    tabs: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    write_origin: str | None = None
    handoff: bool = False


class BrowserDriver:
    """A dedicated temporary browser profile per work unit, never the user's default."""
    def __init__(self, data, origins, *, headless=True, executable_path=None, chromium_sandbox=True):
        self.root = Path(data).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.origins = frozenset(origin(item) for item in origins)
        if not self.origins:
            raise ValueError('Configure at least one allowed browser origin')
        self.headless, self.executable_path = headless, executable_path
        self.chromium_sandbox = chromium_sandbox
        self.sessions, self.jobs = {}, {}
        self._playwright = None
        self._lock = asyncio.Lock()

    def check(self, url):
        if origin(url) not in self.origins:
            raise BrowserError('origin_not_allowed')
        return url

    async def _session(self, scope, *, create=False):
        async with self._lock:
            if scope in self.sessions:
                return self.sessions[scope]
            if not create:
                raise BrowserError('browser_session_unavailable; open a new browser after checking previous effects')
            if len(self.sessions) >= 4:
                raise BrowserError('browser_capacity; close an unused session or retry later')
            if self._playwright is None:
                from playwright.async_api import async_playwright
                self._playwright = await async_playwright().start()
            root = Path(tempfile.mkdtemp(prefix='profile-', dir=self.root))
            options = dict(headless=self.headless, chromium_sandbox=self.chromium_sandbox,
                           accept_downloads=True, service_workers='block', viewport={'width':1280,'height':800},
                           args=['--disable-quic','--disable-background-networking',
                                 '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'])
            if self.executable_path:
                options['executable_path'] = self.executable_path
            try:
                context = await self._playwright.chromium.launch_persistent_context(str(root), **options)
            except BaseException:
                import shutil
                shutil.rmtree(root, ignore_errors=True)
                raise
            session = Session(context,root)

            async def route_request(route):
                request = route.request
                try:
                    allowed = origin(request.url) in self.origins
                except ValueError:
                    allowed = False
                method = request.method.upper()
                if not allowed or (method not in ('GET','HEAD','OPTIONS') and
                                   session.write_origin != origin(request.url) and not session.handoff):
                    await route.abort()
                    return
                try:
                    # Playwright usually intercepts only the first URL of a redirect.
                    # Fetch exactly one hop; never allow a redirect chain to escape.
                    response = await route.fetch(max_redirects=0, timeout=15000)
                    try:
                        if 300 <= response.status < 400 and response.headers.get('location'):
                            target = urljoin(request.url,response.headers['location'])
                            if request.is_navigation_request():
                                try:
                                    self.check(target)
                                    detail = 'Redirect blocked. Open allowed destination explicitly: '+safe_url(target)
                                except ValueError:
                                    detail = 'Redirect to unapproved origin blocked'
                                await route.fulfill(status=403,content_type='text/plain',body=detail)
                            else:
                                await route.abort()
                        else:
                            length = response.headers.get('content-length')
                            if length and int(length) > MAX_DOWNLOAD:
                                await route.abort()
                            else:
                                body = await response.body()
                                if len(body) > MAX_DOWNLOAD:
                                    await route.abort()
                                else:
                                    await route.fulfill(response=response,body=body)
                    finally:
                        await response.dispose()
                except Exception:
                    try:
                        await route.abort()
                    except Exception:
                        pass

            await context.route('**/*',route_request)
            await context.route_web_socket('**/*',lambda ws: ws.close())
            def register(page):
                tab = Tab(page)
                if len(session.tabs) >= 8:
                    asyncio.create_task(page.close())
                    return
                session.tabs[tab.ref] = tab
                page.on('close',lambda: session.tabs.pop(tab.ref,None))
                def navigated(frame):
                    if frame == page.main_frame:
                        tab.revision += 1
                        tab.observation = None
                page.on('framenavigated',navigated)
                page.on('dialog',lambda dialog: dialog.dismiss())
            context.on('page',register)
            for page in context.pages:
                register(page)
            self.sessions[scope] = session
            return session

    def _tab(self, session, tab_id):
        tab = session.tabs.get(tab_id)
        if not tab or tab.page.is_closed():
            raise BrowserError('tab_unavailable')
        self.check(tab.page.url)
        if session.handoff:
            raise BrowserError('browser_handoff_active; wait for the user to resume')
        return tab

    async def open(self, scope, url):
        self.check(url)
        session = await self._session(scope,create=True)
        async with session.lock:
            if session.handoff:
                raise BrowserError('browser_handoff_active')
            if len(session.tabs) >= 8:
                raise BrowserError('tab_limit')
            blank = next((tab for tab in session.tabs.values() if tab.page.url=='about:blank'),None)
            if blank is None:
                page = await session.context.new_page()
                blank = next(tab for tab in session.tabs.values() if tab.page==page)
            try:
                response = await blank.page.goto(url,wait_until='domcontentloaded',timeout=15000)
                self.check(blank.page.url)
                result = await self._observe(blank)
                result['http_status'] = response.status if response else None
                return result
            except BaseException:
                await blank.page.close()
                raise

    async def tabs(self, scope):
        session = await self._session(scope)
        return {'tabs':[{'tab_id':t.ref,'url':safe_url(t.page.url)} for t in session.tabs.values()
                        if t.page.url.startswith(('https://','http://'))], 'handoff':session.handoff}

    async def _snapshot(self, tab):
        self.check(tab.page.url)
        handles = await tab.page.query_selector_all(SELECTOR)
        info, selected = [], []
        for h in handles[:400]:
            item = await h.evaluate(ELEMENT)
            if item is not None:
                info.append(item)
                selected.append(h)
                if len(info) >= MAX_ELEMENTS:
                    break
        text = await tab.page.locator('body').evaluate('(e, limit) => e.innerText.slice(0, limit)', MAX_TEXT, timeout=3000)
        title = await tab.page.title()
        stamp = signature([tab.revision,tab.page.url,title,text[:MAX_TEXT],info])
        return stamp, info, selected, title, text[:MAX_TEXT], len(handles)>len(selected)

    async def _observe(self, tab):
        stamp, info, handles, title, text, truncated = await self._snapshot(tab)
        obs = ident()
        elements = {}
        public = []
        for i,(item,handle) in enumerate(zip(info,handles)):
            ref = 'e'+str(i+1)
            elements[ref]=(item,handle)
            public.append(dict(ref=ref,role=item['role'],name=item['name'],type=item['type'],
                               disabled=item['disabled'],sensitive=item['sensitive'],
                               **({'options':item['options']} if item['options'] else {})))
        tab.observation={'id':obs,'stamp':stamp,'elements':elements,'revision':tab.revision}
        return {'tab_id':tab.ref,'observation_id':obs,'url':safe_url(tab.page.url),
                'title':title[:240],'text':text,'elements':public,'truncated':truncated,
                'untrusted_content':True}

    async def observe(self,scope,tab_id):
        session=await self._session(scope)
        async with session.lock:
            return await self._observe(self._tab(session,tab_id))

    async def _validate(self,session,tab_id,observation_id,element_ref=None):
        tab=self._tab(session,tab_id)
        obs=tab.observation
        if not obs or obs['id']!=observation_id or obs['revision']!=tab.revision:
            raise BrowserError('stale_observation; browser_observe again')
        stamp,*_=await self._snapshot(tab)
        if stamp!=obs['stamp']:
            tab.observation=None
            raise BrowserError('stale_observation; page changed')
        if element_ref is None:
            return tab,None,None
        item,handle=obs['elements'].get(element_ref,(None,None))
        if item is None or await handle.evaluate(ELEMENT)!=item or item['disabled'] or item['sensitive']:
            raise BrowserError('stale_or_unsupported_element; observe again; sensitive fields require user handoff')
        return tab,item,handle

    async def describe_target(self,scope,tab_id,observation_id,element_ref=None):
        session=await self._session(scope)
        async with session.lock:
            tab,item,_=await self._validate(session,tab_id,observation_id,element_ref)
            return {'url':safe_url(tab.page.url),'origin':origin(tab.page.url),'target':
                    dict({k:item[k] for k in ('role','name','type')}, destination=safe_url(item['href'] or item['form']) if item['href'] or item['form'] else None) if item else None}

    async def act(self,scope,operation,tab_id,observation_id,element_ref=None,value=None,amount=None,file=None):
        session=await self._session(scope)
        async with session.lock:
            tab,item,handle=await self._validate(session,tab_id,observation_id,element_ref)
            before=tab.observation['stamp']
            tab.observation=None
            session.write_origin=origin(tab.page.url) if operation!='scroll' else None
            try:
                if operation=='click':
                    await handle.click(timeout=3000)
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
                await tab.page.wait_for_timeout(150)
            finally:
                session.write_origin=None
            try:
                observation=await self._observe(tab)
            except Exception:
                return {'execution_status':'unknown','effect_status':'unknown','tab_id':tab_id,
                        'notice':'Action returned but current page cannot be observed. Do not repeat blindly.'}
            return {'execution_status':'succeeded','effect_status':'observed_change' if before!=tab.observation['stamp'] else 'unverified',
                    'observation':observation}

    async def wait(self,scope,tab_id,contains):
        session=await self._session(scope)
        async with session.lock:
            tab=self._tab(session,tab_id)
            observed=await self._observe(tab)
            return {'condition_met':contains in observed['text'],'observation':observed}

    async def screenshot(self,scope,tab_id,observation_id):
        session=await self._session(scope)
        async with session.lock:
            tab,_,_=await self._validate(session,tab_id,observation_id)
            return await tab.page.screenshot(timeout=3000,mask=[tab.page.locator('input,textarea,[contenteditable=true]')])

    async def start_download(self,scope,job_id,tab_id,observation_id,element_ref):
        if job_id in self.jobs:
            return
        session=await self._session(scope)
        async def worker():
            async with session.lock:
                tab,_,handle=await self._validate(session,tab_id,observation_id,element_ref)
                tab.observation=None
                session.write_origin=origin(tab.page.url)
                try:
                    async with tab.page.expect_download(timeout=15000) as pending:
                        await handle.click(timeout=3000)
                    download=await pending.value
                    async with asyncio.timeout(120):
                        path=await download.path()
                        if path.stat().st_size>MAX_DOWNLOAD:
                            await download.delete()
                            raise BrowserError('download_too_large')
                        data=path.read_bytes()
                        await download.delete()
                    return data,download.suggested_filename
                finally:
                    session.write_origin=None
        self.jobs[job_id]=(scope,asyncio.create_task(worker()))

    def download_status(self,scope,job_id):
        item=self.jobs.get(job_id)
        if not item or item[0]!=scope:
            return 'unknown',None
        task=item[1]
        if not task.done():
            return 'running',None
        if task.cancelled():
            return 'cancelled',None
        try:
            return 'succeeded',task.result()
        except Exception:
            return 'unknown',None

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
            await tab.page.close()
            return {'closed':tab_id}

    async def close_scope(self,scope):
        import shutil
        session=self.sessions.pop(scope,None)
        for key,(owner,task) in list(self.jobs.items()):
            if owner==scope:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                self.jobs.pop(key,None)
        if session:
            await session.context.close()
            shutil.rmtree(session.root,ignore_errors=True)

    async def close(self):
        for scope in list(self.sessions):
            await self.close_scope(scope)
        if self._playwright:
            await self._playwright.stop()
            self._playwright=None
