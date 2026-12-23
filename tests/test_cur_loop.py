import asyncio
import json
import time
from typing import get_args

import httpx
import pytest
from cur_fixtures import tool_response
from test_cur_queue import job

from artorias_device.cur.policy import POLICIES
from artorias_device.cur.queue import DeviceQueue
from artorias_device.cur.worker import CurWorker, Outcome
from artorias_device.cur.migration import migrate
from artorias_runtime.storage.sqlite import Store
from artorias_shared.cur.contracts import (
    ActionType,
    Capabilities,
    Decision,
    DesktopSurface,
    Observation,
    Receipt,
)
from artorias_device.cur.model import (
    DecisionContext,
    ModelConfig,
    OpenAICompatibleCurModel,
)

PNG = b"\x89PNG\r\n\x1a\nframe"


def obs(n, epoch=1):
    return Observation(observation_id=f"o{n}", surface_id="window", epoch=epoch, url="")


def test_policies_cover_all_actions():
    assert set(get_args(ActionType)) == set(POLICIES)


@pytest.mark.parametrize("interrupted", [False, True])
def test_native_desktop_loop(tmp_path, interrupted):
    q = DeviceQueue(tmp_path / "cur.sqlite")
    d = job()
    d.request = d.request.model_copy(update={"surface": DesktopSurface(kind="desktop", app_id="fixture")})
    q.submit(d)
    requests = []
    samples = []

    class Driver:
        capabilities = Capabilities(
            surfaces=["desktop"],
            actions=["wait", "screenshot", "click"],
            modes=["visual"],
            coordinate_click=True,
        )

        async def initial(self, job, epoch):
            return obs(0, epoch), (PNG,)

        async def dispatch(self, job, epoch, seq, action):
            assert action.type == "screenshot"
            return Outcome(Receipt(action_id=str(seq), execution="returned"), surface_id="window")

        async def sample(self, job, epoch, action, outcome):
            row = q.query("SELECT * FROM cur_actions ORDER BY seq DESC")[0]
            assert row["receipt"] and row["observation_id"] is None
            assert time.time() * 1000 - row["receipt_ms"] >= row["delay_ms"] - 2
            samples.append(action.type)
            return obs(len(samples), epoch), (PNG + bytes([len(samples)]),)

        async def close(self, job):
            pass

    def handle(req):
        body = json.loads(req.content)
        requests.append(body)
        if len(requests) == 1:
            return tool_response(
                ("wait", dict(surface_id="window", duration_ms=100)),
                ("click", dict(surface_id="window", observation_id="o0", target=dict(kind="point", x=2, y=4)))
                if interrupted
                else ("screenshot", dict(surface_id="window")),
                text="Inspect change",
            )
        if len(requests) == 2:
            return tool_response(("get_step_detail", dict(step_seq=1)))
        return tool_response(("finish", dict(kind="done", reason="Verified change")))

    model = OpenAICompatibleCurModel(
        ModelConfig("https://example.org", "fixture", "test", True), transport=httpx.MockTransport(handle)
    )
    asyncio.run(CurWorker(q, model, Driver(), lambda _: True).execute(*q.claim()))
    assert json.loads(q.get("d")["result"])["status"] == "candidate_done", q.snapshot("d", 0)
    assert samples == (["wait"] if interrupted else ["wait", "screenshot"])
    assert len(requests) == 3
    assert json.loads(requests[0]["messages"][-1]["content"][0]["text"])["observation"]["observation_id"] == "o0"
    results = [m for m in requests[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["call_0", "call_1"]
    assert json.loads(results[-1]["content"])["status"] == ("not_executed" if interrupted else "returned")
    assert len([p for p in requests[2]["messages"][-1]["content"] if p["type"] == "image_url"]) == 3
    assert [s["kind"] for s in q.steps("d")] == ["act", "query", "done"]
    assert q.steps("d")[0]["output_observation_id"] == f"o{len(samples)}"
    assert q.observation("another", "o0") is None


def test_summary_uses_separate_unbound_model_and_original_steps(tmp_path, monkeypatch):
    q = DeviceQueue(tmp_path / "cur.sqlite")
    q.submit(job())
    d, epoch = q.claim()
    for n in range(1, 14):
        q.save_observation("d", epoch, obs(n), ())
        decision = Decision(
            kind="act", reason="history " * 110, action=dict(type="observe", surface_id="window")
        )
        q.start_step(
            "d",
            epoch,
            n,
            decision,
            [dict(name="observe", args={"surface_id": "window"}, id=f"id{n}", type="tool_call")],
            obs(n),
        )
        q.end_step("d", epoch, n, "completed", obs(n))
    monkeypatch.setenv("ARTORIAS_CUR_INPUT_TOKENS", "4800")
    monkeypatch.setenv("ARTORIAS_CUR_KEEP_STEPS", "2")
    ctx = DecisionContext(
        d.request,
        Capabilities(surfaces=["browser"], modes=["dom"], actions=["observe"]),
        obs(13),
        trace=q,
        epoch=epoch,
        delegation_id="d",
    )
    requests = []

    def handle(req):
        body = json.loads(req.content)
        requests.append(body)
        if "tools" not in body:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        dict(
                            index=0,
                            finish_reason="stop",
                            message=dict(role="assistant", content="Prior evidence"),
                        )
                    ]
                },
            )
        return tool_response(("finish", dict(kind="done", reason="OK")))

    model = OpenAICompatibleCurModel(
        ModelConfig("https://example.org", "fixture", "test"), transport=httpx.MockTransport(handle)
    )
    asyncio.run(model.decide(ctx))
    assert len(requests) > 1 and "tools" in requests[-1]
    assert all("tools" not in r for r in requests[:-1])
    assert json.loads(requests[0]["messages"][1]["content"])["steps"][0]["observation"]["observation_id"] == "o1"
    summary = q.summary("d")
    assert summary["start_seq"] == 1 and summary["end_seq"] < 13
    assert len(q.steps("d")) == 13
    assert summary["detail_ref"]["tool"] == "get_step_detail"
    q.recall("d", epoch, 14, dict(id="lookup", name="get_step_detail", args={"step_seq":1}))
    result = json.loads(q.query("SELECT result FROM cur_context_calls WHERE step_seq=14")[0]["result"])
    assert result["seq"] == 1 and result["observation_ids"] == ["o1"]
    assert [m["tool_call_id"] for m in requests[-1]["messages"] if m["role"] == "tool"] == [
        f"id{i}" for i in range(summary["end_seq"] + 1, 14)
    ]


