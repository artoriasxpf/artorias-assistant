"""Browser tools for the local execution graph."""

from typing import Literal

from langchain_core.tools import tool
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, model_validator

from artorias_runtime.permissions import tool_call
from artorias_shared.browser import BrowserActionStopped, BrowserError
from artorias_shared.cua import ControlStopped

from .controller import execute
from .journal import Journal


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tab_id: str = Field(min_length=1, max_length=80, description="Required tab ID in this work unit.")
    observation_id: str = Field(
        min_length=1, max_length=80, description="Required latest observation ID for this tab."
    )


class ReadMany(Observation):
    refs: list[str] = Field(
        min_length=1,
        max_length=30,
        description='Required list of up to 30 current non-sensitive element references, e.g. ["e1","e3"].',
    )
    baseline: str | None = Field(
        None,
        pattern="^[a-f0-9]{64}$",
        description="Optional baseline returned for the same selection. Omit if the previous rows are unavailable.",
    )


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    op: Literal["focus", "fill", "select", "scroll", "wait_text"] = Field(
        description="Required operation. Focus checks active input, fill/select verify value, scroll checks direction, wait_text checks visible body text."
    )
    element_ref: str | None = Field(
        None,
        pattern="^e[1-9][0-9]*$",
        description="Required for focus, fill and select only. Use a visible ordinary text field or native select from this observation.",
    )
    value: str | None = Field(
        None,
        min_length=1,
        max_length=240,
        description="Required only for fill (ordinary text), select (exact option value) or wait_text (visible substring). Never include secrets.",
    )
    amount: int | None = Field(
        None, ge=-1200, le=1200, description="Required only for scroll. Nonzero signed pixels, positive down."
    )

    @model_validator(mode="after")
    def fields_match_operation(self):
        if (
            (self.element_ref is not None) != (self.op in ("focus", "fill", "select"))
            or (self.value is not None) != (self.op in ("fill", "select", "wait_text"))
            or (self.amount is not None) != (self.op == "scroll")
            or self.amount == 0
        ):
            raise ValueError("Use only the required fields for this operation")
        return self


class Batch(Observation):
    actions: list[Step] = Field(
        min_length=1,
        max_length=5,
        description="Required ordered list of 1–5 steps on one document. A failed check stops all remaining steps.",
    )


def browser_tools(service, run):
    scope = service.scope(run)
    driver = service.driver

    @tool(args_schema=ReadMany)
    async def browser_read_many(**kwargs):
        """Read current link destinations and control summaries together. Call alone.
        Example: {"tab_id":"t","observation_id":"o","refs":["e1","e2"]}.
        Refresh stale refs with browser_observe. An unchanged result reuses prior rows."""
        service.assert_live(run)
        return await driver.read_many(scope, ReadMany.model_validate(kwargs))

    @tool(args_schema=Batch)
    async def browser_batch(**kwargs):
        """Run a short verified sequence in one tab. Call alone.
        Example: {"tab_id":"t","observation_id":"o","actions":[{"op":"focus","element_ref":"e2"},{"op":"fill","element_ref":"e2","value":"ZR1"}]}.
        Use separate approved tools for clicks, navigation and transfers. Never replay a stopped batch.
        Inspect verified_prefix and current (zero-based), reconcile unknown effects and plan with fresh refs.
        A visible text match alone does not establish a submission or a new search result."""
        plan = Batch.model_validate(kwargs)
        service.assert_live(run)
        started = False
        try:
            async with driver.batch_surface(scope, plan) as surface:
                bounds, target = await surface.bind()
                journal = Journal(service.store, run["unit_id"], tool_call.get(), plan, bounds)
                fresh = not journal.approved()
                if fresh:
                    service.pin_approval(run, ["browser_batch", bounds])
                    decision = interrupt(
                        {
                            "kind": "browser_action",
                            "tool": "browser_batch",
                            "target": target,
                            "arguments": {"actions": bounds["actions"]},
                            "allow_remember": False,
                            "notice": "允许本工作单元在当前文档的相同控件上按所列参数组合或重复使用这些操作，"
                            "10 分钟内累计最多 20 步。页面可能自动保存或发送输入。接管后失效。",
                        }
                    )
                    if decision != "approve":
                        return {"status": "rejected", "rejected": True, "execution_status": "not_executed"}
                service.assert_live(run)
                journal.start(fresh)
                started = True
                try:
                    receipt = await execute(surface, plan.actions, journal, lambda: service.assert_live(run))
                finally:
                    surface.tab.observation = None
        except (ControlStopped, BrowserActionStopped) as exc:
            receipt = {
                "status": "interrupted",
                "reason": exc.reason,
                "execution_status": "unknown"
                if started or exc.reason == "duplicate_call"
                else "not_executed",
                "next_action": "handoff" if exc.reason in ("user_input", "sensitive_element") else "replan",
            }
        except BrowserError as exc:
            receipt = {
                "status": "interrupted",
                "reason": str(exc).split(";")[0],
                "execution_status": "unknown" if started else "not_executed",
                "next_action": "replan",
            }
        if receipt.get("reason") == "user_input":
            receipt["next_action"] = "handoff"
        if not started and receipt["execution_status"] == "not_executed":
            receipt.update(
                verified_prefix=[], not_started=list(range(len(plan.actions))), effect_status="not_attempted"
            )
        receipt["tab_id"] = plan.tab_id
        if receipt.get("next_action") != "handoff":
            service.assert_live(run)
            try:
                receipt["observation"] = await driver.observe(scope, plan.tab_id)
            except BrowserError:
                receipt["observation_issue"] = "reobserve_required"
        return service.observation(run, receipt)

    return [browser_read_many, browser_batch]
