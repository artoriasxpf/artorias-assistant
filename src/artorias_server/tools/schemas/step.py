from typing import Literal

from pydantic import Field, field_validator

from .common import SchemaObject, Text


class Delivery(SchemaObject):
    artifact_id: Text = Field(description="从本次发布回执复制 artifact_id 或已提交的变更 ID。文件路径、执行 ID 均不能代替。")
    role: Text = Field(description="本次交付内唯一的产物角色，response 为保留角色。")


class Milestone(SchemaObject):
    key: Text = Field(description="标识该阶段成果的稳定 key。")
    text: Text = Field(description="当前步骤实际取得的阶段成果。")
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description="省略即引用 response。显式填本次声明的交付 ID 或本步已结束的执行 ID，自然语言说明写入 text。",
    )


class Blocker(SchemaObject):
    op: Literal["open", "resolve"] = Field(description="open 记录阻塞，resolve 关闭已有阻塞。")
    id: Text = Field(description="阻塞事项的稳定 ID，关闭时引用已有 ID。")
    text: Text = Field(description="阻塞原因或解除说明。")
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description="省略即引用 response。显式填本次声明的交付 ID 或本步已结束的执行 ID，自然语言说明写入 text。",
    )


class Claim(SchemaObject):
    id: Text = Field(description="本 step 适用的 criterion ID，使用执行上下文给出的标识。")
    claim: Literal["met", "partial", "unmet"] = Field(description="本项标准的自评，与整步状态分别判断。step 部分交付时某项仍可 met；用户审阅项仍须用户确认。")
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
        description="有 criterion_refs 时覆盖全部指定项，否则覆盖快照的全部必选标准；另加必选 local_reviews。每个 ID 仅一次，使用运行时 required_ids、allowed_ids。",
    )

    @field_validator("final_text")
    @classmethod
    def check_text(cls, value):
        if not value.strip():
            raise ValueError("final_text 不能为空白")
        return value
