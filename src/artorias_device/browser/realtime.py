"""One document monitor, private node identities and narrow local probes."""

from contextlib import asynccontextmanager

from artorias_shared.browser import BrowserActionStopped
from artorias_shared.cua import ControlStopped, Probe

from .driver import DIALOG_SELECTOR, ELEMENT, VISIBLE_DIALOG, ident, safe_url, signature

MONITOR = """() => {
 const abort=new AbortController(), options={capture:true,signal:abort.signal};
 const m = {seq:0, nodes:new WeakMap(), serial:0, wake:null, user:false};
 const change = () => { m.seq++; m.wake?.() };
 const observer=new MutationObserver(change);
 m.close=()=>{observer.disconnect();abort.abort();m.wake?.()};
 observer.observe(document,{subtree:true, childList:true,
     characterData:true, attributes:true});
 for (const type of ['scroll','resize','focusin','focusout','change','input'])
     window.addEventListener(type,change,options);
 for (const type of ['pointerdown','keydown','wheel','touchstart','compositionstart','paste','blur'])
     window.addEventListener(type,e=>{
         if (e.isTrusted && (type!=='blur'||e.target===window)) {m.user=true; change()}
     },options);
 m.id = e => { if(!m.nodes.has(e)) m.nodes.set(e,++m.serial); return m.nodes.get(e) };
 return m;
}"""

WAIT = """(m,[seq,ms]) => new Promise(resolve=>{
 if(m.seq!==seq) return resolve();
 const finish=()=>{clearTimeout(timer); m.wake=null; resolve()};
 const timer=setTimeout(finish,ms); m.wake=finish;
})"""

INSPECT = (
    """(m,[e,op,value]) => {
 const visible = __VISIBLE__;
 const modal=Array.from(document.querySelectorAll('__DIALOG__')).some(visible);
 const r=e?.getBoundingClientRect();
 const row=e?.closest('[data-id],[data-key],tr,li');
 const hit=r && document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
 const active=document.activeElement;
 return {seq:m.seq, user:m.user, modal, y:window.scrollY,
   sensitive:active?.matches('input[type=password],input[autocomplete=one-time-code]'),
   item:e?(__ELEMENT__)(e):null, node:e?m.id(e):null,
   row:row && [m.id(row),row.getAttribute('data-id'),row.getAttribute('data-key'),row.innerText?.slice(0,240)],
   blocked:e && (!e.contains(hit)||!!e.closest('[inert]')||!!e.readOnly),
   focused:e && active===e, matches:e && e.value===value,
   found:op==='wait_text' && document.body.innerText.slice(0,6000).includes(value)};
}""".replace("__VISIBLE__", VISIBLE_DIALOG)
    .replace("__DIALOG__", DIALOG_SELECTOR)
    .replace("__ELEMENT__", ELEMENT)
)


def stop(reason):
    raise ControlStopped(reason, "Recheck the current document and remaining goal.")


def stable(item):
    return {k: v for k, v in item.items() if k not in ("position", "in_dialog")}


async def release_monitor(session, tab, *, takeover=False):
    # Legacy Playwright clicks and wheels generate trusted events too.
    watch = tab.monitor
    if watch is None:
        return
    tab.monitor = None
    session.epoch += 1
    try:
        user = await watch.evaluate("m=>{m.close();return m.user}")
        if user and not takeover:
            session.paused = True
            raise BrowserActionStopped("user_input", "Use browser_handoff.")
    except BrowserActionStopped:
        raise
    except Exception as exc:
        if not takeover:
            raise BrowserActionStopped("monitor_lost", "Observe again.") from exc
    finally:
        await watch.dispose()


async def monitor(tab):
    if tab.monitor is None:
        tab.monitor = await tab.page.evaluate_handle(MONITOR)
        tab.document_id = ident()
    return tab.monitor


