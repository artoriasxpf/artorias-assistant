from typing import Literal

from pydantic import Field, field_validator

from .common import SchemaObject, Text

EVIDENCE_DESCRIPTION = (
    "引用正文时用 response，省略时默认引用正文。引用外部结果时，从实际工具回执原样复制 "
    "change_id（已提交的写入）、artifact_id（已发布的产物）或 execution_id（本步已结束的执行）。"
    "文件只作证据时可省略 deliveries。不要填文件路径、调用 ID 或自然语言，说明写入 text。"
)


class Delivery(SchemaObject):
    artifact_id: Text = Field(
        description="从本次发布回执复制已发布的 artifact_id，或从写入工具结果复制已提交的 change_id。"
                    "文件路径、执行 ID 和仅暂存的产物 ID 均不能代替。",
    )
    role: Text = Field(description="为文件填写本次交付内唯一的用途标识，例如 order_report。"
                                  "response 专用于引用 final_text 正文，禁止填入 deliveries[].role。")


class Milestone(SchemaObject):
    key: Text = Field(description="标识该阶段成果的稳定 key。")
    text: Text = Field(description="当前步骤实际取得的阶段成果。")
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description=EVIDENCE_DESCRIPTION,
    )


class Blocker(SchemaObject):
    op: Literal["open", "resolve"] = Field(description="open 记录阻塞，resolve 关闭已有阻塞。")
    id: Text = Field(description="阻塞事项的稳定 ID，关闭时引用已有 ID。")
    text: Text = Field(description="阻塞原因或解除说明。")
    evidence_refs: list[Text] = Field(
        default_factory=lambda: ["response"], min_length=1,
        description=EVIDENCE_DESCRIPTION,
    )


class Claim(SchemaObject):
    id: Text = Field(description="本 step 适用的 criterion ID，使用执行上下文给出的标识。")
    claim: Literal["met", "partial", "unmet"] = Field(
        description="独立评估本项标准，依据不足时选 partial 或 unmet，并说明原因。"
                    "整个步骤仅部分交付时，已满足的单项仍可填 met。用户审阅项仍须用户确认。",
    )
    reason: Text = Field(description="基于实际交付和已知工具结果说明自评理由。")
    artifact_id: Text | None = Field(
        default=None, description="需要用户审阅文件时引用已在 deliveries 中声明的交付 ID。",
    )


class FinishStep(SchemaObject):
    schema_version: Literal[2] = Field(default=2, description="当前交付契约版本，可省略。")
    step_outcome: Literal["completed", "partial", "blocked", "failed"] = Field(
        description="必填。达到本步目标填 completed。有可用交付但目标未全部达到时填 partial。"
                    "缺少权限、输入或其他继续条件时填 blocked。执行失败且没有可用交付时填 failed。"
                    "已恢复的工具报错不决定本步状态。此处使用 step_outcome，子单元的 outcome 属于 finish_work_unit。",
    )
    final_text: str = Field(
        min_length=1, max_length=100000,
        description="所有 step_outcome 均须填写非空白正文。用面向用户的自然语言说明实际成果、结论及仍需关注的缺口或阻塞。"
                    "内部标准编号、约束编号和步骤 key 留在结构化字段中。正文交付无需额外声明文件。"
                    "使用 final_text 提交正文，子单元的 result 不适用于此处。",
    )
    delivery_summary: Text | None = Field(default=None, description="可选。本次交付要点，供任务进度引用。")
    deliveries: list[Delivery] = Field(
        default_factory=list, max_length=30,
        description="可选。仅列出需要交付或提交用户审阅的文件 ID 和角色。",
    )
    milestones: list[Milestone] = Field(
        default_factory=list, max_length=30, description="可选。记录本步取得的阶段成果及其来源。",
    )
    blocker_changes: list[Blocker] = Field(
        default_factory=list, max_length=30, description="可选。记录本步遇到或解除的阻塞及其来源。",
    )
    criterion_claims: list[Claim] = Field(
        default_factory=list, max_length=60,
        description="按任务快照 claim_scope 中的 required_ids 提交全部必选自评，"
                    "每个 ID 仅出现一次，且须在 allowed_ids 中。根据本步目标、相关历史和实际工具结果填写。",
    )

    @field_validator("final_text")
    @classmethod
    def check_text(cls, value):
        if not value.strip():
            raise ValueError("final_text 不能为空白")
        return value
