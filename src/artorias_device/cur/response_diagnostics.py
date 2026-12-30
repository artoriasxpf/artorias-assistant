"""Bounded diagnostics for rejected native tool calls."""

import re


_IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,100}\Z')
_NUMERIC_ARGS = frozenset({'duration_ms', 'delta_x', 'delta_y', 'amount', 'count', 'step_seq'})
_NAMED_KEYS = frozenset({
    'Control', 'Meta', 'Alt', 'Shift', 'Enter', 'Escape', 'Backspace', 'Tab',
    'Space', 'Delete', 'ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown',
    'Home', 'End', 'PageUp', 'PageDown',
})
_MODIFIERS = frozenset({'Control', 'Meta', 'Alt', 'Shift'})


def safe_identifier(value):
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def summarize_call(call, names):
    args = call.get("args")
    call_id = safe_identifier(call.get("id"))
    name = safe_identifier(call.get("name"))
    result = {"name": name, "id": call_id, "available": name in names}
    if not isinstance(args, dict):
        if isinstance(args, str):
            result["unparsed_argument_chars"] = len(args)
        return result

    result["argument_fields"] = [name for key in list(args)[:20] if (name := safe_identifier(key))]
    safe = {
        key: value for key, value in args.items()
        if key in _NUMERIC_ARGS and type(value) is int and -1_000_000 <= value <= 1_000_000
    }
    keys = args.get("keys")
    if isinstance(keys, list) and 1 <= len(keys) <= 6 and all(isinstance(key, str) for key in keys):
        is_chord = bool(_MODIFIERS.intersection(keys))
        safe["keys"] = [
            key if key in _NAMED_KEYS or (is_chord and re.fullmatch(r'[A-Za-z0-9]', key)) else "[redacted]"
            for key in keys
        ]
    if safe:
        result["action_parameters"] = safe
    return result


def native_rejection(response, names):
    calls = response.tool_calls
    invalid = response.invalid_tool_calls
    finish_reason = response.response_metadata.get("finish_reason")
    status = response.response_metadata.get("status")
    reasons = []
    if invalid:
        reasons.append("unparsed_tool_calls")
    if not 1 <= len(calls) <= 8:
        reasons.append("no_tool_calls" if not calls else "too_many_tool_calls")
    if len({call["id"] for call in calls}) != len(calls):
        reasons.append("duplicate_tool_call_ids")
    if any(not call["id"] for call in calls):
        reasons.append("missing_tool_call_id")
    if any(call["name"] not in names for call in calls):
        reasons.append("unavailable_tool")
    if finish_reason in ("length", "content_filter"):
        reasons.append("incomplete_finish")
    if status in ("incomplete", "failed", "cancelled"):
        reasons.append("incomplete_response")
    if not reasons:
        return None
    return {
        "reasons": reasons,
        "response_id": safe_identifier(response.response_metadata.get("id")),
        "finish_reason": safe_identifier(finish_reason),
        "response_status": safe_identifier(status),
        "tool_call_count": len(calls),
        "invalid_tool_call_count": len(invalid),
        "tool_calls": [summarize_call(call, names) for call in calls[:8]],
        "invalid_tool_calls": [summarize_call(call, names) for call in invalid[:8]],
        "available_tools": sorted(names),
    }
