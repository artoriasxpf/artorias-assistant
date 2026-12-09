from task_fixtures import drive_scheduler
import asyncio
import json

import pytest

from artorias_runtime.scheduler.service import Scheduler
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.executor import TaskRuntime
from artorias_runtime.tasks.models import Claim, Wait, LocalReview
from artorias_runtime.tasks.reviews import Decision, decide
from task_fixtures import plan_item, submission, user_rule
from artorias_runtime.tasks.models import Plan


def review_run(tmp_path):
    store = Store(tmp_path / "app.sqlite")
    session = store.session()
    store.submit(session, "预览确认后再继续", "start")
    run = store.claim()
    preview = plan_item("preview", "版式预览")
    preview.step_spec.local_reviews = [LocalReview(key="layout", **user_rule("确认此预览？").model_dump())]
    final = plan_item("final", "全量结果", depends_on=["preview"])
    preview.task_group = final.task_group = 0
    final.initial_requirements = preview.initial_requirements
    final.step_spec.wait_for = [Wait(step_key="preview", criterion_ref="layout")]
    independent = plan_item("other", "其他工作", criteria=["明确签收"])
    calls = []

    async def planner(payload):
        return Plan(kind="tasks", items=[preview, final, independent])

    class Engine:
        async def execute(self, scoped):
            key = scoped["task_step_id"]
            calls.append(key)
            result = submission(key)
            if key == "preview":
                result.criterion_claims = [
                    Claim(id="layout", claim="met", reason="预览已交付")
                ]
            elif key == "other":
                result.criterion_claims = [Claim(id="C1", claim="met", reason="等待签收")]
            yield "step.submitted", result.model_dump()

    runtime = TaskRuntime(tmp_path, store, Engine(), planner)
    scheduler = Scheduler(store, runtime)
    asyncio.run(drive_scheduler(scheduler, run))
    pending = store.query("""SELECT r.id,a.criterion_version,a.evidence_version FROM task_review_requests r
        JOIN task_criterion_assessments a ON a.id=r.assessment_id WHERE a.criterion_id='layout'""")[
        0
    ]
    return store, scheduler, run, pending, calls


@pytest.mark.parametrize("choice", ["accept", "request_changes"])
def test_review_gate_survives_restart_and_repeated_decision(tmp_path, choice):
    store, scheduler, run, review, calls = review_run(tmp_path)
    assert calls == ["preview", "other"]
    assert store.query("SELECT status FROM runs")[0]["status"] == "awaiting_review"
    store.recover()
    assert store.claim() is None
    rid = review.pop("id")
    decision = Decision(decision=choice, decision_key="click", **review)
    args = (store, scheduler.runtime.repo.search, run["session"], rid)
    with pytest.raises(ValueError):
        decide(*args, decision.model_copy(update={"evidence_version": "wrong"}))
    assert decide(*args, decision) == decide(*args, decision)
    resumed = store.claim()
    assert resumed["id"] == run["id"]
    asyncio.run(drive_scheduler(scheduler, resumed))
    assert calls == (
        ["preview", "other", "final"] if choice == "accept" else ["preview", "other"]
    )
    assert store.claim() is None
    rows = store.query(
        "SELECT verdict FROM task_criterion_assessments WHERE criterion_id='layout' ORDER BY rowid"
    )
    assert [r["verdict"] for r in rows] == [
        "pending",
        "met" if choice == "accept" else "unmet",
    ]


def test_cancel_deactivates_pending_review(tmp_path):
    store, scheduler, run, review, _ = review_run(tmp_path)
    scheduler.cancel(run["id"])
    rid = review.pop("id")
    with pytest.raises(ValueError):
        decide(
            store,
            scheduler.runtime.repo.search,
            run["session"],
            rid,
            Decision(decision="accept", decision_key="late", **review),
        )
    assert store.claim() is None


def test_final_review_http_and_evidence(tmp_path):
    from fastapi.testclient import TestClient
    from artorias_api.app import create_http_app

    store, scheduler, run, _, _ = review_run(tmp_path)
    sid = run["session"]
    from artorias_runtime.application.service import AssistantService
    app = create_http_app(tmp_path, store, AssistantService(store, scheduler, scheduler.runtime.repo.search))
    with TestClient(app) as client:
        headers = {"x-artorias-token": client.get("/bootstrap").json()["token"]}
        inbox = client.get(f"/api/sessions/{sid}/reviews", headers=headers).json()
        request = next(r for r in inbox["items"] if r["preview"] == "other")
        url = f"/api/sessions/{sid}/reviews/{request['id']}"
        assert client.get(url + "/evidence", headers=headers).text == "other"
        decision = dict(
            decision="accept",
            decision_key="unique",
            criterion_version=request["criterion_version"],
            evidence_version=request["evidence_version"],
        )
        assert client.post(
            url + "/decision", headers=headers, json=decision
        ).json() == {"state": "accepted"}
        assert client.post(
            url + "/decision", headers=headers, json=decision
        ).json() == {"state": "accepted"}
        assert (
            client.post(
                url + "/decision",
                headers=headers,
                json=dict(decision, decision="request_changes"),
            ).status_code
            == 409
        )
        assert (
            store.query("SELECT status FROM tasks WHERE goal='其他工作'")[0][
                "status"
            ]
            == "done"
        )