@pytest.mark.parametrize("conflict", [False, True])
def test_move_legacy_tables_after_verification(tmp_path, conflict):
    store = Store(tmp_path / "app.sqlite")
    q = DeviceQueue(tmp_path / "cur.sqlite")
    with store.tx() as db:
        db.execute("CREATE TABLE cur_delegations(id PRIMARY KEY,unit_id,call_id,digest,payload,result)")
        db.execute("INSERT INTO cur_delegations VALUES('d','u','c','hash','{}','done')")
        db.execute("CREATE TABLE cur_transcript_offsets(delegation_id PRIMARY KEY,seq)")
        db.execute("INSERT INTO cur_transcript_offsets VALUES('d',42)")
    if conflict:
        with q.tx() as db:
            db.execute("INSERT INTO cur_transcript_offsets VALUES('d',99)")
        with pytest.raises(ValueError, match="Conflicting"):
            migrate(q.path, tmp_path / "app.sqlite")
        assert store.query("SELECT seq FROM cur_transcript_offsets")[0]["seq"] == 42
        assert store.query("SELECT * FROM cur_delegations")
        return
    for _ in range(2):
        migrate(q.path, tmp_path / "app.sqlite")
    assert not store.query("SELECT name FROM sqlite_master WHERE name LIKE 'cur_%'")
    assert q.query("SELECT seq FROM cur_transcript_offsets") == [{"seq": 42}]
    assert q.query("SELECT result FROM cur_delegations") == [{"result": "done"}]


