import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from artorias_runtime.storage.sqlite import Store
from artorias_runtime.tasks.verification import resolve
from artorias_runtime.tools.argument_repair.feedback import issues_for, validate_reply
from artorias_runtime.tools.argument_repair.registry import RepairContract
from artorias_runtime.tools.schemas.step import FinishStep
from artorias_runtime.tools.schemas.work import FinishWorkUnit, WorkProposal


def test_bad_dependency_repair_preserves_units_and_outputs():
    original = {"units": [
        dict(key="compare", goal="核对金额", output="差异", depends_on=["collect_data"]),
        dict(key="collect", goal="收集两期账单", output="账单"),
    ], "combine": "公布差异"}
    contract = RepairContract(SimpleNamespace(name="propose_work_plan"), WorkProposal, None)
    with pytest.raises(ValidationError) as err:
        contract.validate(original)
    issues = issues_for(err.value, original, contract.tool.name)
    assert issues[0]["path"] == ["units", 0, "depends_on", 0]
    assert (issues[0]["item"], issues[0]["allowed"]) == ("compare", ["collect"])
    reply = {"units": [dict(original["units"][1], goal="错误改写"),
                       dict(original["units"][0], depends_on=["collect"], output="错误改写")],
             "combine": "错误改写"}
    result = validate_reply(contract, original, reply, issues)
    assert result.combine == original["combine"]
    assert result.units[0].depends_on == ["collect"]
    assert [u.goal for u in result.units] == [u["goal"] for u in original["units"]]
    assert result.units[0].output == "差异"


def test_finish_step_reports_all_claim_errors_and_preserves_valid_assessment(tmp_path):
    store = Store(tmp_path / "store.sqlite")
    rule = {"required": True, "verification": {"method": "self"}}
    spec = {"criterion_refs": ["C1", "C2"], "local_reviews": {"L1": rule}}
    step = {"scope": json.dumps({"step_spec": spec}),
            "effective_requirements": json.dumps({"criteria": dict(C1=rule, C2=rule, C3=rule)})}
    contract = RepairContract(SimpleNamespace(name="finish_step"), FinishStep,
                              lambda result: resolve(store, {}, step, result))
    c1 = dict(id="C1", claim="met", reason="交付了比较表")
    original = dict(step_outcome="partial", final_text="已交付比较表，尚待确认。",
                    criterion_claims=[c1, c1, dict(c1, id="C9")])
    with pytest.raises(ValidationError) as err:
        contract.validate(original)
    issues = issues_for(err.value, original, "finish_step")
    assert [issue["code"] for issue in issues] == ["invalid_claim", "invalid_claim", "missing_claims"]
    assert issues[1]["allowed"] == ["C1", "C2", "L1"]
    c2 = dict(id="C2", claim="partial", reason="仍缺基准")
    l1 = dict(id="L1", claim="unmet", reason="尚未确认")
    reply = dict(original, final_text="错误改写", criterion_claims=[l1, dict(c1, reason="错误改写"), c2])
    result = validate_reply(contract, original, reply, issues)
    assert result.final_text == original["final_text"]
    assert {item.id: item.model_dump(exclude_none=True) for item in result.criterion_claims} == {
        "C1": c1, "C2": c2, "L1": l1,
    }


def test_unit_schema_explains_step_field_mixup():
    args = {"final_text": "已完成比较", "step_outcome": "partial"}
    with pytest.raises(ValidationError) as err:
        FinishWorkUnit.model_validate(args, strict=True)
    issues = issues_for(err.value, args, "finish_work_unit")
    assert any(issue["path"] == ["result"] and "子单元用 result" in issue["hint"] for issue in issues)


def test_delivery_and_evidence_errors_have_individual_locations(tmp_path):
    store = Store(tmp_path / "store.sqlite")
    spec = {"criterion_refs": [], "local_reviews": {}}
    step = {"scope": json.dumps({"step_spec": spec}), "task": "T", "key": "a",
            "effective_requirements": json.dumps({"criteria": {}})}
    value = FinishStep(step_outcome="partial", final_text="提供正文",
                       deliveries=[dict(role="response", artifact_id="unpublished")],
                       milestones=[dict(key="draft", text="草稿", evidence_refs=["测试通过"])])
    with pytest.raises(ValidationError) as exc:
        resolve(store, {"id": "run", "session": "session"}, step, value)
    issues = issues_for(exc.value, value.model_dump(), "finish_step")
    assert {tuple(issue["path"]) for issue in issues} == {
        ("deliveries", 0, "artifact_id"), ("deliveries", 0, "role"), ("milestones", 0, "evidence_refs", 0),
    }
    assert issues[-1]["allowed"] == ["response"]


def test_corrupt_artifact_is_an_execution_error(tmp_path):
    store = Store(tmp_path / "store.sqlite")
    with store.tx() as db:
        db.execute("CREATE TABLE IF NOT EXISTS task_steps(run TEXT, task TEXT)")
        db.execute("CREATE TABLE workspace_operations(id TEXT, run TEXT, session TEXT, status TEXT, path TEXT, after_hash TEXT)")
        db.execute("CREATE TABLE resource_changes(change_id TEXT, task_id TEXT, blob_root TEXT, step_key TEXT)")
        db.execute("INSERT INTO workspace_operations VALUES('a','r','s','committed','doc','bad-hash')")
        db.execute("INSERT INTO resource_changes VALUES('a','t',?,'step')", (str(tmp_path),))
    (tmp_path / "bad-hash").write_text("different bytes")
    args = FinishStep(step_outcome="completed", final_text="正文", deliveries=[dict(role="doc", artifact_id="a")])
    with pytest.raises(ValueError, match="Workspace blob changed") as exc:
        resolve(store, {"id": "r", "session": "s"}, {"task": "t", "key": "step"}, args)
    assert not isinstance(exc.value, ValidationError)


def test_repair_sends_mixed_system_text_as_one_string():
    from langchain_core.messages import HumanMessage, SystemMessage

    from artorias_runtime.model_provider.deepseek import DeepSeekChatModel
    from artorias_runtime.model_provider.structured import prepare_structured
    from artorias_runtime.tools.argument_repair.context import repair_messages

    history = [
        SystemMessage(content=[{"type": "text", "text": "Agent instructions"}]),
        SystemMessage(content='Work unit: {"unit":"root"}'),
        HumanMessage(content="Inspect the workspace."),
    ]
    messages = repair_messages(history, SimpleNamespace(name="finish_step", description="Submit"), "Invalid evidence")
    model = DeepSeekChatModel(model="deepseek-flash", api_key="test-key")
    request = prepare_structured(model, messages=messages, schema={"type": "object"}, schema_name="FinishStep")
    payload = model._get_request_payload(request.messages, **request.options)
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][0]["content"].startswith('Agent instructions\n\nWork unit: {"unit":"root"}')
    assert 'JSON Schema' in payload["messages"][0]["content"]


def test_repair_system_blocks_keep_provider_metadata():
    from langchain_core.messages import SystemMessage

    from artorias_runtime.tools.argument_repair.context import normalized_context

    cached = {"type": "text", "text": "Instructions", "cache_control": {"type": "ephemeral"}}
    (system,) = normalized_context([
        SystemMessage(content=[cached]),
        SystemMessage(content="Work unit"),
    ])
    assert system.content[0] == cached
    assert all(isinstance(block, dict) for block in system.content)
    assert "".join(block["text"] for block in system.content) == "Instructions\n\nWork unit"
