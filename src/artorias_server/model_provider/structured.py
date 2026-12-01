"""Generate one schema-bound response and validate it against the canonical model."""
import json
import os
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Generic, TypeVar
from urllib.parse import urlsplit

from langchain_core.messages import BaseMessage
from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)
_OUTPUT_TOOL = "submit_structured_output"
_FENCE = re.compile(r"^\s*```(?:json)?[^\S\r\n]*\r?\n(.*?)^\s*```[^\S\r\n]*$", re.I | re.M | re.S)


class StructuredOutputError(ValueError):
    def __init__(self, code, detail, *, raw="", retryable=False):
        super().__init__(detail)
        self.code = code
        self.raw = raw
        self.retryable = retryable


@dataclass(frozen=True)
class StructuredResult(Generic[T]):
    value: T
    mode: str
    request_id: str | None
    usage: dict | None


def _schema_nodes(schema):
    yield schema
    for section in ("properties", "$defs"):
        for child in schema.get(section, {}).values():
            yield from _schema_nodes(child)
    for section in ("anyOf", "allOf", "oneOf"):
        for child in schema.get(section, []):
            yield from _schema_nodes(child)
    if isinstance(schema.get("items"), dict):
        yield from _schema_nodes(schema["items"])


def _contains_open_object(schema):
    return any(node.get("type") == "object" and "properties" not in node
               and node.get("additionalProperties") is not False for node in _schema_nodes(schema))


