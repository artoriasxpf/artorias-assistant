"""Provider-neutral decision interface and OpenAI-compatible vision adapter."""

import asyncio
import json
import logging
import os
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Callable, Protocol

import httpx
from langchain_openai import ChatOpenAI
from openai import APIStatusError

from .budget import ContextBudget
from artorias_shared.cur.contracts import Action, Capabilities, Decision, DelegateRequest, Observation, available_actions
from .history import Turn
from .inference import (
    InferenceOptions,
    SessionCursor,
    fingerprint,
    is_native_dashscope,
    message_hash,
    provider_for,
    session_enabled,
)
from .response_diagnostics import native_rejection
from .tool_context import QUERIES, Finish, build_messages, summary_messages, tools_for

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    model: str
    api_key: str
    media_enabled: bool = False
    inference: InferenceOptions = field(default_factory=InferenceOptions)

    @classmethod
    def from_env(cls):
        env_names = (
            "ARTORIAS_CUR_BASE_URL",
            "ARTORIAS_CUR_MODEL",
            "ARTORIAS_CUR_API_KEY",
        )
        values = [os.getenv(name, "").strip() for name in env_names]
        missing = [name for name, value in zip(env_names, values) if not value]
        if missing:
            raise ValueError(f"CUR requires {', '.join(missing)}")
        base_url, model, key = values
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL:
            url = None
        if not url or url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise ValueError("ARTORIAS_CUR_BASE_URL must be a plain HTTPS base URL")
        return cls(
            base_url,
            model,
            key,
            media_enabled=os.getenv("ARTORIAS_CUR_MEDIA_ENABLED") == "1",
            inference=InferenceOptions.from_env(),
        )


@dataclass(frozen=True)
class DecisionContext:
    request: DelegateRequest
    capabilities: Capabilities
    observation: Observation | None = None
    history: tuple[Turn, ...] = ()
    pending_action_id: str | None = None
    correction: str | None = None
    recovery: dict | None = None
    progress: tuple = ()
    dependencies: tuple = ()
    delegation_id: str | None = None
    decision_number: int | None = None

    trace: object | None = None
    epoch: int = 0
    authorized: Callable[[], bool] | None = None
    dynamic_files: bool = False
    published: tuple = ()

    def point_ready(self, images):
        return bool(
            self.capabilities.coordinate_click and images and self.observation and self.observation.media_refs
        )

    def startup_action(self, images):
        """Suggest an action for the model to take when browser input is not ready."""
        surface = self.request.surface
        if surface.kind != "browser":
            return None
        actions = self.actions()
        if self.observation is None or self.observation.url == "about:blank":
            if not self.recovery and "open" in actions:
                return {"type": "open", "url": surface.url}
            if "list_surfaces" in actions:
                return {"type": "list_surfaces"}
        elif self.capabilities.visual_only and not self.point_ready(images):
            if "screenshot" in actions:
                return {"type": "screenshot", "surface_id": self.observation.surface_id}
            if "observe" in actions:
                return {
                    "type": "observe",
                    "surface_id": self.observation.surface_id,
                    "mode": "visual",
                }
        return None

    def authorized_actions(self):
        return available_actions(self.request, self.capabilities.actions, dynamic_files=self.dynamic_files)

    def actions(self):
        actions = self.authorized_actions()
        if self.observation and self.observation.url == "about:blank":
            actions = [a for a in actions if a == "open"]
        if not self.observation:
            actions = [
                a for a in actions if a in ("open", "list_surfaces", "observe", "screenshot", "wait", "close")
            ]
        if self.recovery and self.recovery.get("read_only"):
            actions = [a for a in actions if a in ("observe", "list_surfaces", "wait", "screenshot", "zoom")]
        return actions


@dataclass(frozen=True)
class ModelReply:
    decision: Decision
    latency_ms: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    calls: tuple = ()
    metrics: dict = field(default_factory=dict)


class CurModel(Protocol):
    async def decide(self, context: DecisionContext, images: tuple[bytes, ...] = ()) -> ModelReply: ...


