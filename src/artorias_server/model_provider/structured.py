"""Prepare and invoke one provider-specific structured response request."""
import json
import logging
import re
from copy import deepcopy
from dataclasses import dataclass

from langchain_core.messages import BaseMessage, SystemMessage

_FENCE = re.compile(r"^\s*```(?:json)?[^\S\r\n]*\r?\n(.*?)^\s*```[^\S\r\n]*$", re.I | re.M | re.S)
_LOG = logging.getLogger(__name__)
_CREDENTIAL = re.compile(
    r'(?i)(\bbearer\s+|\b(?:authorization|(?:x[-_])?api[-_]?key)\b["\']?\s*[:=]\s*["\']?(?:bearer\s+)?)[^\s"\',;]+'
)


class StructuredOutputError(ValueError):
    def __init__(self, code, detail, *, raw="", provider_error=None):
        super().__init__(detail)
        self.code = code
        self.raw = raw
        self.provider_error = provider_error or {}


def _provider_error(exc, model):
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        message = body.get("message")
        code = body.get("code") or body.get("type")
    else:
        message = body if isinstance(body, str) else getattr(exc, "message", None)
        code = None

    def redact(value, limit):
        if not isinstance(value, str):
            return None
        for attribute in ("api_key", "openai_api_key", "anthropic_api_key"):
            key = getattr(model, attribute, None)
            if hasattr(key, "get_secret_value"):
                key = key.get_secret_value()
            if isinstance(key, str) and key:
                value = value.replace(key, "[redacted]")
        value = _CREDENTIAL.sub(r"\1[redacted]", value)
        return value[:limit] + ("…" if len(value) > limit else "")

    return {
        "http_status": getattr(exc, "status_code", None),
        "provider_request_id": redact(getattr(exc, "request_id", None), 256),
        "provider_error_code": redact(code, 256),
        "provider_error_message": redact(message, 2000),
    }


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


def restore_defaults(value, schema, root):
    if not isinstance(value, (list, dict)):
        return value
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
    if "anyOf" in schema:
        # Preserve exact shapes when an optional value has multiple object variants.
        variants = [item for item in schema["anyOf"] if item.get("type") != "null"]
        if len(variants) == 1:
            return restore_defaults(value, variants[0], root)
        for variant in variants:
            target = root["$defs"][variant["$ref"].rsplit("/", 1)[-1]] if "$ref" in variant else variant
            if isinstance(value, dict) and target.get("type") == "object":
                fields = target.get("properties", {})
                if value.keys() <= fields.keys() and all(
                    key not in value or value[key] == field["const"]
                    for key, field in fields.items() if "const" in field
                ):
                    return restore_defaults(value, target, root)
        return value
    if isinstance(value, list):
        return [restore_defaults(item, schema.get("items", {}), root) for item in value]
    fields = schema.get("properties", {})
    required = set(schema.get("required", ()))
    return {
        key: restore_defaults(item, fields.get(key, {}), root)
        for key, item in value.items()
        if not (item is None and key in fields and key not in required
                and {"type": "null"} not in fields[key].get("anyOf", ()))
    }


@dataclass(frozen=True)
class StructuredRequest:
    target: object
    messages: list[BaseMessage] | list[dict]
    schema: dict
    mode: str
    options: dict

    @property
    def envelope(self):
        return self.options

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
            diagnostic = _provider_error(exc, self.target)
            model = getattr(self.target, "model_name", None) or getattr(self.target, "model", None)
            _LOG.warning("structured model request failed model=%r mode=%s diagnostics=%r",
                         model, self.mode, diagnostic)
            raise StructuredOutputError(
                "provider_request_failed", f"结构化模型请求失败（{type(exc).__name__}）",
                provider_error=diagnostic,
            ) from exc

        raw_output = reply.text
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
    mode = getattr(model, "structured_output_mode", "json_object")
    if mode not in {"json_object", "openai_schema", "anthropic_schema"}:
        raise StructuredOutputError("structured_output_unsupported", "所选模型未配置结构化正文输出")
    options = {}
    if mode == "openai_schema":
        options["response_format"] = {"type": "json_schema", "json_schema": {
            "name": schema_name, "strict": True, "schema": _openai_schema(deepcopy(schema)),
        }}
    elif mode == "anthropic_schema":
        from anthropic import transform_schema

        options["output_config"] = {"format": {"type": "json_schema", "schema": transform_schema(schema)}}
    elif mode == "json_object":
        options["response_format"] = {"type": "json_object"}
        messages = _json_object_messages(messages, schema)
    return StructuredRequest(model, messages, schema, mode, options)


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
    if not raw:
        raise StructuredOutputError("empty_structured_output", "模型返回的正文为空。")
    blocks = _FENCE.findall(raw) if not raw.startswith("{") else []
    try:
        payload = json.loads(blocks[0] if len(blocks) == 1 else raw)
    except json.JSONDecodeError as exc:
        raise StructuredOutputError("invalid_structured_json", "必须返回有效的 JSON 对象。", raw=raw) from exc
    if not isinstance(payload, dict):
        raise StructuredOutputError("invalid_structured_output", "必须返回有效的 JSON 对象。", raw=raw)
    return restore_defaults(payload, schema, schema) if mode == "openai_schema" else payload
