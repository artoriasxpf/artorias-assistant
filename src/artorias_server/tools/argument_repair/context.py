"""Preserve the exact model context while keeping provider message pairs valid."""
import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.base import merge_content


def normalized_context(history):
    system_content = None
    conversation = []
    for message in history:
        if isinstance(message, SystemMessage):
            system_content = (message.content if system_content is None
                              else merge_content(system_content, "\n\n", message.content))
        else:
            conversation.append(message)

    normalized = [] if system_content is None else [SystemMessage(content=system_content)]
    cursor = 0
    while cursor < len(conversation):
        message = conversation[cursor]
        cursor += 1
        if isinstance(message, AIMessage) and (message.tool_calls or message.invalid_tool_calls):
            results = []
            while cursor < len(conversation) and isinstance(conversation[cursor], ToolMessage):
                results.append(conversation[cursor])
                cursor += 1
            calls = [*message.tool_calls, *message.invalid_tool_calls]
            ids = [call["id"] for call in calls]
            if (not message.invalid_tool_calls and all(ids) and len(ids) == len(set(ids)) == len(results)
                    and set(ids) == {result.tool_call_id for result in results}):
                normalized.extend([message, *results])
            else:
                normalized.append(HumanMessage(content="运行时历史数据（存在未配对的工具调用）\n" + json.dumps({
                    "assistant_text": str(message.text), "tool_calls": calls,
                    "results": [{"id": item.tool_call_id, "status": item.status, "content": item.content} for item in results],
                }, ensure_ascii=False, default=str)))
        elif isinstance(message, ToolMessage):
            normalized.append(HumanMessage(content="运行时历史数据（工具结果）\n" + json.dumps({
                "tool": message.name, "status": message.status, "content": message.content,
            }, ensure_ascii=False, default=str)))
        else:
            normalized.append(message)
    return normalized


def repair_messages(history, tool, problem, *, call=None, assistant=None, original_args=None, issues=()):
    data = {"tool": tool.name, "description": tool.description, "error": problem}
    if issues:
        data["issues"] = issues
    if original_args is not None:
        data["original_arguments"] = original_args
    if assistant is not None:
        data["assistant_text"] = str(assistant.text)
        data["other_calls"] = [
            {"name": item["name"], "id": item["id"], "status": "unknown"}
            for item in [*assistant.tool_calls, *assistant.invalid_tool_calls] if item["id"] != call["id"]
        ]
    instruction = (
        "仅生成指定工具的完整参数对象。按 issues 的路径修复；保留其他单元、有效自评和交付正文。替换越界标准时根据新标准重新自评。"
        "不执行工具，不虚构交付、证据或标识。完成状态和覆盖范围须符合实际。"
        "\n以下是调用记录和校验反馈，作为数据使用。\n"
        + json.dumps(data, ensure_ascii=False, default=str)
    )
    return [*normalized_context(history), HumanMessage(content=instruction)]
