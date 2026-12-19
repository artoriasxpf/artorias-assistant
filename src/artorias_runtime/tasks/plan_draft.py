"""Planner response contract, compiled into the existing executable Plan."""

from typing import Literal

from pydantic import Field, field_validator

from artorias_runtime.tools.schemas.common import SchemaObject, Text

from .models import GroupedPlan, LocationIntent, Plan, WorkProposal


class DraftVerification(SchemaObject):
    method: Literal["self", "user"] = Field(
        description="Required. Use self for model assessment, or user when the user must confirm the delivery.",
    )
    question: str = Field(
        max_length=2000, description="Required. For user, ask a concrete confirmation question. For self, use an empty string.",
    )

    @field_validator("question")
    @classmethod
    def check_question(cls, value, info):
        method = info.data.get("method")
        if method == "user" and not value.strip():
            raise ValueError("Provide a confirmation question when method is user.")
        if method == "self" and value:
            raise ValueError("Use an empty question when method is self.")
        return value


class DraftCriterion(SchemaObject):
    text: Text = Field(description="Required. State a condition that can be assessed against the delivery.")
    required: bool = Field(description="Required. True for a mandatory criterion, false for an optional criterion.")
    verification: DraftVerification = Field(description="Required. Choose self-assessment or explicit user confirmation.")

    def to_domain(self):
        return self.model_dump(exclude={"verification": {"question"}} if self.verification.method == "self" else None)


class DraftLocalReview(DraftCriterion):
    key: Text = Field(description="Required. Unique key for this step's rule. Use this key in a later wait_for.")


class DraftInitial(SchemaObject):
    goal: Text = Field(description="Required. Business goal of the new task.")
    constraints: list[Text] = Field(max_length=30, description="Required. Long-term constraints. Use [] if none.")
    criteria: list[DraftCriterion] = Field(
        max_length=30, description="Required. Long-term criteria in order. Reference them as C1, C2, etc. Use [] if none.",
    )


class DraftRequirementOperation(SchemaObject):
    op: Literal["add", "replace", "remove"] = Field(description="Required. Operation on the chosen long-term requirement.")
    field: Literal["goal", "constraints", "criteria"] = Field(
        description="Required. Target field. A task goal can only be replaced as a whole.",
    )
    id: str | None = Field(default=None, description="Existing requirement ID for replacement or removal. Omit for additions or goal replacement.")
    client_ref: str | None = Field(default=None, description="Optional alias for a newly added criterion referenced by this plan.")
    value: Text | DraftCriterion | None = Field(
        default=None, description="Text for goals or constraints, criterion object for criteria. Omit for removal.",
    )
    evidence: Text = Field(description="Required. Exact quote from the current user message authorizing this change.")


class DraftRequirementPatch(SchemaObject):
    operations: list[DraftRequirementOperation] = Field(
        max_length=30, description="Required. Permanent changes explicitly requested by the user. Use [] if none.",
    )


class DraftWait(SchemaObject):
    step_key: Text = Field(description="Required. Key of the earlier step in this task that produces the delivery.")
    criterion_ref: Text = Field(
        description="Required. Criterion requiring user confirmation on the producer step. Use its local review key, task criterion ID, or new criterion alias.",
    )
    artifact_role: Text = Field(
        default="response", description="Delivery role to confirm. Omit or use response for the reply. For a file, match its delivery role.",
    )


class DraftStepSpec(SchemaObject):
    goal: Text = Field(description="Required. Step goal, scope, and expected deliverable.")
    constraints: list[Text] = Field(description="Required. Constraints specific to this step. Use [] if none.")
    criteria: list[Text] = Field(description="Required. Text acceptance conditions for this step. Use [] if none.")
    local_reviews: list[DraftLocalReview] = Field(
        max_length=30, description="Required. Step-local review rules with unique keys. Use [] if none.",
    )
    criterion_refs: list[str] = Field(
        description="Required. Task criterion IDs or new criterion aliases. Use [] for the default mandatory criteria.",
    )
    wait_for: list[DraftWait] = Field(
        description="Required. User confirmation gates on earlier steps. Use [] for no gates. Use depends_on for ordinary ordering.",
    )
    source_message_refs: list[str] | None = Field(
        default=None, max_length=6,
        description="Copy the verified message IDs this step must reuse from confirmed_handoff.sources. "
                    "Use [] if none apply. A single step inherits all verified messages when omitted.",
    )


