"""Validate before tool execution and repair invalid arguments in one model call."""
from dataclasses import replace
from typing import Annotated, NotRequired, TypedDict

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.config import get_stream_writer
from langgraph.types import Command
from pydantic import ValidationError

from artorias_server.model_provider.structured import StructuredOutputError, prepare_structured
from artorias_server.runtime.budget import RequestTooLarge
from artorias_server.runtime.compaction import fit_structured
from artorias_server.runtime.model_activity import track_model_request
from artorias_server.tools.schemas.common import validation_feedback

from .context import repair_messages
from .registry import InvalidToolArguments


REPAIR_ERROR = "invalid_tool_arguments"


class RepairSnapshot(TypedDict):
    ids: list[str]
    messages: list[BaseMessage]
    malformed: dict[str, str | None]


class RepairState(AgentState):
    tool_repair_context: NotRequired[Annotated[RepairSnapshot | None, PrivateStateAttr]]


def submission_error(exc):
    return validation_feedback(exc) if isinstance(exc, ValidationError) else str(exc)[:1800]


def _invalid_fields(error):
    if isinstance(error, ValidationError):
        locations = [item["loc"] for item in error.errors(include_input=False)]
        if all(locations):
            return {location[0] for location in locations}
    if isinstance(error, InvalidToolArguments) and error.fields:
        return set(error.fields)
    return None


def _repair_fields(original, repaired, invalid):
    if invalid is None:
        return repaired
    return {
        **repaired,
        **{key: value for key, value in original.items() if key not in invalid},
    }


class ToolArgumentRepair(AgentMiddleware):
    state_schema = RepairState

    def __init__(self, registry, model, *, reserve=None):
        self.registry = registry
        self.model = model
        self.reserve = reserve

    async def awrap_model_call(self, request, handler):
        response = await handler(request)
        result = []
        ids = set()
        malformed = {}
        available = {name for tool in request.tools
                     if (name := getattr(tool, "name", None)) and self.registry.get(name)}
        for message in response.result:
            if isinstance(message, AIMessage):
                for call in message.invalid_tool_calls:
                    if available and (not call["name"] or (call["name"] in available and not call["id"])):
                        raise ValueError("invalid_tool_call_protocol: 无法识别工具名称或调用 ID")
                valid = [call for call in message.tool_calls if call["id"] and call["name"] in available]
                invalid = [call for call in message.invalid_tool_calls if call["id"] and call["name"] in available]
                ids.update(call["id"] for call in [*valid, *invalid])
                if invalid:
                    malformed.update({call["id"]: call["args"] for call in invalid})
                    # Route recoverable malformed JSON through the same tool layer.
                    # The raw malformed arguments stay in checkpoint metadata, not a future provider request.
                    message = message.model_copy(update={
                        "tool_calls": [*message.tool_calls, *[
                            {"id": call["id"], "name": call["name"], "args": {}, "type": "tool_call"}
                            for call in invalid
                        ]],
                        "invalid_tool_calls": [call for call in message.invalid_tool_calls if call not in invalid],
                    })
            result.append(message)

        snapshot = None
        if ids:
            history = [request.system_message] if request.system_message else []
            snapshot = {"ids": sorted(ids), "messages": [*history, *request.messages], "malformed": malformed}
        return ExtendedModelResponse(
            replace(response, result=result),
            Command(update={"tool_repair_context": snapshot}),
        )

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        contract = self.registry.get(call["name"])
        if contract is None or request.tool is None:
            return await handler(request)

        snapshot = request.state.get("tool_repair_context") or {}
        malformed = snapshot.get("malformed", {})
        original = malformed.get(call["id"], call["args"])
        invalid = None
        if call["id"] in malformed:
            problem = "工具参数无法解析为合法 JSON 对象。"
        else:
            try:
                contract.validate(call["args"])
            except (ValidationError, InvalidToolArguments) as exc:
                invalid = _invalid_fields(exc)
                problem = submission_error(exc)
            else:
                return await handler(request)

        writer = get_stream_writer()
        if call["id"] not in snapshot.get("ids", ()):
            return self._failure(call, "repair_context_unavailable", problem)
        assistant = next(
            (item for item in reversed(request.state["messages"]) if isinstance(item, AIMessage)
             and any(entry["id"] == call["id"] for entry in item.tool_calls)),
            None,
        )
        messages = repair_messages(snapshot["messages"], contract.tool, problem,
                                   call=call, assistant=assistant, original_args=original)
        details = {
            "tool": call["name"], "call_id": call["id"],
            "model": getattr(self.model, "model_name", None) or getattr(self.model, "model", None),
            "adapter": type(self.model).__name__,
        }

        def emit(kind, payload):
            writer({"kind": kind, "payload": {**payload, **details}})

        try:
            structured = prepare_structured(
                self.model, messages=messages, schema=contract.schema.model_json_schema(),
                schema_name=contract.schema.__name__,
            )
            structured, metrics = fit_structured(structured, self.model)
            if self.reserve is not None:
                self.reserve()
            emit("runtime.request_metrics", metrics)
            with track_model_request(emit, "tool_argument_repair"):
                result = await structured.invoke(config={"tags": ["nostream"]})
            usage = result.usage or {}
            emit("runtime.usage_metrics", {
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "output_bytes": result.output_bytes,
            })
            args = _repair_fields(original, result.data, invalid)
            try:
                validated = contract.validate(args)
            except InvalidToolArguments as exc:
                # Fixing the schema can uncover a semantic error. Reuse the
                # same repair response for those fields and validate again.
                additional = set(exc.fields)
                if invalid is None or not additional - invalid:
                    raise
                validated = contract.validate(_repair_fields(original, result.data, invalid | additional))
        except RequestTooLarge:
            code, detail = "repair_context_too_large", "原模型上下文与修复指令超过请求预算"
        except StructuredOutputError as exc:
            code, detail = exc.code, submission_error(exc)
        except (ValidationError, InvalidToolArguments) as exc:
            code, detail = REPAIR_ERROR, submission_error(exc)
        else:
            emit("tool.argument_repair", {"status": "repaired", "mode": result.mode})
            return await handler(request.override(tool_call={
                **call, "args": validated.model_dump(mode="python", exclude_unset=True),
            }))

        emit("tool.argument_repair", {"status": "failed", "error_code": code})
        return self._failure(call, code, f"原参数：{problem}\n修复结果：{detail}")

    @staticmethod
    def _failure(call, code, detail):
        return ToolMessage(
            name=call["name"], tool_call_id=call["id"], status="error",
            content=f"工具参数未通过校验（{code}）。{detail}",
            artifact={"code": code, "argument_repair_failed": True},
        )
