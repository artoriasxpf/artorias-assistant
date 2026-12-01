from typing import Literal
from pydantic import Field, model_validator

from artorias_server.tools.schemas.common import SchemaObject as PlanObject, Text
from artorias_server.tools.schemas.step import (
    Blocker as Blocker,
    Claim as Claim,
    Delivery as Delivery,
    FinishStep as FinishStep,
    Milestone as Milestone,
)
from artorias_server.tools.schemas.work import WorkProposal


class SelfAssessment(PlanObject):
    method: Literal["self"] = "self"


class UserReview(PlanObject):
    method: Literal["user"]
    question: Text


class Criterion(PlanObject):
    text: Text
    required: bool = True
    verification: SelfAssessment | UserReview = Field(default_factory=SelfAssessment)


class Initial(PlanObject):
    goal: Text
    constraints: list[Text] = Field(default_factory=list, max_length=30)
    criteria: list[Criterion] = Field(default_factory=list, max_length=30)


class RequirementOperation(PlanObject):
    op: Literal["add", "replace", "remove"]
    field: Literal["goal", "constraints", "criteria"]
    id: str | None = None
    client_ref: str | None = None
    value: Text | Criterion | None = None
    evidence: Text


class RequirementPatch(PlanObject):
    expected_revision: int | None = Field(default=None, ge=0)
    operations: list[RequirementOperation] = Field(default_factory=list, max_length=30)


class LocationIntent(PlanObject):
    intent: Text
    device_id: str | None = None
    workspace_id: str | None = None


class Wait(PlanObject):
    step_key: Text
    criterion_ref: Text
    verdict: Literal["met"] = "met"
    artifact_role: Text = "response"


class StepSpec(PlanObject):
    goal: Text
    constraints: list[Text] = Field(default_factory=list)
    criteria: list[Text] = Field(default_factory=list)
    local_reviews: dict[str, Criterion] = Field(
        default_factory=dict, max_length=30,
        description="本次 step 独有的验收规则，键为本步内稳定标识。",
    )
    criterion_refs: list[str] = Field(
        default_factory=list, description="适用于本步的已有标准 ID。空列表使用任务的必选标准。",
    )
    wait_for: list[Wait] = Field(default_factory=list)


class Item(PlanObject):
    work_proposal: WorkProposal | None = None
    key: Text
    relation: Literal["new", "continue", "refine", "followup"] = "new"
    task_id: str | None = Field(
        default=None, description="关联或衍生已有任务时，从本轮候选中选取 ID。",
    )
    initial_requirements: Initial | None = None
    step_spec: StepSpec
    depends_on: list[str] = Field(
        default_factory=list, description="仅引用本计划内必须先交付的其他 item key。",
    )
    task_patch: RequirementPatch = Field(default_factory=RequirementPatch)
    input_locations: list[LocationIntent] = Field(default_factory=list)
    output_target: LocationIntent | None = None
    allowed_tool_groups: list[Literal["project_read", "project_write", "execution"]] | None = None

    @model_validator(mode="after")
    def check_initial(self):
        fresh = self.relation in ("new", "followup")
        if (
            fresh != bool(self.initial_requirements)
            or fresh
            and self.task_patch.operations
        ):
            raise ValueError(
                "new/followup requires initial_requirements; persistent patches apply to existing tasks"
            )
        return self


class Plan(PlanObject):
    schema_version: Literal[2] = 2
    kind: Literal["chat", "tasks", "clarify"] = Field(
        description="chat 直接回答，tasks 按 items 调度，clarify 先向用户澄清。",
    )
    question: str = ""
    items: list[Item] = Field(default_factory=list, max_length=6)
