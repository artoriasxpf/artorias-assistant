"""Describe invalid fields and apply a complete model reply to the affected arguments."""
from collections import defaultdict

from pydantic import ValidationError

from .registry import InvalidToolArguments


ITEM_KEYS = {"units": "key", "criterion_claims": "id", "deliveries": "artifact_id",
             "milestones": "key", "blocker_changes": "id"}


def issues_for(error, original, tool):
    if isinstance(error, InvalidToolArguments):
        return [{"path": [name], "hint": str(error), "code": "invalid_argument"} for name in error.fields]
    issues = []
    for err in error.errors(include_url=False):
        path = list(err["loc"])
        ctx = err.get("ctx", {})
        issue = {"path": path, "code": err["type"], "hint": err["msg"]}
        issue.update({key: ctx[key] for key in ("actual", "allowed", "item") if key in ctx})
        if len(path) >= 2 and path[0] in ITEM_KEYS and isinstance(path[1], int):
            rows = original.get(path[0])
            if isinstance(rows, list) and path[1] < len(rows) and isinstance(rows[path[1]], dict):
                issue.setdefault("item", rows[path[1]].get(ITEM_KEYS[path[0]]))
        if "actual" not in issue and isinstance(err.get("input"), (str, float, int, bool)):
            issue["actual"] = str(err["input"])[:240]
        if "expected" in ctx:
            issue["allowed"] = ctx["expected"]
        if tool == "finish_step" and path == ["final_text"]:
            issue["hint"] += " 例如仅提交 step_outcome=partial 仍缺正文。用 final_text 告知用户实际交付和剩余缺口。"
        if tool == "finish_work_unit" and path == ["result"]:
            issue["hint"] += " 即使受阻也要在 result 给下游写明实际结论、缺口或继续条件。"
        if tool == "finish_work_unit" and {"final_text", "step_outcome"} & original.keys():
            issue["hint"] += " 子单元用 result 向下游交接，用 outcome 标注状态。final_text、step_outcome 属于 finish_step。"
        issues.append(issue)
    return issues


def _merge_rows(field, original, reply, issues):
    identity = ITEM_KEYS[field]
    by_index = defaultdict(list)
    for issue in issues:
        path = issue["path"]
        if len(path) < 2:
            if issue["code"] != "missing_claims":
                return reply
        else:
            by_index[path[1]].append(path[2:])

    # Match stable identities first, even when the model reordered the reply.
    used = set()
    merged = []
    matches = {}
    for i, row in enumerate(original):
        key = row.get(identity) if isinstance(row, dict) else None
        for j, candidate in enumerate(reply):
            if (j not in used and isinstance(key, str) and isinstance(candidate, dict)
                    and candidate.get(identity) == key):
                matches[i] = candidate
                used.add(j)
                break
    remaining = iter([row for j, row in enumerate(reply) if j not in used])
    for i, row in enumerate(original):
        paths = by_index.get(i)
        if not paths:
            merged.append(row)
            continue
        candidate = matches.get(i)
        if candidate is None and (not all(paths) or any(p[0] == identity for p in paths)):
            candidate = next(remaining, None)
        if candidate is None:
            if all(p and p[0] != identity for p in paths):
                merged.append(row)
            continue
        if (not isinstance(row, dict) or not isinstance(candidate, dict) or not all(paths)
                or (field == "criterion_claims" and any(p[0] == identity for p in paths))):
            merged.append(candidate)
            continue
        invalid = {p[0] for p in paths}
        changes = {k: v for k, v in candidate.items() if k in invalid}
        for name in invalid & {"depends_on", "evidence_refs", "tool_groups"}:
            locations = [p[1:] for p in paths if p[0] == name]
            if not all(len(loc) == 1 and isinstance(loc[0], int) for loc in locations):
                continue
            indices = {loc[0] for loc in locations}
            retained = [v for j, v in enumerate(row[name]) if j not in indices]
            proposed = candidate.get(name, [])
            if isinstance(proposed, list):
                if retained or name in candidate:
                    changes[name] = retained + [v for v in proposed if v not in retained]
        merged.append({**{k: v for k, v in row.items() if k not in invalid}, **changes})
    if any(issue["code"] == "missing_claims" for issue in issues):
        merged.extend(remaining)
    return merged


def merge_arguments(original, reply, issues):
    if not isinstance(original, dict) or not issues or any(not issue["path"] for issue in issues):
        return reply
    grouped = defaultdict(list)
    for issue in issues:
        grouped[issue["path"][0]].append(issue)
    merged = dict(reply)
    for field, value in original.items():
        if field not in grouped:
            merged[field] = value
        elif field in ITEM_KEYS and isinstance(value, list):
            rows = reply.get(field, [])
            if isinstance(rows, list):
                merged[field] = _merge_rows(field, value, rows, grouped[field])
    return merged


def validate_reply(contract, original, reply, issues):
    args = merge_arguments(original, reply, issues)
    try:
        return contract.validate(args)
    except (ValidationError, InvalidToolArguments) as exc:
        # Schema errors can mask preflight errors. Apply the same reply again
        # against the merged candidate once, using the newly visible locations.
        if not issues:
            raise
        additional = issues_for(exc, args, contract.tool.name)
        return contract.validate(merge_arguments(args, reply, additional))
