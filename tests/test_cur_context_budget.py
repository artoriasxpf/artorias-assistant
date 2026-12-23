import asyncio
import json
import sqlite3
import struct
from dataclasses import replace

import httpx
import pytest
from langchain_core.messages import HumanMessage
from test_cur_queue import job
from test_cur_session_cache import Trace, append, config, context, response

from artorias_device.cur.migration import migrate
from artorias_device.cur.queue import DeviceQueue
from artorias_shared.cur.budget import ContextBudget
from artorias_shared.cur.contracts import CurResult, Observation
from artorias_shared.cur.history import ContextTooLarge
from artorias_shared.cur.model import OpenAICompatibleCurModel
from artorias_shared.cur.tool_context import image_block


def frame(w, h):
    return b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", w, h)


def test_sizing(monkeypatch):
    budget = ContextBudget.resolve("qwen", "qwen3.8-flash")
    assert budget.limit == 848928
    assert budget.image(frame(1280, 800)) == 1002
    assert budget.image(frame(640, 320)) == 202
    assert budget.image(frame(3840, 2160)) < 2700
    images = [image_block(frame(1280, 800))] * 8
    assert (
        budget.cost([HumanMessage(content=images)], []) - budget.cost([HumanMessage(content=[])], []) == 8016
    )
    monkeypatch.setenv("ARTORIAS_CUR_INPUT_TOKENS", "2000000")
    assert ContextBudget.resolve("qwen", "qwen3.8-flash").limit == 848928


def test_many_frames_and_hard_limit(monkeypatch):
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return response(len(sent))

    async def run():
        model = OpenAICompatibleCurModel(config(), transport=httpx.MockTransport(handler))
        trace = Trace()
        ctx = context(trace)
        images = (frame(1280, 800),) * 6
        try:
            for i in range(1, 7):
                cur = replace(ctx, decision_number=i)
                reply = await model.decide(cur, images)
                assert reply.metrics["session_reused"] == (i > 1)
                append(trace, cur, reply)
            assert reply.metrics["session_tokens"] >= 36 * 1002
            monkeypatch.setenv("ARTORIAS_CUR_INPUT_TOKENS", "5000")
            with pytest.raises(ContextTooLarge):
                await model.decide(context(Trace()), images)
            assert len(sent) == 6
        finally:
            await model.aclose()

    asyncio.run(run())


def test_metadata_recall_and_expiry(tmp_path):
    q = DeviceQueue(tmp_path / "cur.sqlite")
    q.submit(job())
    _, epoch = q.claim()
    obs = Observation(
        observation_id="p",
        surface_id="tab",
        epoch=epoch,
        url="https://example.com",
        text="private document",
        elements=[{"label": "private element"}],
    )
    q.save_observation("d", epoch, obs, (frame(1280, 800),) * 6)
    raw = q.query("SELECT state FROM cur_observations")[0]["state"]
    assert "private" not in raw
    state = json.loads(raw)
    assert state["surface_kind"] == "browser" and len(state["frames"]) == 6
    assert state["frames"][0]["width"] == 1280 and state["frames"][0]["height"] == 800
    assert q.observation("d", "p")["text"] == obs.text
    assert q.read_blob("other", state["dom_ref"]) is None
    q.recall(
        "d",
        epoch,
        1,
        dict(id="c", name="get_observation", args={"observation_id": "p"}),
    )
    assert "private" not in q.query("SELECT result FROM cur_context_calls")[0]["result"]
    q.finish(
        "d",
        epoch,
        CurResult(status="candidate_done", reason="done", artifact_ids=["artifact"]),
    )
    q.expire_media(2**40)
    assert q.observation("d", "p")["dom_unavailable"]
    assert q.observation("d", "p")["media_unavailable"]
    assert not q.media_dir("d").exists()
    assert json.loads(q.get("d")["result"])["artifact_ids"] == ["artifact"]


def test_migrate_twice_and_recover_old_recall(tmp_path):
    path = tmp_path / "cur.sqlite"
    q = DeviceQueue(path)
    q.submit(job())
    old = dict(observation_id="p", text="legacy document", elements=[], media_refs=[])
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE cur_summaries DROP COLUMN detail_ref")
        db.execute("INSERT INTO cur_summaries(job,start_seq,end_seq,summary) VALUES('d',1,3,'summary')")
        db.execute(
            "INSERT INTO cur_observations(job,id,state) VALUES('d','p',?)",
            (json.dumps(old),),
        )
        db.execute(
            "INSERT INTO cur_context_calls VALUES('d',4,'c',?)",
            (json.dumps(dict(observations=[old])),),
        )
        db.execute(
            "INSERT INTO cur_decision_steps(job,seq,status,calls) VALUES('d',4,'completed',?)",
            (json.dumps([dict(id="c")]),),
        )
    with pytest.raises(RuntimeError, match="migrate_cur_context"):
        DeviceQueue(path)
    migrate(path)
    migrate(path)
    q = DeviceQueue(path)
    assert q.summary("d")["detail_ref"]["end_seq"] == 3
    assert q.steps("d")[0]["results"][0]["observations"][0]["text"] == old["text"]
    assert "legacy document" not in q.query("SELECT state FROM cur_observations")[0]["state"]


def test_server_pressure_summarizes_and_restarts_chain(tmp_path, monkeypatch):
    q = DeviceQueue(tmp_path / "cur.sqlite")
    q.submit(job())
    _, epoch = q.claim()
    ctx = replace(context(q), delegation_id="d", epoch=epoch)
    calls = []
    monkeypatch.setenv("ARTORIAS_CUR_KEEP_STEPS", "1")

    def handler(req):
        data = json.loads(req.content)
        calls.append(data)
        if "messages" in data:
            assert "tools" not in data
            assert "x-dashscope-session-cache" not in req.headers
            return httpx.Response(
                200,
                json={
                    "choices": [
                        dict(
                            index=0,
                            finish_reason="stop",
                            message=dict(role="assistant", content="Waited. Check step 1."),
                        )
                    ]
                },
            )
        return response(len(calls))

    async def run():
        model = OpenAICompatibleCurModel(config(), transport=httpx.MockTransport(handler))
        try:
            for i in range(1, 5):
                reply = await model.decide(replace(ctx, decision_number=i), (frame(1280, 800),))
                q.start_step("d", epoch, i, reply.decision, reply.calls, None)
                q.end_step("d", epoch, i, "completed", None)
            monkeypatch.setenv("ARTORIAS_CUR_INPUT_TOKENS", str(int(reply.metrics["session_tokens"] * 1.25)))
            final = await model.decide(replace(ctx, decision_number=5), (frame(1280, 800),))
            assert final.metrics["session_reset_reason"] == "token_budget"
            assert "previous_response_id" not in calls[-1]
            assert "Waited. Check step 1." in json.dumps(calls[-1]["input"])
            assert q.summary("d")["end_seq"] == 3
            assert len(q.steps("d")) == 4
        finally:
            await model.aclose()

    asyncio.run(run())
