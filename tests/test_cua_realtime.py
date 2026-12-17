import asyncio
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError
from test_browser_use import browser

from artorias_runtime.cua.browser import Batch, Step
from artorias_runtime.cua.journal import Journal, install
from artorias_runtime.permissions import tool_call
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tools.browser import BrowserService
from artorias_shared.cua import ControlStopped

pytest_plugins = ["test_browser_use"]


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "fill", "value": "x"},
        {"op": "click", "element_ref": "e1"},
        {"op": "scroll", "amount": 0},
        {"op": "focus", "element_ref": "e2", "value": "x"},
        {"op": "select", "element_ref": "e1", "value": "x", "script": "alert(1)"},
    ],
)
def test_closed_action_schema(bad):
    with pytest.raises(ValidationError):
        Step(**bad)


def test_journal_reentry_and_expiry(tmp_path):
    store = Store(tmp_path / "journal.db")
    install(store)
    plan = Batch(tab_id="t", observation_id="o", actions=[{"op": "scroll", "amount": 100}] * 2)
    j = Journal(store, "u", "c", plan, {"scope": "s"})
    j.start(True)
    j.dispatch(0)
    assert (
        store.query("select execution_status from cua_actions order by ordinal")[0]["execution_status"]
        == "unknown"
    )
    with pytest.raises(ControlStopped):
        j.start(True)
    with pytest.raises(ValueError):
        j.dispatch(0)
    j.confirm(0, 3)
    with store.tx() as db:
        db.execute("update cua_grants set expires=0")
    with pytest.raises(ControlStopped, match="grant_expired"):
        j.dispatch(1)


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "overlay",
        "replace",
        "input",
        "reject",
        "delayed",
        "obscured",
        "sensitive",
        "takeover",
        "navigate",
    ],
)
def test_chromium_batch(tmp_path, website, scenario):
    url = website[0]
    driver = browser(tmp_path, url)
    store = Store(tmp_path / "runtime.db")
    service = BrowserService(store, driver, realtime=True)
    run = {"session": "s", "id": "r", "unit_id": "u", "task_id": "task", "task_step_id": "step"}
    scope = service.scope(run)
    service.assert_live = Mock()
    tools = {t.name: t for t in service.tools(run, None, None)}
    approve = Mock(return_value="reject" if scenario == "reject" else "approve")

    async def invoke(name, obs, cid, **args):
        token = tool_call.set(cid)
        try:
            return await tools[name].ainvoke(
                dict(tab_id=obs["tab_id"], observation_id=obs["observation_id"], **args)
            )
        finally:
            tool_call.reset(token)

    async def exercise():
        obs = await driver.open(scope, url)
        page = driver.sessions[scope].tabs[obs["tab_id"]].page
        field = next(e["ref"] for e in obs["elements"] if e["name"] == "Name")
        sel = next(e["ref"] for e in obs["elements"] if e["role"] == "combobox")
        first = await invoke("browser_read_many", obs, "read", refs=[field, sel])
        assert len(first["rows"]) == 2
        second = await invoke(
            "browser_read_many", obs, "read2", refs=[field, sel], baseline=first["baseline"]
        )
        assert second["unchanged"] and not second["rows"]
        steps = [
            {"op": "focus", "element_ref": field},
            {"op": "fill", "element_ref": field, "value": "ZR1"},
            {"op": "select", "element_ref": sel, "value": "y"},
        ]
        if scenario == "overlay":
            await page.evaluate("""document.querySelector('#name').onfocus=()=>{
                const d=document.createElement('dialog');d.innerText='Ad';document.body.append(d);d.showModal()};void 0""")
        if scenario == "obscured":
            await page.evaluate("""document.querySelector('#name').onfocus=()=>{
                const d=document.createElement('div');d.style='position:fixed;inset:0;z-index:1000';document.body.append(d)};void 0""")
        if scenario == "replace":
            await page.evaluate(
                "document.querySelector('#name').onfocus=function(){this.replaceWith(this.cloneNode())};void 0"
            )
        if scenario == "input":
            await page.keyboard.press("Shift")
        if scenario == "delayed":
            await page.evaluate("""document.querySelector('#name').oninput=()=>{
                setTimeout(()=>document.querySelector('#state').innerText='ready',180)};void 0""")
            steps.insert(2, {"op": "wait_text", "value": "ready"})
        if scenario == "sensitive":
            steps[0]["element_ref"] = next(e["ref"] for e in obs["elements"] if e["sensitive"])
        if scenario == "navigate":
            await page.evaluate("""document.querySelector('#name').onfocus=()=>{
                history.pushState({},'', '/other')};void 0""")
        if scenario == "takeover":
            steps.insert(1, {"op": "wait_text", "value": "never"})

            async def take_over():
                async with asyncio.timeout(4):
                    while not store.query(
                        "select 1 from cua_actions where ordinal=1 and execution_status='unknown'"
                    ):
                        await asyncio.sleep(0.01)
                    await page.keyboard.press("Shift")

            task = asyncio.create_task(take_over())
        out = await invoke("browser_batch", obs, "call", actions=steps)
        if scenario == "takeover":
            await task
            assert out["next_action"] == "handoff" and out["verified_prefix"] == [0]
            assert out["not_started"] == [2, 3] and "observation" not in out
        if scenario == "navigate":
            assert out["reason"] == "page_navigated", out
        if scenario in ("success", "delayed"):
            assert out["status"] == "completed", out
            assert await page.locator("#name").input_value() == "ZR1"
            assert await page.locator("select").input_value() == "y"
            assert out["verified_prefix"] == list(range(len(steps)))
            assert len(store.query("select * from cua_actions where effect_status='verified'")) == len(steps)
            if scenario == "success":
                again = await invoke("browser_batch", out["observation"], "call2", actions=steps)
                assert again["status"] == "completed", again
                assert approve.call_count == 1
                subset = await invoke("browser_batch", again["observation"], "subset", actions=steps[:1])
                assert subset["status"] == "completed" and approve.call_count == 1
                again = subset
                steps[1]["value"] = "different"
                await invoke("browser_batch", again["observation"], "call3", actions=steps)
                assert approve.call_count == 2
        else:
            assert out["status"] in ("interrupted", "rejected"), out
            assert await page.locator("#name").input_value() == ""
            assert await page.locator("select").input_value() == "x"
            if scenario in ("input", "sensitive"):
                assert not approve.called
            if scenario == "input":
                assert out["next_action"] == "handoff"
            if scenario in ("replace", "overlay", "obscured"):
                assert out["reason"] in ("stale_target", "unexpected_overlay", "target_obscured"), out
                assert out["not_started"] == [1, 2]

    async def main():
        try:
            with patch("artorias_runtime.cua.browser.interrupt", approve):
                await exercise()
        finally:
            await driver.close()

    asyncio.run(main())


