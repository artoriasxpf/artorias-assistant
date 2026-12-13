"""Run with Python Playwright and Chromium, without a model key or user data."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

APP = Path(__file__).resolve().parents[1]
WEB = APP.parents[1] / "src/artorias_web"
sent = []


def respond(route):
    req = route.request
    path = urlsplit(req.url).path
    if path == "/":
        return route.fulfill(path=WEB / "index.html")
    if path.startswith("/static/"):
        return route.fulfill(path=WEB / path.removeprefix("/static/"))
    if path == "/bootstrap":
        return route.fulfill(json={"token": "test"})
    if not path.startswith("/api/"):
        return route.fulfill(status=404)
    assert req.headers["x-artorias-token"] == "test"
    if path.endswith("/sessions"):
        return route.fulfill(json={"id": "c"} if req.method == "POST" else [
            {"id": key, "title": "同名 · 项目"} for key in ("a", "b")])
    if path.endswith("/workspace"):
        return route.fulfill(json={"kind": "device_fs", "root": "/tmp/" + path.split("/")[3]})
    if path.endswith("/timeline"):
        return route.fulfill(json={"turns": [], "events": [], "cursor": 12, "next_before": None})
    if path.endswith("/messages"):
        sent.append((path, req.post_data_json))
    if path.endswith("/events"):
        if not sent or "/c/" not in path:
            return route.fulfill(body=": heartbeat\n\n")
        events = [
            ("message.accepted", sent[0][1]["text"]),
            ("assistant.delta", "正在整理"),
            ("assistant.final", "整理完成"),
            ("run.completed", ""),
        ]
        frames = []
        for seq, (kind, text) in enumerate(events, 13):
            event = dict(seq=seq, session="c", run="test", kind=kind, payload={"text": text})
            frames.append("data: " + json.dumps(event) + "\n\n")
        return route.fulfill(content_type="text/event-stream", body="".join(frames))
    route.fulfill(json=[])


with sync_playwright() as playwright:
    browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM"))
    page = browser.new_page(viewport={"width": 855, "height": 720})
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", respond)
    page.goto("http://127.0.0.1:8765/")
    css = (APP / "Resources/Desktop.css").read_text()
    script = (APP / "Resources/Desktop.js").read_text()
    page.evaluate("""() => {
        window.webkit = {messageHandlers: {desktop: {postMessage: state => window.state = state}}};
    }""")
    page.evaluate("() => { const desktopCSS = " + json.dumps(css) + ";\n" + script + "\n}")
    page.wait_for_function("state.sessions.length === 2")
    assert not page.locator(".sidebar").is_visible()
    page.evaluate("artoriasAction('select', 'b')")
    page.wait_for_function("state.sessions[1].active && document.querySelector('#workspace').title.endsWith('/b')")
    page.evaluate("artoriasAction('models')")
    page.wait_for_function("state.settings")
    page.evaluate("artoriasAction('new')")
    page.wait_for_function("state.sessions[0].id === 'c' && !state.settings")
    page.get_by_text("整理文件", exact=True).click()
    page.locator("#send").click()
    page.get_by_text("整理完成", exact=True).first.wait_for()
    assert len(sent) == 1 and sent[0][0] == "/api/sessions/c/messages"
    assert sent[0][1]["request_key"]
    for name in ("changes", "permissions", "files"):
        page.evaluate("artoriasAction('" + name + "')")
        page.locator("#projectDialog[open]").wait_for()
        page.keyboard.press("Escape")
    assert not errors, errors
    browser.close()
    print("Desktop bridge smoke test passed")
