"""Resolve evidence from this execution only. User-facing claims are proposals."""

import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from artorias_server.tools.schemas.issues import field_issue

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


def _file_evidence(store, run, step, requested, tables, executions):
    candidates = set()
    evidence = {}
    if {"resource_changes", "workspace_operations"} <= tables:
        changes = store.query(
            """SELECT o.id,o.path,o.after_hash,r.blob_root FROM workspace_operations o
               JOIN resource_changes r ON r.change_id=o.id
               WHERE o.run=? AND o.session=? AND r.task_id=? AND o.status='committed'
               AND o.after_hash IS NOT NULL""", (run["id"], run["session"], step["task"]))
        for change in changes:
            cid = change["id"]
            candidates.add(cid)
            if cid in requested:
                blob = Path(change["blob_root"]) / change["after_hash"]
                if hashlib.sha256(blob.read_bytes()).hexdigest() != change["after_hash"]:
                    raise ValueError("Workspace blob changed")
                evidence[cid] = dict(artifact_id=cid, change_id=cid,
                                     version=change["after_hash"], path=change["path"])

    for row, execution in executions:
        if row["status"] != "completed":
            continue
        published = {p["artifact_id"]: p for p in execution.get("published", [])}
        for item in execution.get("artifacts", []):
            aid = item["id"]
            if aid not in published or item["action"] != "write":
                continue
            candidates.add(aid)
            if aid in requested:
                path = Path(store.path).parent / "executions" / row["id"] / "artifacts" / aid
                if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                    raise ValueError("Artifact content changed")
                evidence[aid] = dict(
                    artifact_id=aid, version=item["sha256"], path=item["path"],
                    execution_id=row["id"], change_id=published[aid]["change_id"],
                )
    return evidence, candidates


def resolve(store, run, step, result):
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
        tables = {row["name"] for row in store.query("SELECT name FROM sqlite_master WHERE type='table'")}
        executions = []
        if "python_executions" in tables:
            rows = store.query(
                """SELECT id,status,result FROM python_executions WHERE session_id=? AND run_id=?
                   AND task_id=? AND task_step_id=?""",
                (run["session"], run["id"], step["task"], step["key"]),
            )
            executions = [(row, json.loads(row["result"]) if row["result"] else {}) for row in rows]
        files, published_ids = _file_evidence(store, run, step, requested, tables, executions)
        evidence.update(files)
        allowed_refs.update(published_ids)
        for row, receipt in executions:
            status = receipt.get("execution_status")
            if status in ("succeeded", "failed", "timed_out"):
                eid = row["id"]
                allowed_refs.add(eid)
                if eid in references and eid not in evidence:
                    evidence[eid] = {
                        "role": "execution",
                        "execution_id": eid,
                        "execution_status": status,
                        "exit_code": receipt.get("exit_code"),
                        "version": digest(row["result"]),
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
                        "正文用 response，也可直接引用本次已提交的写入变更 ID、已发布的产物 ID 或本步已结束的执行回执 ID。自然语言写入 text。",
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


def assess(store, run, step, result):
    evidence, rules, local = resolve(store, run, step, result)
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
