"""Resolve evidence from this execution only. User-facing claims are proposals."""

import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from artorias_runtime.tools.schemas.issues import field_issue

from .memory import digest
from .models import stored_review_rules


def claim_scope(spec, rules):
    local = stored_review_rules(spec)
    refs = set(spec["criterion_refs"])
    required = refs or {key for key, rule in rules.items() if rule["required"]}
    return {
        "required_ids": sorted(required | {key for key, rule in local.items() if rule["required"]}),
        "allowed_ids": sorted((refs or set(rules)) | set(local)),
    }


def _evidence_candidates(store, run, task_id, step_key):
    """Enumerate eligible receipts without opening file blobs."""
    tables = {row["name"] for row in store.query("SELECT name FROM sqlite_master WHERE type='table'")}
    if evidence := getattr(store, "workspace_evidence", None):
        for change in evidence(run["session"], run["id"], task_id, step_key):
            yield change["id"], "change_id", change
    elif {"resource_changes", "workspace_operations"} <= tables:
        changes = store.query(
            """SELECT o.id,o.path,o.after_hash,r.blob_root FROM workspace_operations o
               JOIN resource_changes r ON r.change_id=o.id
               WHERE o.run=? AND o.session=? AND r.task_id=? AND o.status='committed'
               AND (r.step_key=? OR (r.step_key IS NULL AND
                   (SELECT count(*) FROM task_steps s WHERE s.run=o.run AND s.task=r.task_id)=1))
               AND o.after_hash IS NOT NULL ORDER BY o.rowid""", (run["id"], run["session"], task_id, step_key))
        for change in changes:
            yield change["id"], "change_id", change

    if "gateway_file_changes" in tables:
        for change in store.query("""SELECT id,path,after_hash,workspace_id FROM gateway_file_changes
            WHERE session=? AND run=? AND task_id=? AND step_key=? AND after_hash IS NOT NULL
            ORDER BY rowid""", (run["session"],run["id"],task_id,step_key)):
            yield change["id"], "change_id", change

    if evidence := getattr(store, "cur_evidence", None):
        for row in evidence(run["session"],run["id"],task_id,step_key):
            yield row["id"], "browser_observation", row

    if state := getattr(store, 'browser_state', None):
        for row in state.observations(run["session"], run["id"], task_id, step_key):
            yield row["id"], "browser_observation", row

    if "python_executions" not in tables:
        return
    executions = store.query(
        """SELECT id,status,result FROM python_executions WHERE session_id=? AND run_id=?
           AND task_id=? AND task_step_id=? ORDER BY rowid""",
        (run["session"], run["id"], task_id, step_key),
    )
    for row in executions:
        result = json.loads(row["result"]) if row["result"] else {}
        if row["status"] == "completed":
            published = {item["artifact_id"]: item for item in result.get("published", [])}
            for item in result.get("artifacts", []):
                aid = item["id"]
                if aid in published and published[aid]["change_id"] != aid and item["action"] == "write":
                    yield aid, "artifact_id", {
                        "path": item["path"], "version": item["sha256"], "execution_id": row["id"],
                        "change_id": published[aid]["change_id"],
                    }
        status = result.get("execution_status")
        if status in ("succeeded", "failed", "timed_out"):
            yield row["id"], "execution_id", {
                "execution_status": status, "exit_code": result.get("exit_code"), "result": row["result"],
            }


def available_evidence(store, run, task_id, step_key):
    items = [{"ref": "response", "type": "response"}]
    for ref, kind, receipt in _evidence_candidates(store, run, task_id, step_key):
        item = {"ref": ref, "type": kind}
        if kind == "execution_id":
            item["status"] = receipt["execution_status"]
        elif kind == "browser_observation":
            item.update(url=receipt["url"], title=receipt["title"])
        else:
            item["path"] = receipt["path"]
        items.append(item)
    return items


def _verified_file(store, ref, kind, receipt, *, registry=None, session=None):
    if registry is not None:
        from artorias_runtime.workspace.artifacts import read
        version = receipt["after_hash"] if kind=="change_id" else receipt["version"]
        cid = ref if kind=="change_id" else receipt["change_id"]
        file = read(store, registry, session, cid, expected=version)
        verified = dict(artifact_id=ref, change_id=cid, version=version, path=receipt["path"],
                        workspace_id=file["workspace_id"], size_bytes=file["size_bytes"])
        if kind=="artifact_id":
            verified["execution_id"]=receipt["execution_id"]
        return verified
    if kind=="change_id" and "blob_root" not in receipt:
        raise ValueError("Remote verification requires a workspace connector")
    # Compatibility for legacy local verification without an injected registry.
    if kind == "change_id":
        version = receipt["after_hash"]
        path = Path(receipt["blob_root"]) / version
        evidence = dict(artifact_id=ref, change_id=ref, version=version, path=receipt["path"])
        error = "Workspace blob changed"
    else:
        path = Path(store.path).parent / "executions" / receipt["execution_id"] / "artifacts" / ref
        evidence = dict(artifact_id=ref, **receipt)
        error = "Artifact content changed"
    if hashlib.sha256(path.read_bytes()).hexdigest() != evidence["version"]:
        raise ValueError(error)
    return evidence


