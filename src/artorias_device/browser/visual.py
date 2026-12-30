"""One visual gesture per decision. Browser metadata is used only for guards."""
from dataclasses import dataclass, field

from artorias_shared.browser import BrowserActionStopped, BrowserError


@dataclass
class InputState:
    cursor: tuple[int, int] | None = None
    buttons: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)

    @property
    def held(self):
        return bool(self.buttons or self.keys)

    def snapshot(self):
        return dict(cursor=self.cursor, pressed_buttons=self.buttons.copy(), pressed_keys=self.keys.copy())

    async def release(self, page):
        if not page.is_closed():
            for button in reversed(self.buttons):
                await page.mouse.up(button=button)
            for key in reversed(self.keys):
                await page.keyboard.up(key)
        self.buttons.clear()
        self.keys.clear()


def pixels(point, viewport):
    w, h = viewport[:2]
    return min(w-1, point.x*w/1000), min(h-1, point.y*h/1000)


def reject():
    raise BrowserActionStopped('visual_target_unavailable', 'Refresh the frame and check focus or held input state.')


async def guard(page, point=None, *, editable=False):
    status = await page.evaluate("""([point, editable]) => {
        const e = point ? document.elementFromPoint(...point) : document.activeElement;
        if (!e || e.matches('iframe,object,embed') || e.shadowRoot) return 'invalid';
        const t = e.closest('label')?.control || e;
        if (t.matches('input[type=password],input[type=file]') ||
            /password|one-time-code|cc-|webauthn/i.test(t.autocomplete||'')) return 'sensitive';
        if (t.matches(':disabled,[aria-disabled=true]') || (editable &&
            (t.readOnly || !(t.matches('input,textarea') || t.isContentEditable)))) return 'invalid';
        return 'ok';
    }""", [point, editable])
    if status == 'sensitive':
        raise BrowserError('sensitive_element; use browser_handoff')
    if status != 'ok':
        reject()


async def gesture(tab, action, viewport):
    page, state, op = tab.page, tab.inputs, action.type
    mouse, keyboard = page.mouse, page.keyboard
    target = getattr(action, 'target', None)
    if target:
        await guard(page, pixels(target, viewport))
    if op in ('keypress','type','key_down'):
        await guard(page, editable=op == 'type')
    if op in ('move','drag'):
        if op == 'drag':
            if state.buttons:
                reject()
            await guard(page, pixels(action.start, viewport))
            await mouse.move(*pixels(action.start, viewport))
            state.buttons.append('left')
            await mouse.down()
        for pt in [*action.via, target]:
            await mouse.move(*pixels(pt, viewport), steps=6)
            state.cursor = (pt.x, pt.y)
        if op == 'drag':
            await mouse.up()
            state.buttons.remove('left')
    elif op == 'click':
        if state.buttons:
            reject()
        await mouse.click(*pixels(target, viewport), button=action.button, click_count=action.count)
        state.cursor = (target.x, target.y)
    elif op == 'scroll':
        if target:
            await mouse.move(*pixels(target, viewport))
            state.cursor = (target.x, target.y)
        await mouse.wheel(action.delta_x, action.amount or action.delta_y)
    elif op == 'mouse_down':
        if state.cursor is None or state.buttons:
            reject()
        x, y = state.cursor
        await guard(page, [min(viewport[0]-1, x*viewport[0]/1000), min(viewport[1]-1, y*viewport[1]/1000)])
        state.buttons.append(action.button)
        await mouse.down(button=action.button)
    elif op == 'mouse_up':
        if action.button not in state.buttons:
            reject()
        await mouse.up(button=action.button)
        state.buttons.remove(action.button)
    elif op == 'key_down':
        if action.key in state.keys:
            reject()
        state.keys.append(action.key)
        await keyboard.down(action.key)
    elif op == 'key_up':
        if action.key not in state.keys:
            reject()
        await keyboard.up(action.key)
        state.keys.remove(action.key)
    elif op == 'keypress':
        if set(action.keys).intersection(state.keys):
            reject()
        await keyboard.press('+'.join(action.keys))
    elif op == 'type':
        if state.held:
            reject()
        await keyboard.insert_text(action.text)
    else:
        reject()
