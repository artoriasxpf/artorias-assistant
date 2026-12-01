from typing import Literal

from pydantic import Field, model_validator

from .common import SchemaObject, Text


class Delivery(SchemaObject):
    artifact_id: Text = Field(description="当前 step 发布时获得的产物 ID。")
    role: Text = Field(description="本次交付内唯一的产物角色，response 为保留角色。")


class Milestone(SchemaObject):
    key: Text = Field(description="标识该阶段成果的稳定 key。")
    text: Text = Field(description="当前步骤实际取得的阶段成果。")
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description="可引用 response、本次声明的交付或当前 step 已结束的执行 ID。",
    )


class Blocker(SchemaObject):
    op: Literal["open", "resolve"] = Field(description="open 记录阻塞，resolve 关闭已有阻塞。")
    id: Text = Field(description="阻塞事项的稳定 ID，关闭时引用已有 ID。")
    text: Text = Field(description="阻塞原因或解除说明。")
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description="可引用 response、本次声明的交付或当前 step 已结束的执行 ID。",
    )


class Claim(SchemaObject):
    id: Text = Field(description="本 step 适用的 criterion ID，使用执行上下文给出的标识。")
    claim: Literal["met", "partial", "unmet"] = Field(description="根据实际证据选择达成、部分达成或未达成。")
    reason: Text = Field(description="基于实际交付和已知工具结果说明自评理由。")
    artifact_id: Text | None = Field(default=None, description="显式要求审阅文件时引用已发布的交付 ID。")


class FinishStep(SchemaObject):
    schema_version: Literal[2] = Field(default=2, description="当前交付契约版本，可省略。")
    step_outcome: Literal["completed", "partial", "blocked", "failed"] = Field(
        description="必填。选择本步实际交付状态。部分交付、受阻或失败时也必须填写 final_text。",
    )
    final_text: str = Field(
        min_length=1, max_length=100000,
        description="所有 step_outcome 均必填。面向用户说明实际成果，以及尚未完成的内容或阻塞原因。",
    )
    delivery_summary: Text | None = Field(default=None, description="可选。本次交付要点，供任务进度引用。")
    deliveries: list[Delivery] = Field(
        default_factory=list, max_length=30, description="可选。列出当前 step 已发布且需要交接的产物 ID 和角色。",
    )
    milestones: list[Milestone] = Field(
        default_factory=list, max_length=30, description="可选。记录本步取得的阶段成果及其来源。",
    )
    blocker_changes: list[Blocker] = Field(
        default_factory=list, max_length=30, description="可选。记录本步遇到或解除的阻塞及其来源。",
    )
    criterion_claims: list[Claim] = Field(
        default_factory=list, max_length=60,
        description="逐条提交本 step 适用的必选标准及 local_reviews 的自评。存在适用标准时遗漏会阻止交付。",
    )

    @model_validator(mode="after")
    def check_text(self):
        if not self.final_text.strip():
            raise ValueError("final_text 不能为空白")
        return self