def resolve(store, run, step, result, *, registry=None):
    evidence = {
        "response": {
            "artifact_id": "response",
            "version": digest(result.final_text),
            "role": "response",
        }
    }
    delivery_ids = {delivery.artifact_id for delivery in result.deliveries}
    references = {
        ref
        for entry in [*result.milestones, *result.blocker_changes]
        for ref in entry.evidence_refs
    }
    published_ids = set()
    allowed_refs = set(evidence)
    requested = (delivery_ids | references) - evidence.keys()
    if requested:
        for ref, kind, receipt in _evidence_candidates(store, run, step["task"], step["key"]):
            allowed_refs.add(ref)
            if kind == "browser_observation":
                if ref in references:
                    evidence[ref] = dict(role="browser_observation", observation_id=ref,
                                         version=receipt["digest"], url=receipt["url"], title=receipt["title"])
            elif kind != "execution_id":
                published_ids.add(ref)
                if ref in requested:
                    evidence[ref] = _verified_file(store, ref, kind, receipt, registry=registry, session=run["session"])
            elif ref in references and ref not in evidence:
                evidence[ref] = {
                    "role": "execution",
                    "execution_id": ref,
                    "execution_status": receipt["execution_status"],
                    "exit_code": receipt["exit_code"],
                    "version": digest(receipt["result"]),
                }

    issues = []
    roles, delivery_refs = set(), set()
    for i, delivery in enumerate(result.deliveries):
        path = ("deliveries", i)
        aid, role = delivery.artifact_id, delivery.role
        if aid in delivery_refs or aid not in published_ids:
            hint = ("删除重复交付。" if aid in delivery_refs else
                    "从本次发布回执选择产物 ID。正文交付可省略 deliveries；尚未发布时如实说明缺口。")
            issues.append(field_issue((*path, "artifact_id"), "invalid_delivery", hint,
                                      actual=aid, allowed=published_ids, item=role))
        if role == "response" or role in roles:
            issues.append(field_issue((*path, "role"), "invalid_role",
                                      "选择唯一的产物角色。response 保留给正文。",
                                      actual=role, item=aid))
        roles.add(role)
        delivery_refs.add(aid)
        if aid in published_ids:
            evidence[aid]["role"] = role
    spec = json.loads(step["scope"])["step_spec"]
    rules = json.loads(step["effective_requirements"])["criteria"]
    local = stored_review_rules(spec)
    for group in ("milestones", "blocker_changes"):
        for i, entry in enumerate(getattr(result, group)):
            for j, ref in enumerate(entry.evidence_refs):
                if ref not in evidence:
                    issues.append(field_issue((group, i, "evidence_refs", j), "unknown_evidence",
                        "正文用 response，也可直接引用本次已提交的写入变更 ID、已发布的产物 ID 、本步浏览器观察 ID 或本步已结束的执行回执 ID。自然语言写入 text。",
                        actual=ref, allowed=allowed_refs, item=entry.key if group == "milestones" else entry.id))

    valid_deliveries = published_ids & delivery_refs
    scope = claim_scope(spec, rules)
    seen = set()
    for i, claim in enumerate(result.criterion_claims):
        path = ("criterion_claims", i)
        if claim.id in seen or claim.id not in scope["allowed_ids"]:
            hint = ("删除重复自评并保留该标准的有效理由。" if claim.id in seen else
                    "此 ID 不属于本步。删除该项并按实际交付为缺失的标准重新判断 claim 和 reason。")
            issues.append(field_issue((*path, "id"), "invalid_claim", hint, actual=claim.id,
                                      allowed=scope["allowed_ids"], item=claim.id))
        seen.add(claim.id)
        rule = local.get(claim.id) or rules.get(claim.id)
        if (rule and rule["verification"]["method"] == "user" and claim.artifact_id
                and claim.artifact_id not in valid_deliveries):
            issues.append(field_issue((*path, "artifact_id"), "undeclared_delivery",
                "选择本次已声明的真实产物。仅审阅正文时省略 artifact_id。",
                actual=claim.artifact_id, allowed=valid_deliveries, item=claim.id))
    missing = sorted(set(scope["required_ids"]) - seen)
    if missing:
        issues.append(field_issue(("criterion_claims",), "missing_claims",
            "缺少标准 " + ", ".join(missing) + "。补上每项自评与理由，保留已有有效项。",
            actual=sorted(seen), allowed=scope["allowed_ids"]))
    if issues:
        raise ValidationError.from_exception_data("FinishStep", issues)
    return evidence, rules, local


def assess(store, run, step, result, *, registry=None):
    evidence, rules, local = resolve(store, run, step, result, registry=registry)
    assessments = []
    for claim in result.criterion_claims:
        rule = local.get(claim.id) or rules[claim.id]
        policy = rule["verification"]
        user_review = policy["method"] == "user"
        assessment = dict(
            id=claim.id,
            v=rule.get("v", 1),
            local=claim.id in local,
            method="user" if user_review else "self",
            evidence_ref=claim.artifact_id if user_review and claim.artifact_id else "response",
            verdict="pending",
            reason=claim.reason,
            claim=claim.claim,
        )
        if user_review and claim.claim == "met":
            assessment["question"] = policy["question"]
        assessments.append(assessment)
    return evidence, assessments