def test_batch_through_scheduler(tmp_path, website):
    """A graph interrupt and re-entry must not dispatch a prefix twice."""
    import json

    from task_fixtures import finish_message, plan_item
    from test_general_execution import Model, call

    from artorias_local_app.bootstrap import create_engine
    from artorias_runtime.scheduler.service import Scheduler
    from artorias_runtime.tasks.executor import TaskRuntime
    from artorias_runtime.tasks.models import Plan

    url = website[0]
    driver = browser(tmp_path, url)
    store = Store(tmp_path / "runtime.db")
    rid = store.submit(store.session(), "fill text", "request")["id"]
    service = BrowserService(store, driver, realtime=True)

    def messages():
        yield call("browser_open", {"url": url}, "open")
        (session,) = driver.sessions.values()
        (tab,) = session.tabs.values()
        field = next(ref for ref, (item, _) in tab.observation["elements"].items() if item["name"] == "Name")
        yield call(
            "browser_batch",
            {
                "tab_id": tab.ref,
                "observation_id": tab.observation["id"],
                "actions": [
                    {"op": "focus", "element_ref": field},
                    {"op": "fill", "element_ref": field, "value": "ZR1"},
                ],
            },
            "batch",
        )
        yield finish_message("done")

    async def planner(_):
        return Plan(kind="tasks", items=[plan_item("a", "fill text", allowed_tool_groups=["browser"])])

    model = Model(disable_streaming=True, messages=messages())
    engine = create_engine(tmp_path, store, model_factory=lambda: model, browser_service=service)
    scheduler = Scheduler(store, TaskRuntime(tmp_path, store, engine, planner))

    async def drive():
        for _ in range(8):
            job = store.claim()
            if not job:
                break
            await scheduler.execute(job)

    async def run():
        try:
            await drive()
            assert not store.query("SELECT * FROM cua_actions")
            (approval,) = store.query("SELECT seq,payload FROM events WHERE kind='approval.requested'")
            (item,) = json.loads(approval["payload"])["requests"]
            assert item["tool"] == "browser_batch"
            store.decide(rid, {item["request_id"]: "approve"}, approval["seq"])
            await drive()
            assert store.query("SELECT cursor,status FROM cua_batches") == [
                {"cursor": 2, "status": "completed"}
            ]
            assert len(store.query("SELECT * FROM cua_actions WHERE effect_status='verified'")) == 2
            assert store.query("SELECT status FROM runs")[0]["status"] == "completed"
        finally:
            await driver.close()

    asyncio.run(run())