def test_restart_samples_without_replaying_input_and_expires_only_media(tmp_path):
    from artorias_device.cur.model import ScriptedModel

    q = DeviceQueue(tmp_path / "cur.sqlite")
    q.submit(job())
    d, epoch = q.claim()
    before = obs(0).model_copy(update={"url": "https://example.com"})
    q.save_observation("d", epoch, before, (PNG,))
    decision = Decision(kind="act", reason="open", action={"type": "open", "url": "https://example.com"})
    n = q.reserve(d, epoch)
    q.start_step(
        "d",
        epoch,
        n,
        decision,
        [dict(name="open", args=dict(url="https://example.com"), id="call", type="tool_call")],
        before,
    )
    seq = q.reserve(d, epoch, action="open", step=n, call_id="call", delay=100, before="o0")
    q.record(d, epoch, seq, Receipt(action_id="a", execution="returned"), checkpoint={"progress": []})
    q.expire_media(2**40)
    assert list(q.images("d", q.observation("d", "o0"))) == [PNG]
    q.recover()

    class Driver:
        capabilities = Capabilities(surfaces=["browser"], actions=["open"], modes=["dom"])

        async def initial(self, job, epoch):
            assert time.time() * 1000 >= q.query("SELECT receipt_ms FROM cur_actions")[0]["receipt_ms"] + 99
            return obs(1, epoch).model_copy(update={"url": "https://example.com"}), ()

        async def close(self, job):
            pass

    model = ScriptedModel([dict(kind="done", reason="Confirmed")])
    asyncio.run(CurWorker(q, model, Driver(), lambda _: True).execute(*q.claim()))
    assert q.query("SELECT observation_id FROM cur_actions") == [dict(observation_id="o1")]
    assert q.steps("d")[0]["output_observation_id"] == "o1"
    assert json.loads(q.get("d")["result"])["status"] == "candidate_done"
    q.expire_media(2**40)
    assert q.observation("d", "o0") and not list(q.images("d", q.observation("d", "o0")))


def test_browser_initial_observation_is_blank_and_does_not_navigate(tmp_path):
    from unittest.mock import AsyncMock, Mock

    from artorias_device.browser.driver import BrowserDriver, Session, Tab

    tab = Tab(Mock(url="about:blank", screenshot=AsyncMock(return_value=PNG)))
    tab.page.is_closed.return_value = False
    driver = BrowserDriver(tmp_path, ["https://example.com"])
    driver._session = AsyncMock(return_value=Session(Mock(), tmp_path, tabs={tab.ref: tab}))
    state, images = asyncio.run(driver.initial_cur(("s", "r", "u"), "https://example.com", lambda _: True, True))
    assert state["url"] == "about:blank" and images == (PNG,)
    tab.page.goto.assert_not_called()


def test_native_browser_click_and_type_order_and_redaction(tmp_path):
    from test_cur_visual import setup_browser

    d, adapter, tab = setup_browser(tmp_path)
    tab.page.screenshot.return_value = PNG
    adapter.driver.initial_cur.return_value = (
        dict(tab_id="blank", url="about:blank", title="", text="", elements=[], observation_id="first"),
        (PNG,),
    )
    q = DeviceQueue(tmp_path / "cur.sqlite")
    q.submit(d)
    requests = []

    def handle(request):
        data = json.loads(request.content)
        requests.append(data)
        state = json.loads(data["messages"][-1]["content"][0]["text"])["observation"]
        if len(requests) == 1:
            assert state["url"] == "about:blank"
            return tool_response(("open", dict(url=d.request.surface.url)))
        if len(requests) == 2:
            ids = dict(surface_id="tab", observation_id=state["observation_id"])
            return tool_response(
                ("click", dict(ids, target=dict(kind="point", x=20, y=50))),
                ("type", dict(ids, text="private-fixture")),
                text="Fill input",
            )
        return tool_response(("finish", dict(kind="done", reason="Observed")))

    model = OpenAICompatibleCurModel(
        ModelConfig("https://example.org", "fixture", "test", True), transport=httpx.MockTransport(handle)
    )
    asyncio.run(CurWorker(q, model, adapter, adapter.live).execute(*q.claim()))
    assert json.loads(q.get("d")["result"])["status"] == "candidate_done", q.snapshot("d", 0)
    rows = q.query("SELECT * FROM cur_actions ORDER BY seq")
    assert [(a["kind"], a["step_seq"], a["delay_ms"]) for a in rows] == [
        ("open", 1, 500),
        ("click", 2, 150),
        ("type", 2, 150),
    ]
    assert rows[1]["observation_id"] == rows[2]["input_observation_id"]
    assert len(q.query("SELECT id FROM cur_observations")) == 4
    assert len(requests) == 3 and "private-fixture" not in json.dumps([requests[-1], rows, q.steps("d")])
    tab.page.keyboard.insert_text.assert_awaited_once_with("private-fixture")
    tab.page.wait_for_timeout.assert_not_called()
