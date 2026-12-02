"""Prepare and invoke one provider-specific structured response request."""
import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from urllib.parse import urlsplit

from langchain_core.messages import BaseMessage, SystemMessage

_OUTPUT_TOOL = "submit_structured_output"
_FENCE = re.compile(r"^\s*```(?:json)?[^\S\r\n]*\r?\n(.*?)^\s*```[^\S\r\n]*$", re.I | re.M | re.S)


class StructuredOutputError(ValueError):
    def __init__(self, code, detail, *, raw=""):
        super().__init__(detail)
        self.code = code
        self.raw = raw


@dataclass(frozen=True)
class StructuredResult:
    data: dict
    mode: str
    request_id: str | None
    usage: dict | None
    output_bytes: int
    raw_output: str = ""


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


@dataclass(frozen=True)
class StructuredRequest:
    target: object
    messages: list[BaseMessage] | list[dict]
    schema: dict
    mode: str
    options: dict
    tools: dict

    @property
    def envelope(self):
        return {**self.tools, **self.options}

    def request_payload(self):
        return {**self.envelope, "messages": [
            item.model_dump() if isinstance(item, BaseMessage) else item for item in self.messages
        ]}

    async def invoke(self, *, config=None):
        from anthropic import APIError as AnthropicAPIError
        from openai import APIError as OpenAIAPIError

        kwargs = self.options if config is None else {**self.options, "config": config}
        try:
            reply = await self.target.ainvoke(self.messages, **kwargs)
        except (OpenAIAPIError, AnthropicAPIError) as exc:
            raise StructuredOutputError(
                "provider_request_failed", f"结构化模型请求失败（{type(exc).__name__}）"
            ) from exc

        raw_output = reply.text
        if self.mode == "tool":
            wire_calls = reply.additional_kwargs.get("tool_calls")
            raw_output = json.dumps(wire_calls or [*reply.tool_calls, *reply.invalid_tool_calls],
                                    ensure_ascii=False, default=str) if (
                wire_calls or reply.tool_calls or reply.invalid_tool_calls
            ) else raw_output
        try:
            data = _decode(reply, self.mode, self.schema)
        except StructuredOutputError as exc:
            exc.raw = raw_output
            raise
        return StructuredResult(
            data, self.mode, reply.response_metadata.get("id") or reply.id, reply.usage_metadata,
            len(json.dumps([reply.content, reply.tool_calls, reply.invalid_tool_calls],
                           ensure_ascii=False, default=str).encode()),
            raw_output,
        )


def _json_object_messages(messages, schema):
    # JSON mode needs a textual schema because the endpoint only enforces JSON syntax.
    instruction = "仅返回一个 JSON 对象，遵循以下 JSON Schema。\n" + json.dumps(schema, ensure_ascii=False)
    first = messages[0] if messages else None
    if isinstance(first, dict):
        if first.get("role") == "system" and isinstance(first.get("content"), str):
            system = {**first, "content": first["content"] + "\n\n" + instruction}
            return [system, *messages[1:]]
        return [{"role": "system", "content": instruction}, *messages]
    if isinstance(first, SystemMessage):
        content = first.content
        joined = content + "\n\n" + instruction if isinstance(content, str) else [
            *content, {"type": "text", "text": instruction},
        ]
        return [first.model_copy(update={"content": joined}), *messages[1:]]
    return [SystemMessage(content=instruction), *messages]


def prepare_structured(model, *, messages, schema, schema_name):
    """Apply the provider protocol to caller-owned messages and a JSON Schema."""
    mode = _mode(model, schema)
    options, tools = {}, {}
    target = model
    if mode == "tool":
        tools = {"tools": [{"type": "function", "function": {
            "name": _OUTPUT_TOOL, "description": "Return the requested structured data.", "parameters": schema,
        }}], "tool_choice": _OUTPUT_TOOL}
        try:
            target = model.bind_tools(**tools)
        except NotImplementedError as exc:
            raise StructuredOutputError("structured_output_unsupported", "当前模型适配器不支持结构化工具输出") from exc
    elif mode == "openai_schema":
        options["response_format"] = {"type": "json_schema", "json_schema": {
            "name": schema_name, "strict": True, "schema": _openai_schema(deepcopy(schema)),
        }}
    elif mode == "anthropic_schema":
        from anthropic import transform_schema

        options["output_config"] = {"format": {"type": "json_schema", "schema": transform_schema(schema)}}
    elif mode == "json_object":
        options["response_format"] = {"type": "json_object"}
        messages = _json_object_messages(messages, schema)
    return StructuredRequest(target, messages, schema, mode, options, tools)


def _decode(reply, mode, schema):
    raw = reply.text.strip()
    metadata = reply.response_metadata
    stop = metadata.get("stop_reason") or metadata.get("finish_reason")
    incomplete = (metadata.get("incomplete_details") or {}).get("reason")
    if stop in {"length", "max_tokens"} or incomplete == "max_output_tokens":
        raise StructuredOutputError("structured_output_truncated", "模型输出达到长度上限。", raw=raw)
    refused = isinstance(reply.content, list) and any(
        isinstance(block, dict) and block.get("type") == "refusal" for block in reply.content
    )
    if (refused or stop in {"refusal", "content_filter"} or incomplete == "content_filter"
            or reply.additional_kwargs.get("refusal")):
        raise StructuredOutputError("structured_output_refused", "模型拒绝了结构化请求")
    if mode == "tool":
        calls = reply.tool_calls
        if reply.invalid_tool_calls or len(calls) != 1 or calls[0]["name"] != _OUTPUT_TOOL:
            raise StructuredOutputError("invalid_structured_output", "需要一次合法的结构化参数提交。", raw=raw)
        payload = calls[0]["args"]
    else:
        if not raw:
            raise StructuredOutputError("empty_structured_output", "模型返回的正文为空。")
        blocks = _FENCE.findall(raw) if not raw.startswith("{") else []
        try:
            payload = json.loads(blocks[0] if len(blocks) == 1 else raw)
        except json.JSONDecodeError as exc:
            raise StructuredOutputError("invalid_structured_json", "必须返回有效的 JSON 对象。", raw=raw) from exc
    if not isinstance(payload, dict):
        raise StructuredOutputError("invalid_structured_output", "必须返回有效的 JSON 对象。", raw=raw)
    return _restore_defaults(payload, schema, schema) if mode == "openai_schema" else payload