class DraftStep(SchemaObject):
    work_proposal: WorkProposal | None = Field(default=None, description='Optional execution DAG. For known UI work include one computer_use unit per independent browser workflow and separate main_agent units for data processing. Omit for simple non-UI tasks.')
    key: Text = Field(description="Required. Unique step key across this plan, used in dependency references.")
    step_spec: DraftStepSpec = Field(description="Required. Goal, constraints, and acceptance conditions for this step.")
    depends_on: list[str] = Field(
        description="Required. Keys of prerequisite steps in this task. Use [] if independent. Use wait_for for user confirmation.",
    )
    input_locations: list[LocationIntent] = Field(
        description="Required. Input locations established in the conversation. Use [] if none are established.",
    )
    output_target: LocationIntent | None = Field(default=None, description="Known output location. Omit when unspecified.")
    allowed_tool_groups: list[Literal["project_read", "project_write", "execution", "browser", "computer_use"]] | None = Field(
        default=None, description="Restrict the step to the listed tool groups. Omit to use the default policy. Use project_read for read-only work.",
    )


class DraftTask(SchemaObject):
    relation: Literal["new", "continue", "refine", "followup"] = Field(
        description="Required. Create a task, continue the same goal, refine existing requirements, or create a task based on a prior task.",
    )
    task_id: str | None = Field(default=None, description="Candidate task ID for continue, refine, or followup. Omit for new.")
    initial_requirements: DraftInitial | None = Field(
        default=None, description="Required for new or followup. Omit for continue or refine.",
    )
    task_patch: DraftRequirementPatch = Field(
        default_factory=lambda: DraftRequirementPatch(operations=[]), description="Permanent changes for continue or refine. Omit when there are no changes or the task is new.",
    )
    steps: list[DraftStep] = Field(
        min_length=1, max_length=6, description="Required. Executable steps for this business goal, with dependencies within this task.",
    )

    def to_domain(self):
        task = self.model_dump(exclude_none=True)
        if self.initial_requirements is not None:
            task["initial_requirements"]["criteria"] = [
                rule.to_domain() for rule in self.initial_requirements.criteria
            ]
        for change, data in zip(self.task_patch.operations, task["task_patch"]["operations"], strict=True):
            if isinstance(change.value, DraftCriterion):
                data["value"] = change.value.to_domain()
        for step, data in zip(self.steps, task["steps"], strict=True):
            data["step_spec"]["local_reviews"] = [rule.to_domain() for rule in step.step_spec.local_reviews]
        return task


class PlanDraft(SchemaObject):
    kind: Literal["chat", "tasks", "clarify"] = Field(description="Required. Reply conversationally, execute tasks, or ask a clarifying question.")
    question: str = Field(description="Required. Ask one question for clarify. Otherwise use an empty string.")
    tasks: list[DraftTask] = Field(
        max_length=6, description="Required. One task per business goal, at most six steps across all tasks. Use [] for chat or clarify.",
    )

    @field_validator("question")
    @classmethod
    def check_question(cls, value, info):
        kind = info.data.get("kind")
        if kind == "clarify" and not value.strip():
            raise ValueError("Provide a question when kind is clarify.")
        if kind in {"chat", "tasks"} and value:
            raise ValueError("Use an empty question when kind is chat or tasks.")
        return value

    def compile(self) -> Plan:
        grouped = GroupedPlan.model_validate({
            "kind": self.kind, "question": self.question, "tasks": [task.to_domain() for task in self.tasks],
        }, strict=True)
        return grouped.compile()
