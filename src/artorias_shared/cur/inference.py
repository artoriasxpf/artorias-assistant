"""Provider-specific inference settings and bounded, job-local Responses cursors."""

import hashlib
import json
import os
from dataclasses import dataclass

import httpx
from langchain_core.messages import AIMessage


@dataclass(frozen=True)
class InferenceOptions:
    session_cache: bool = True
    disable_thinking: bool = True

    @classmethod
    def from_env(cls):
        return cls(
            session_cache=os.getenv("ARTORIAS_CUR_SESSION_CACHE", "1") != "0",
            disable_thinking=os.getenv("ARTORIAS_CUR_DISABLE_THINKING", "1") != "0",
        )


QWEN_COMPATIBLE_GATEWAY = "maas.qianwenaiapi.com"
QWEN_MODEL_PREFIXES = ("qwen3.5-", "qwen3.6-", "qwen3.7-", "qwen3.8-", "qwen4-")


def is_native_dashscope(host: str) -> bool:
    return host in (
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com",
    ) or host.endswith(".maas.aliyuncs.com")


def provider_for(config):
    host = httpx.URL(config.base_url).host or ""
    if config.model.startswith(QWEN_MODEL_PREFIXES) and (
        is_native_dashscope(host) or host == QWEN_COMPATIBLE_GATEWAY
    ):
        return "qwen"
    if host == "api.deepseek.com" and config.model.startswith(("deepseek-flash", "deepseek-v4")):
        return "deepseek"
    return "generic"


def session_enabled(config):
    return (
        config.inference.session_cache
        and config.model.startswith(QWEN_MODEL_PREFIXES)
        and is_native_dashscope(httpx.URL(config.base_url).host or "")
    )


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def message_hash(message):
    return fingerprint(
        dict(
            type=message.type,
            content=message.content,
            **(
                {"tool_calls": message.tool_calls}
                if isinstance(message, AIMessage)
                else {"tool_call_id": message.tool_call_id}
                if message.type == "tool"
                else {}
            ),
        )
    )


@dataclass(frozen=True)
class SessionCursor:
    response_id: str
    epoch: int
    decision: int
    tools_hash: str
    prefix: tuple[str, ...]
    calls_hash: str
    tokens: int

    def delta(self, ctx, messages, tools):
        # The local journal is authoritative. Compression, trimming, corrections,
        # epoch changes and redacted or absent tool calls invalidate continuation.
        if (
            ctx.epoch != self.epoch
            or ctx.decision_number != self.decision + 1
            or ctx.recovery
            or ctx.correction
            or fingerprint(tools) != self.tools_hash
        ):
            return None
        n = len(self.prefix)
        if len(messages) <= n + 1 or tuple(map(message_hash, messages[:n])) != self.prefix:
            return None
        answer = messages[n]
        if not isinstance(answer, AIMessage) or fingerprint(answer.tool_calls) != self.calls_hash:
            return None
        delta = messages[n + 1 :]
        return delta
