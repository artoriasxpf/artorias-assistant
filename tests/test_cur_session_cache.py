import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from artorias_shared.cur.contracts import Capabilities, DelegateRequest
from artorias_device.cur.inference import InferenceOptions, provider_for
from artorias_device.cur.model import DecisionContext, ModelConfig, OpenAICompatibleCurModel
from cur_fixtures import tool_response

PNG = b"\x89PNG\r\n\x1a\nfixture"


class Trace:
    def __init__(self):
        self.rows = []
        self.saved = {"summary": "", "end_seq": 0}

    def summary(self, job):
        return self.saved

    def steps(self, job, after):
        return [row for row in self.rows if row["seq"] > after]


def response(seq):
    return httpx.Response(200, json={
        "id": f"resp_{seq}", "object": "response", "created_at": 1,
        "model": "qwen3.8-flash", "status": "completed",
        "output": [{"id": f"fc_{seq}", "type": "function_call",
                    "call_id": f"call_{seq}", "name": "wait",
                    "arguments": '{"surface_id":"tab","duration_ms":500}', "status": "completed"}],
        "usage": {"input_tokens": 200, "output_tokens": 20, "total_tokens": 220,
                  "input_tokens_details": {"cached_tokens": 100},
                  "output_tokens_details": {"reasoning_tokens": 0}},
        "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    })


def config(**kwargs):
    return ModelConfig("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3.8-flash", "fake", True,
                       InferenceOptions(**kwargs))


def context(trace):
    return DecisionContext(
        DelegateRequest(surface={"kind": "browser", "url": "https://example.com"},
                        goal="inspect", success_criteria=["ready"]),
        Capabilities(surfaces=["browser"], actions=["wait", "click"], modes=["hybrid"]),
        trace=trace, delegation_id="job", decision_number=1)


def append(trace, ctx, reply):
    trace.rows.append({"seq": ctx.decision_number, "reason": reply.decision.reason,
                       "kind": "act", "calls": list(reply.calls), "results": [{"status": "completed"}]})


@pytest.mark.parametrize("reset", ["images", "summary", "expired", "different_job", "epoch", "redacted"])
def test_session_protocol(reset, monkeypatch):
    requests = []
    trace = Trace()
    ctx = context(trace)

    def handler(req):
        body = json.loads(req.content)
        requests.append(body)
        assert req.url.path.endswith("/responses")
        assert req.headers["x-dashscope-session-cache"] == "enable"
        if reset == "expired" and len(requests) == 2:
            assert body["previous_response_id"] == "resp_1"
            return httpx.Response(404, json={"error": {"message": "expired"}})
        return response(len(requests))

    async def run():
        model = OpenAICompatibleCurModel(config(),
                                         transport=httpx.MockTransport(handler))
        try:
            first = await model.decide(ctx, (PNG,))
            assert first.metrics["session_cache"]
            assert first.metrics["cached_tokens"] == 100
            append(trace, ctx, first)
            second_ctx = replace(ctx, decision_number=2)
            if reset == "summary":
                trace.saved = {"summary": "compacted", "end_seq": 1}
            elif reset == "different_job":
                second_ctx = replace(second_ctx, delegation_id="other")
            elif reset == "epoch":
                second_ctx = replace(second_ctx, epoch=1)
            elif reset == "redacted":
                trace.rows[0]["calls"][0] = dict(trace.rows[0]["calls"][0], args={"duration_ms": 600})
            second = await model.decide(second_ctx, (PNG,))
            if reset == "images":
                assert second.metrics["session_reused"]
                assert len(requests[1]["input"]) == 2
                assert requests[1]["input"][0]["type"] == "function_call_output"
                assert requests[1]["previous_response_id"] == "resp_1"
                append(trace, second_ctx, second)
                monkeypatch.setenv("ARTORIAS_CUR_INPUT_TOKENS", str(int(second.metrics["session_tokens"] * 1.25)))
                third = await model.decide(replace(ctx, decision_number=3), (PNG,))
                assert not third.metrics["session_reused"]
            else:
                assert not second.metrics["session_reused"]
            assert "previous_response_id" not in requests[-1]
            assert requests[0]["tools"] == requests[-1]["tools"]
        finally:
            await model.aclose()
    asyncio.run(run())


def test_disabled_and_generic_are_stateless():
    for cfg in (config(session_cache=False), replace(config(), base_url="https://example.com/v1")):
        def handler(req):
            assert req.url.path.endswith("/chat/completions")
            assert "x-dashscope-session-cache" not in req.headers
            return tool_response(("wait", {"surface_id": "tab", "duration_ms": 500}))
        async def run():
            model = OpenAICompatibleCurModel(cfg, transport=httpx.MockTransport(handler))
            try:
                assert not (await model.decide(context(Trace()))).metrics["session_cache"]
            finally:
                await model.aclose()
        asyncio.run(run())


@pytest.mark.parametrize("disable_thinking", [True, False])
def test_qianwen_gateway_uses_chat_with_qwen_inference_options(disable_thinking, monkeypatch):
    monkeypatch.delenv("ARTORIAS_CUR_INPUT_TOKENS", raising=False)
    cfg = replace(config(disable_thinking=disable_thinking),
                  base_url="https://maas.qianwenaiapi.com/compatible-mode/v1")

    def handler(req):
        assert req.url.path == "/compatible-mode/v1/chat/completions"
        assert "x-dashscope-session-cache" not in req.headers
        body = json.loads(req.content)
        if disable_thinking:
            assert body["enable_thinking"] is False
        else:
            assert "enable_thinking" not in body
        return tool_response(("wait", {"surface_id": "tab", "duration_ms": 500}))

    async def run():
        model = OpenAICompatibleCurModel(cfg, transport=httpx.MockTransport(handler))
        try:
            reply = await model.decide(context(Trace()))
            assert reply.metrics["provider"] == "qwen"
            assert reply.metrics["session_cache"] is False
            assert reply.metrics["input_budget"] == 96_000
        finally:
            await model.aclose()

    asyncio.run(run())


def test_unsupported_endpoint_falls_back_to_chat():
    paths = []
    trace = Trace()

    def handler(req):
        paths.append(req.url.path)
        if req.url.path.endswith("/responses"):
            return httpx.Response(404, json={"error": {"message": "not supported"}})
        assert "x-dashscope-session-cache" not in req.headers
        assert json.loads(req.content)["enable_thinking"] is False
        return tool_response(("wait", {"surface_id": "tab", "duration_ms": 500}))

    async def run():
        model = OpenAICompatibleCurModel(config(), transport=httpx.MockTransport(handler))
        try:
            reply = await model.decide(context(trace))
            assert reply.metrics["session_cache"] is False
            assert reply.metrics["session_reused"] is False
            assert not model.cursors
        finally:
            await model.aclose()
    asyncio.run(run())
    assert paths == ["/compatible-mode/v1/responses", "/compatible-mode/v1/chat/completions"]


def test_session_default_and_workspace_provider(monkeypatch):
    monkeypatch.delenv("ARTORIAS_CUR_SESSION_CACHE", raising=False)
    assert InferenceOptions.from_env().session_cache
    cfg = replace(config(), base_url="https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")
    assert provider_for(cfg) == "qwen"
    monkeypatch.setenv("ARTORIAS_CUR_SESSION_CACHE", "0")
    assert not InferenceOptions.from_env().session_cache