class BrowserSurface:
    def __init__(self, driver, session, tab, plan):
        self.driver, self.session, self.tab = driver, session, tab
        self.plan = plan
        self.bindings = {}
        self.epoch = session.epoch
        self.revision, self.url = tab.revision, tab.page.url

    def guard(self):
        if self.session.closed:
            stop("session_closed")
        if self.session.handoff or self.epoch != self.session.epoch:
            stop("control_changed")
        if self.tab.revision != self.revision or self.tab.page.url != self.url:
            stop("page_navigated")
        if self.tab.navigation_issue:
            stop("navigation_issue")
        self.driver._tab(self.session, self.tab.ref)

    async def inspect(self, step, *, preflight=False):
        self.guard()
        ref = step.element_ref
        item, handle = self.tab.observation["elements"][ref] if ref else (None, None)
        state = await self.watch.evaluate(INSPECT, [handle, step.op, step.value])
        self.guard()
        if state["user"]:
            self.session.paused = True
            stop("user_input")
        if state["sensitive"]:
            stop("sensitive_element")
        if state["modal"]:
            stop("unexpected_overlay")
        if ref:
            current = state["item"]
            if not current or stable(item) != stable(current):
                stop("stale_target")
            if (state["blocked"] and not preflight) or current["disabled"]:
                stop("target_obscured")
            key = signature([state["node"], stable(current), state.get("row")])
            if self.bindings.setdefault(ref, key) != key:
                stop("target_changed")
        return state

    async def bind(self):
        try:
            await self.driver._validate(self.session, self.tab.ref, self.plan.observation_id)
            self.watch = await monitor(self.tab)
            targets = {}
            for step in self.plan.actions:
                ref = step.element_ref
                if (
                    ref
                    and ref in self.tab.observation["elements"]
                    and self.tab.observation["elements"][ref][0]["sensitive"]
                ):
                    stop("sensitive_element")
                if ref:
                    _, item, _ = await self.driver._validate(
                        self.session, self.tab.ref, self.plan.observation_id, ref
                    )
                    if step.op == "select":
                        if item["tag"] != "select" or step.value not in [o["value"] for o in item["options"]]:
                            stop("invalid_option")
                    elif item["tag"] != "textarea" and not (
                        item["tag"] == "input" and item["type"] in ("", "text", "search")
                    ):
                        stop("unsupported_field")
                    targets[ref] = {k: item[k] for k in ("role", "name", "type")}
                await self.inspect(step, preflight=True)
        except BrowserActionStopped as exc:
            stop(exc.reason)
        scope = {
            "tab": self.tab.ref,
            "document": self.tab.document_id,
            "epoch": self.epoch,
            "url_hash": signature(self.url),
            "bindings": self.bindings,
            "actions": [s.model_dump() for s in self.plan.actions],
        }
        return scope, {"url": safe_url(self.url), "targets": targets}

    async def prepare(self, step):
        state = await self.inspect(step)
        self.before = state["y"]
        if (
            step.op == "fill"
            and getattr(self, "focus_ref", None) == step.element_ref
            and not state["focused"]
        ):
            stop("focus_lost")

    async def perform(self, step):
        # Recheck after the durable dispatch write, which can wait on SQLite.
        await self.inspect(step)
        if step.op == "wait_text":
            return
        if step.op == "scroll":
            await self.tab.page.evaluate("dy=>window.scrollBy({top:dy,behavior:'instant'})", step.amount)
            return
        _, handle = self.tab.observation["elements"][step.element_ref]
        if step.op == "focus":
            await handle.focus()
            self.focus_ref = step.element_ref
        elif step.op == "fill":
            await handle.fill(step.value, timeout=900)
        elif step.op == "select":
            await handle.select_option(value=step.value, timeout=900)
        else:
            stop("unsupported_action")

    async def probe(self, step):
        state = await self.inspect(step)
        if step.op == "scroll":
            ok = (state["y"] - self.before) * step.amount > 0
        elif step.op == "focus":
            ok = state["focused"]
        elif step.op == "wait_text":
            ok = state["found"]
        else:
            ok = state["matches"]
        return Probe(bool(ok), state["seq"])

    async def wait(self, revision, seconds):
        await self.watch.evaluate(WAIT, [revision, seconds * 1000])


@asynccontextmanager
async def batch_surface(driver, scope, plan):
    session = await driver._session(scope)
    async with session.lock:
        tab = driver._tab(session, plan.tab_id)
        yield BrowserSurface(driver, session, tab, plan)


async def read_many(driver, scope, args):
    session = await driver._session(scope)
    async with session.lock:
        tab = driver._tab(session, args.tab_id)
        await driver._validate(session, tab.ref, args.observation_id)
        watch = await monitor(tab)
        items = tab.observation["elements"]
        if any(ref not in items for ref in args.refs):
            stop("element_ref_unknown")
        # One evaluation, no form values, attributes or arbitrary model selectors.
        result = await watch.evaluate(
            """(m,nodes)=>({
            revision:m.seq, user:m.user, rows:nodes.map(e=>{
                const item=(__ELEMENT__)(e);
                return {item, text:e.matches('input,textarea,select,[contenteditable]')?
                    '':(e.innerText||'').slice(0,300)}
            })})""".replace("__ELEMENT__", ELEMENT),
            [items[r][1] for r in args.refs],
        )
        if result["user"]:
            session.paused = True
            stop("user_input")
        await driver._validate(session, tab.ref, args.observation_id)
        rows = []
        for ref, row in zip(args.refs, result["rows"]):
            item = row["item"]
            if not item or item["sensitive"] or stable(item) != stable(items[ref][0]):
                stop("stale_or_sensitive")
            rows.append(
                {
                    "ref": ref,
                    "text": row["text"],
                    "name": item["name"],
                    "role": item["role"],
                    "disabled": item["disabled"],
                    "checked": item["checked"],
                    "url": safe_url(item["href"])
                    if item["href"].startswith(("https://", "http://"))
                    else None,
                }
            )
        digest = signature([tab.document_id, rows])
        unchanged = digest == args.baseline
        return {
            "tab_id": tab.ref,
            "observation_id": args.observation_id,
            "revision": result["revision"],
            "baseline": digest,
            "unchanged": unchanged,
            "rows": [] if unchanged else rows,
            "untrusted_content": True,
        }