def test_restart_keeps_ambiguous_action_and_revokes_grant(tmp_path):
    store = Store(tmp_path / "restart.db")
    install(store)
    plan = Batch(tab_id="t", observation_id="o", actions=[{"op": "scroll", "amount": 200}] * 2)
    j = Journal(store, "u", "c", plan, {})
    j.start(True)
    j.dispatch(0)
    store.recover()
    assert not j.approved()
    assert store.query("select status from cua_batches") == [{"status": "interrupted"}]
    assert store.query("select reason from cua_actions order by ordinal") == [
        {"reason": "restart_unknown"},
        {"reason": None},
    ]


def test_scroll_timeout_and_legacy_action(tmp_path, website):
    url = website[0]
    driver = browser(tmp_path, url)
    store = Store(tmp_path / "scroll.db")
    service = BrowserService(store, driver, realtime=True)
    run = {"session": "s", "id": "r", "unit_id": "u", "task_id": "task", "task_step_id": "step"}
    scope = service.scope(run)
    service.assert_live = Mock()
    batch = next(t for t in service.tools(run, None, None) if t.name == "browser_batch")

    async def exercise():
        obs = await driver.open(scope, url)
        tab = obs["tab_id"]
        page = driver.sessions[scope].tabs[tab].page
        await page.evaluate("document.body.style.minHeight='5000px'")
        out = await batch.ainvoke(
            {
                "tab_id": tab,
                "observation_id": obs["observation_id"],
                "actions": [
                    {"op": "scroll", "amount": 700},
                    {"op": "wait_text", "value": "never-ready"},
                    {"op": "scroll", "amount": 700},
                ],
            }
        )
        assert out["verified_prefix"] == [0] and out["reason"] == "condition_timeout"
        assert out["not_started"] == [2]
        assert await page.evaluate("scrollY") == 700
        result = await driver.act(scope, "click", tab, out["observation"]["observation_id"], "e1")
        assert "changed" in result["observation"]["text"]
        assert driver.sessions[scope].tabs[tab].monitor is None

    async def main():
        token = tool_call.set("scroll")
        try:
            with patch("artorias_runtime.cua.browser.interrupt", return_value="approve"):
                await exercise()
        finally:
            tool_call.reset(token)
            await driver.close()

    asyncio.run(main())