def test_cloud_review_http_and_evidence_is_session_scoped(tmp_path):
    from fastapi.testclient import TestClient
    from artorias_api.runtime_client import RuntimeCommandClient
    from artorias_api.user_app import user_app
    from artorias_cloud_app.accounts import CloudAccounts, Registration
    from artorias_runtime.application.http import command_app
    from artorias_runtime.application.service import AssistantService
    from artorias_runtime.application.user_sessions import UserCommands

    store, scheduler, run, review, _ = review_run(tmp_path)
    sid = run['session']
    identities = CloudAccounts(store, 'internal-token')

    def account(name):
        return identities.register(Registration(username=name, email=f'{name}@example.test', password='test-password'))

    owner, stranger = account('owner'), account('stranger')
    with store.tx() as db:
        db.execute('INSERT INTO session_owners(session,principal) VALUES(?,?)', (sid, owner['user']['id']))
    commands = UserCommands(store, AssistantService(store, scheduler, scheduler.runtime.repo.search))
    runtime = command_app(commands, 'internal-token', identities=identities)
    with TestClient(runtime, headers={'Authorization': 'Bearer internal-token'}) as internal:
        with TestClient(user_app(RuntimeCommandClient(internal), identities)) as api:
            url = f"/api/sessions/{sid}/reviews/{review.pop('id')}"
            headers = {'Authorization': 'Bearer ' + owner['access_token']}
            assert api.get(url+'/evidence', headers={'Authorization': 'Bearer ' + stranger['access_token']}).status_code == 404
            evidence = api.get(url+'/evidence', headers=headers).raise_for_status()
            assert evidence.text == 'preview'
            assert evidence.headers['content-type'].startswith('text/plain')
            decision = dict(decision='accept', decision_key='cloud-review', **review)
            assert api.post(url+'/decision', headers=headers, json=decision).raise_for_status().json() == {'state': 'accepted'}


@pytest.mark.parametrize(
    "claim,expected",
    [("met", "needs_review"), ("partial", "open"), ("unmet", "open")],
)
def test_self_assessment_updates_task(tmp_path, claim, expected):
    from artorias_runtime.tasks.verification import assess
    from artorias_runtime.tasks.models import Criterion, FinishStep

    store = Store(tmp_path / "app.sqlite")
    sid = store.session()
    store.submit(sid, "分析", "once")
    run = store.claim()
    runtime = TaskRuntime(tmp_path, store, engine=object())
    item = plan_item("a", "分析")
    item.initial_requirements.criteria = [Criterion(text="完成分析")]
    runtime.repo.install(run, Plan(kind="tasks", items=[item]), [])
    step = store.query("SELECT * FROM task_steps")[0]
    result = FinishStep(step_outcome="completed", final_text="结论及原因",
                        criterion_claims=[Claim(id="C1", claim=claim, reason="根据本步正文自评")])
    evidence, verdicts = assess(store, run, step, result)
    assert runtime.repo.deliver(run, step, result, evidence, verdicts) == expected
    assert list(evidence) == ["response"]
    assert not store.query("SELECT id FROM task_review_requests")
    progress = json.loads(store.query("SELECT progress FROM tasks")[0]["progress"])
    head = progress["assessment_heads"]["C1"]
    assert head["claim"] == claim
    assert head["verdict"] == "pending"
    assert head["method"] == "self" and head["reason"] == "根据本步正文自评"
    summary = store.query("SELECT summary FROM tasks")[0]["summary"]
    assert f"完成分析 自评 {claim}" in summary


def test_planner_rejects_program_verification():
    from pydantic import ValidationError
    from artorias_runtime.tasks.models import Criterion

    with pytest.raises(ValidationError):
        Criterion(text="发布文件", verification={"method": "program", "rule": "published"})


