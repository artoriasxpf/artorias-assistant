from typing import Literal

from pydantic import Field, field_validator

from .common import SchemaObject, Text

EVIDENCE_DESCRIPTION = (
    "Optional. Defaults to response for final_text. For tool evidence, copy a committed change_id, "
    "published artifact_id, or completed execution_id from this step. File evidence alone needs no delivery entry."
)


class Delivery(SchemaObject):
    artifact_id: Text = Field(
        description='Required ID from the tool result. Use a published artifact_id or a committed change_id, including screenshots and downloads. Verified files are linked automatically.',
    )
    role: Text = Field(description='Required stable file role, unique within the submission. Reuse it for updates. Match wait_for.artifact_role when review is required. response is reserved for final_text.')


class Milestone(SchemaObject):
    key: Text = Field(description='Required stable milestone key. Reuse it when updating the same milestone.')
    text: Text = Field(description='Required milestone actually reached in this step.')
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description=EVIDENCE_DESCRIPTION,
    )


class Blocker(SchemaObject):
    op: Literal["open", "resolve"] = Field(description='Required action. Use open to record a blocker and resolve to close it.')
    id: Text = Field(description='Required stable blocker ID. To resolve, use the existing ID.')
    text: Text = Field(description='Required reason the work is blocked or explanation of how it was resolved.')
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description=EVIDENCE_DESCRIPTION,
    )


class Claim(SchemaObject):
    id: Text = Field(description='Required criterion ID from the execution context.')
    claim: Literal["met", "partial", "unmet"] = Field(
        description='Required assessment of this criterion alone. Use partial or unmet when evidence is insufficient. User review still requires confirmation.',
    )
    reason: Text = Field(description='Required rationale grounded in actual results.')
    artifact_id: Text | None = Field(
        default=None, description='Optional ID from deliveries for user review of a file. Omit for review of final_text.',
    )


class FinishStep(SchemaObject):
    schema_version: Literal[2] = Field(default=2, description='Default 2. Delivery contract version.')
    step_outcome: Literal["completed", "partial", "blocked", "failed"] = Field(
        description='Required. completed meets the goal; partial has an incomplete delivery; blocked needs a prerequisite; failed has no usable delivery. Ignore recovered errors when choosing the outcome.',
    )
    final_text: str = Field(
        min_length=1, max_length=100000,
        description='Required nonblank user-facing result for every outcome. Include findings and unresolved gaps. Omit internal criterion, constraint, and step IDs.',
    )
    delivery_summary: Text | None = Field(default=None, description='Optional short summary of what this step delivered. Exclude other steps and tasks.')
    deliveries: list[Delivery] = Field(
        default_factory=list, max_length=30,
        description='Optional files produced for this step’s goal to hand off or submit for user review.',
    )
    milestones: list[Milestone] = Field(
        default_factory=list, max_length=30, description='Optional milestones reached by this step, with evidence references. Exclude milestones of other steps.',
    )
    blocker_changes: list[Blocker] = Field(
        default_factory=list, max_length=30, description='Optional blocker updates and their evidence references.',
    )
    criterion_claims: list[Claim] = Field(
        default_factory=list, max_length=60,
        description='Required if claim_scope.required_ids is nonempty. Include every required ID once. Other claims must be in allowed_ids.',
    )

    @field_validator("final_text")
    @classmethod
    def check_text(cls, value):
        if not value.strip():
            raise ValueError("final_text 不能为空白")
        return value