def _openai_schema(schema):
    # The transport requires every property. A null sentinel for defaulted
    # fields is decoded before canonical validation.
    for node in _schema_nodes(schema):
        for key in ("default", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum"):
            node.pop(key, None)
        if "const" in node:
            node["enum"] = [node.pop("const")]
        if node.get("type") != "object":
            continue
        properties = node.get("properties", {})
        required = set(node.get("required", ()))
        for name, field in properties.items():
            if name not in required and {"type": "null"} not in field.get("anyOf", ()):
                properties[name] = {"anyOf": [field.copy(), {"type": "null"}]}
        node["required"] = list(properties)
        node["additionalProperties"] = False
    return schema


def _restore_defaults(value, schema, root):
    if not isinstance(value, (list, dict)):
        return value
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
    if "anyOf" in schema:
        # Preserve exact shapes when an optional value has multiple object variants.
        variants = [item for item in schema["anyOf"] if item.get("type") != "null"]
        if len(variants) == 1:
            return _restore_defaults(value, variants[0], root)
        return value
    if isinstance(value, list):
        return [_restore_defaults(item, schema.get("items", {}), root) for item in value]
    fields = schema.get("properties", {})
    required = set(schema.get("required", ()))
    return {
        key: _restore_defaults(item, fields.get(key, {}), root)
        for key, item in value.items()
        if not (item is None and key in fields and key not in required
                and {"type": "null"} not in fields[key].get("anyOf", ()))
    }


def _mode(model, schema):
    from langchain_anthropic import ChatAnthropic
    from langchain_deepseek import ChatDeepSeek
    from langchain_openai import ChatOpenAI

    override = os.getenv("ARTORIAS_STRUCTURED_OUTPUT_MODE", "auto")
    if override == "auto":
        override = getattr(model, "structured_output_mode", "auto")
    if override != "auto":
        allowed = {"tool"}
        if isinstance(model, ChatDeepSeek):
            allowed.add("json_object")
        elif isinstance(model, ChatOpenAI):
            allowed.update(("json_object", "openai_schema"))
        elif isinstance(model, ChatAnthropic):
            allowed.add("anthropic_schema")
        elif getattr(model, "structured_output_mode", None) == "json_object":
            allowed.add("json_object")
        if override not in allowed:
            raise StructuredOutputError("structured_output_unsupported", f"当前模型不支持配置的结构化协议 {override}")
        if override.endswith("_schema") and _contains_open_object(schema):
            if override == "openai_schema":
                return "json_object"
            return "tool"
        return override

    profile = getattr(model, "profile", None) or {}
    if isinstance(model, ChatDeepSeek):
        return "json_object" if urlsplit(str(model.api_base)).hostname == "api.deepseek.com" else "tool"
    if isinstance(model, ChatOpenAI):
        official = not model.openai_api_base or urlsplit(str(model.openai_api_base)).hostname == "api.openai.com"
        if official and profile.get("structured_output"):
            return "json_object" if _contains_open_object(schema) else "openai_schema"
    if isinstance(model, ChatAnthropic):
        official = not model.anthropic_api_url or urlsplit(str(model.anthropic_api_url)).hostname == "api.anthropic.com"
        if official and profile.get("structured_output") and not _contains_open_object(schema):
            return "anthropic_schema"
    if hasattr(model, "bind_tools"):
        return "tool"
    raise StructuredOutputError("structured_output_unsupported", "模型适配器未声明结构化输出能力")


def validation_feedback(error):
    issues = []
    for issue in error.errors(include_input=False, include_url=False, include_context=False)[:12]:
        path = ""
        for part in issue["loc"]:
            path += f"[{part}]" if isinstance(part, int) else ("." if path else "") + str(part)
        issues.append(f"{path or '参数'}: {issue['msg']}")
    return "；".join(issues)[:1800]


async def generate_structured(
    model, *, messages: list[BaseMessage] | list[dict], output_model: type[T],
    measure: Callable[[dict], object] | None = None,
    activity: AbstractContextManager | None = None,
    report_usage: Callable[[dict | None, int], object] | None = None, config=None,
) -> StructuredResult[T]:
    schema = output_model.model_json_schema()
    mode = _mode(model, schema)
    envelope = {}
    kwargs = {}
    target = model
    if mode == "tool":
        envelope = {"tools": [{"type": "function", "function": {
            "name": _OUTPUT_TOOL, "description": "Return the requested structured data.", "parameters": schema,
        }}], "tool_choice": _OUTPUT_TOOL}
        try:
            target = model.bind_tools(**envelope)
        except NotImplementedError as exc:
            raise StructuredOutputError("structured_output_unsupported", "当前模型适配器不支持结构化工具输出") from exc
    elif mode == "openai_schema":
        kwargs["response_format"] = {"type": "json_schema", "json_schema": {
            "name": output_model.__name__, "strict": True, "schema": _openai_schema(output_model.model_json_schema()),
        }}
    elif mode == "anthropic_schema":
        from anthropic import transform_schema

        kwargs["output_config"] = {"format": {"type": "json_schema", "schema": transform_schema(schema)}}
    elif mode == "json_object":
        kwargs["response_format"] = {"type": "json_object"}

    if mode == "json_object":
        instruction = "仅返回一个 JSON 对象，遵循以下 JSON Schema。\n" + json.dumps(schema, ensure_ascii=False)
        if messages and isinstance(messages[-1], dict):
            messages = [*messages, {"role": "user", "content": instruction}]
        else:
            from langchain_core.messages import HumanMessage

            messages = [*messages, HumanMessage(content=instruction)]
    if measure:
        measure({**envelope, **kwargs, "messages": [
            item.model_dump() if isinstance(item, BaseMessage) else item for item in messages
        ]})
    if config is not None:
        kwargs["config"] = config
    from anthropic import APIError as AnthropicAPIError
    from openai import APIError as OpenAIAPIError

    try:
        with activity if activity is not None else nullcontext():
            reply = await target.ainvoke(messages, **kwargs)
    except (OpenAIAPIError, AnthropicAPIError) as exc:
        raise StructuredOutputError("provider_request_failed", f"结构化模型请求失败（{type(exc).__name__}）") from exc
    if report_usage is not None:
        output_bytes = len(json.dumps(
            [reply.content, reply.tool_calls, reply.invalid_tool_calls],
            ensure_ascii=False, default=str,
        ).encode("utf-8"))
        report_usage(reply.usage_metadata, output_bytes)
    raw = reply.text.strip()
    metadata = reply.response_metadata
    stop = metadata.get("stop_reason") or metadata.get("finish_reason")
    incomplete_reason = (metadata.get("incomplete_details") or {}).get("reason")
    if stop in {"length", "max_tokens"} or incomplete_reason == "max_output_tokens":
        raise StructuredOutputError(
            "structured_output_truncated", "模型输出达到长度上限，请保留关键信息并提交完整参数。", raw=raw, retryable=True,
        )
    refused = isinstance(reply.content, list) and any(
        isinstance(block, dict) and block.get("type") == "refusal" for block in reply.content
    )
    if (refused or stop in {"refusal", "content_filter"} or incomplete_reason == "content_filter"
            or reply.additional_kwargs.get("refusal")):
        raise StructuredOutputError("structured_output_refused", "模型拒绝了结构化请求")
    try:
        if mode == "tool":
            calls = reply.tool_calls
            if reply.invalid_tool_calls or len(calls) != 1 or calls[0]["name"] != _OUTPUT_TOOL:
                raise StructuredOutputError(
                    "invalid_structured_output", "需要一次合法的结构化参数提交。", raw=raw, retryable=True,
                )
            payload = calls[0]["args"]
        else:
            if not raw:
                raise StructuredOutputError("empty_structured_output", "模型返回的正文为空。", retryable=True)
            blocks = _FENCE.findall(raw) if not raw.startswith("{") else []
            payload = json.loads(blocks[0] if len(blocks) == 1 else raw)
        if mode == "openai_schema":
            payload = _restore_defaults(payload, schema, schema)
        value = output_model.model_validate(payload, strict=True)
    except json.JSONDecodeError as exc:
        raise StructuredOutputError(
            "invalid_structured_json", "必须返回有效的 JSON 对象。", raw=raw, retryable=True,
        ) from exc
    except ValidationError as exc:
        invalid = raw or json.dumps(payload, ensure_ascii=False)
        raise StructuredOutputError("invalid_structured_output", validation_feedback(exc), raw=invalid, retryable=True) from exc
    return StructuredResult(value, mode, metadata.get("id") or reply.id, reply.usage_metadata)