def test_finish_step_can_reference_only_its_own_execution_receipt(tmp_path):
    import json
    import pytest
    from artorias_runtime.storage.executions import ExecutionRepository
    from artorias_runtime.storage.sqlite import Store
    from artorias_runtime.tasks.models import FinishStep
    from artorias_runtime.tasks.verification import resolve

    store = Store(tmp_path / "app.sqlite")
    executions = ExecutionRepository(store)
    run = {"id": "run", "session": "session"}
    step = {
        "key": "step", "task": "task",
        "scope": json.dumps({"step_spec": {"local_reviews": {}, "criterion_refs": []}}),
        "effective_requirements": json.dumps({"criteria": {}}),
    }
    for eid, step_key in [("exec_current", "step"), ("exec_other", "other_step")]:
        executions.install({"id": eid, "context": {
            "session": "session", "run": "run", "task": "task", "step": step_key, "call": eid,
        }, "request_hash": eid})
        executions.save(eid, "completed", {"execution_status": "succeeded", "exit_code": 0})
    submission = FinishStep.model_validate({
        "step_outcome": "completed", "final_text": "脚本成功执行",
        "blocker_changes": [{"op": "resolve", "id": "setup", "text": "已恢复",
                             "evidence_refs": ["exec_current"]}],
    })
    evidence, _, _ = resolve(store, run, step, submission)
    assert evidence["exec_current"]["execution_status"] == "succeeded"
    submission.blocker_changes[0].evidence_refs = ["exec_other"]
    with pytest.raises(ValueError, match="exec_other"):
        resolve(store, run, step, submission)


def test_finish_step_can_cite_file_evidence_without_deliveries(tmp_path):
    from hashlib import sha256

    from artorias_runtime.storage.executions import ExecutionRepository
    from artorias_runtime.tasks.verification import resolve
    from artorias_runtime.tools.schemas.step import FinishStep

    store = Store(tmp_path / "app.sqlite")
    executions = ExecutionRepository(store)
    run = {"id": "run", "session": "session"}
    step = {
        "key": "step", "task": "task",
        "scope": json.dumps({"step_spec": {"local_reviews": {}, "criterion_refs": []}}),
        "effective_requirements": json.dumps({"criteria": {}}),
    }
    report = b"report"
    version = sha256(report).hexdigest()
    (tmp_path / version).write_bytes(report)
    with store.tx() as db:
        db.execute("CREATE TABLE IF NOT EXISTS task_steps(run TEXT, task TEXT)")
        db.execute("CREATE TABLE workspace_operations(id TEXT, run TEXT, session TEXT, status TEXT, path TEXT, after_hash TEXT)")
        db.execute("CREATE TABLE resource_changes(change_id TEXT, task_id TEXT, blob_root TEXT, step_key TEXT)")
        db.execute("INSERT INTO workspace_operations VALUES('change','run','session','committed','report.md',?)", (version,))
        db.execute("INSERT INTO resource_changes VALUES('change','task',?,'step')", (str(tmp_path),))

    eid, aid = "exec_current", "exec_current_0"
    executions.install({"id": eid, "context": {
        "session": "session", "run": "run", "task": "task", "step": "step", "call": "call",
    }, "request_hash": eid})
    artifact = tmp_path / "executions" / eid / "artifacts" / aid
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(report)
    receipt = {"execution_status": "succeeded",
               "artifacts": [{"id": aid, "action": "write", "sha256": version, "path": "report.md"}],
               "published": [{"artifact_id": aid, "change_id": "change"}]}
    executions.save(eid, "completed", receipt)

    submission = FinishStep(step_outcome="completed", final_text="已生成报告", milestones=[
        {"key": "report", "text": "报告已写入并发布", "evidence_refs": ["change", aid, eid]},
    ])
    evidence, _, _ = resolve(store, run, step, submission)
    assert not submission.deliveries
    assert evidence["change"]["version"] == evidence[aid]["version"] == version
    from artorias_runtime.tasks.verification import available_evidence
    assert available_evidence(store, run, "task", "sibling") == [{"ref": "response", "type": "response"}]

    assert evidence[aid]["change_id"] == "change"
    assert evidence[eid]["execution_status"] == "succeeded"

    executions.save(eid, "completed", {**receipt, "published": []})
    with pytest.raises(ValueError, match=aid):
        resolve(store, run, step, submission)


def test_memory_outbox_records_delivery_and_review_once(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_MEMORY_ENABLED', '1')
    store, scheduler, run, review, _ = review_run(tmp_path)

    def events():
        return [json.loads(row['payload']) for row in store.query('SELECT payload FROM memory_outbox ORDER BY rowid')]

    assert [(item['kind'], item['ref']['step']) for item in events()] == [
        ('step.delivered', 'preview'), ('step.delivered', 'other')
    ]
    assert not store.query('SELECT ordinal FROM interaction_commits')
    rid = review.pop('id')
    decision = Decision(decision='accept', decision_key='click', **review)
    args = (store, scheduler.runtime.repo.search, run['session'], rid)
    with pytest.raises(ValueError):
        decide(*args, decision.model_copy(update={'evidence_version': 'wrong'}))
    assert len(events()) == 2
    assert decide(*args, decision) == decide(*args, decision)
    assert len(events()) == 3
    assert events()[-1]['kind'] == 'review.resolved'
    assert events()[-1]['ref']['step'] == 'preview'