class InvalidModelOutput(ValueError):
    def __init__(self, message, *, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics


class OpenAICompatibleCurModel:
    def __init__(self, config: ModelConfig, *, transport=None):
        self.config = config
        self.transport = transport
        self.provider = provider_for(config)
        self.cursors = OrderedDict()
        self._client = None
        self._loop = None

    async def aclose(self):
        self.cursors.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @asynccontextmanager
    async def connection(self):
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:
            if self._client is not None:
                if not self._loop.is_closed():
                    await self.aclose()
                else:
                    self.cursors.clear()
            self._loop = loop
            self._client = httpx.AsyncClient(
                transport=self.transport,
                timeout=45,
                follow_redirects=False,
                trust_env=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=60),
            )
        yield self._client

    def chat(self, client, *, session=False):
        extra = {}
        reasoning = None
        if self.config.inference.disable_thinking:
            if self.provider == "qwen":
                if session:
                    reasoning = {"effort": "none"}
                else:
                    extra["enable_thinking"] = False
            elif self.provider == "deepseek":
                extra["thinking"] = {"type": "disabled"}
        return ChatOpenAI(
            model=self.config.model,
            base_url=self.config.base_url,
            api_key=self.config.api_key,
            http_async_client=client,
            timeout=45,
            max_retries=0,
            temperature=0,
            extra_body=extra or None,
            use_responses_api=session,
            reasoning=reasoning,
            default_headers={"x-dashscope-session-cache": "enable"} if session else None,
        )

    async def decide(self, context, images=()):
        if images and not self.config.media_enabled:
            raise ValueError("Visual media disabled")
        budget = ContextBudget.resolve(
            self.provider,
            self.config.model,
            native_qwen=is_native_dashscope(httpx.URL(self.config.base_url).host or ""),
        )
        available = tools_for(context, images)
        names = {tool["function"]["name"] for tool in available}
        session = bool(
            session_enabled(self.config)
            and context.delegation_id
            and context.trace
            and context.decision_number is not None
        )
        tools = tools_for(context, images, stable=True) if session else available
        started = time.monotonic()
        key = context.delegation_id
        # Pop before calling. Any error or invalid response leaves no reusable cursor.
        cursor = self.cursors.pop(key, None)
        reused = False
        retained_tokens = 0
        async with self.connection() as client:
            chat = self.chat(client)
            model = self.chat(client, session=True) if session else chat

            async def summarize(body):
                if context.authorized and not context.authorized():
                    raise PermissionError()
                answer = await chat.ainvoke(summary_messages(body))
                if answer.response_metadata.get("finish_reason") in (
                    "length",
                    "content_filter",
                ):
                    raise InvalidModelOutput("Incomplete CUR summary")
                return answer.text

            messages = await build_messages(
                context, images, tools, summarize, available=available, budget=budget
            )
            full_cost = budget.cost(messages, tools)
            delta = cursor.delta(context, messages, tools) if session and cursor else None
            renewal = None
            if delta is not None and cursor.tokens + budget.cost(delta, []) >= budget.trigger:
                messages = await build_messages(
                    context,
                    images,
                    tools,
                    summarize,
                    available=available,
                    budget=budget,
                    force_summary=True,
                )
                full_cost = budget.cost(messages, tools)
                renewal = "token_budget"
                delta = None
            elif session and cursor and delta is None:
                renewal = "history_changed"

            async def invoke(bound, inputs, **kwargs):
                if context.authorized and not context.authorized():
                    raise PermissionError()
                return await bound.ainvoke(inputs, **kwargs)

            bound = model.bind_tools(tools)
            if delta is not None:
                try:
                    response = await invoke(
                        bound,
                        delta,
                        previous_response_id=cursor.response_id,
                        store=True,
                    )
                    reused = True
                    retained_tokens = cursor.tokens
                except APIStatusError as exc:
                    if exc.status_code not in (400, 404, 410):
                        raise
                    logger.info("CUR session continuation rejected; rebuilding from local history")
                    renewal = "continuation_rejected"
                    delta = None
            if not reused:
                try:
                    response = await invoke(bound, messages, **({"store": True} if session else {}))
                except APIStatusError as exc:
                    if not session or exc.status_code not in (400, 404, 405, 422):
                        raise
                    # A deployment may not expose the Responses API. Preserve the
                    # same local messages and retry using native Chat Completions.
                    logger.warning("CUR session unavailable; using full-context Chat Completions")
                    session = False
                    response = await invoke(chat.bind_tools(available), messages)
        if os.getenv("ARTORIAS_CUR_LOG_MODEL_RESPONSE") == "1":
            logger.warning(
                "cur.model.raw_response %s",
                json.dumps(
                    dict(
                        delegation_id=context.delegation_id,
                        decision=context.decision_number,
                        model=self.config.model,
                        content=response.text,
                    )
                ),
            )
        calls = response.tool_calls
        if diagnostics := native_rejection(response, names):
            diagnostics.update(model=self.config.model, provider=self.provider)
            logger.warning("cur.model.rejected %s", json.dumps(dict(
                diagnostics, delegation_id=context.delegation_id, decision=context.decision_number,
            )))
            raise InvalidModelOutput("Expected complete, uniquely identified native tool calls", diagnostics=diagnostics)
        reason = response.text.strip()[:1000] or " → ".join(c["name"] for c in calls)
        first = calls[0]
        if any(c["name"] in (*QUERIES, "finish") for c in calls):
            if len(calls) != 1:
                raise InvalidModelOutput("Recall and finish must be called alone")
            if first["name"] == "finish":
                decision = Decision(**Finish.model_validate(first["args"]).model_dump())
            else:
                QUERIES[first["name"]].model_validate(first["args"])
                decision = Decision(kind="query", reason=reason)
        else:
            for call in calls:
                if "type" in call["args"] or (
                    call["name"] == "wait"
                    and (not call["args"].get("duration_ms") or "value" in call["args"])
                ):
                    raise InvalidModelOutput("Use named tool arguments and explicit wait duration")
                Action.model_validate(dict(call["args"], type=call["name"]))
            decision = Decision(
                kind="act",
                reason=reason,
                action=dict(first["args"], type=first["name"]),
            )
        usage = response.usage_metadata or {}
        response_id = response.response_metadata.get("id")
        if (
            session
            and response_id
            and decision.kind in ("act", "query")
            and not (context.correction or context.recovery)
        ):
            tokens = max(
                usage.get("input_tokens") or 0,
                retained_tokens + budget.cost(delta, []) if reused else full_cost,
            )
            tokens += usage.get("output_tokens") or 0
            self.cursors[key] = SessionCursor(
                response_id,
                context.epoch,
                context.decision_number,
                fingerprint(tools),
                tuple(map(message_hash, messages[:-1])),
                fingerprint(calls),
                tokens,
            )
            while len(self.cursors) > 32:
                self.cursors.popitem(last=False)
        details = usage.get("input_token_details") or {}
        metrics = dict(
            input_budget=budget.limit,
            local_tokens=full_cost,
            session_reset_reason=renewal,
            session_tokens=self.cursors[key].tokens if key in self.cursors else None,
            provider=self.provider,
            session_cache=session,
            session_reused=reused,
            cached_tokens=details.get("cache_read"),
            cache_creation_tokens=details.get("cache_creation"),
        )
        return ModelReply(
            decision,
            int((time.monotonic() - started) * 1000),
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            tuple(calls),
            metrics,
        )


class ScriptedModel:
    """Deterministic replacement for offline integration/replay; never accesses a provider."""

    def __init__(self, decisions):
        self.decisions = iter(decisions)
        self.observations = []

    async def decide(self, context, images=()):
        self.observations.append((context, len(images)))
        item = next(self.decisions)
        if callable(item):
            item = item(context)
        return ModelReply(Decision.model_validate(item))
