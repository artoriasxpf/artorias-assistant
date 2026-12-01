from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .common import SchemaObject


class UnitSpec(SchemaObject):
    key: str = Field(min_length=1, max_length=64, description='本计划内唯一的子单元标识。root 为保留名称。')
    goal: str = Field(min_length=1, max_length=2000, description='该单元独立解决的子问题，以及需要保留的约束。')
    output: str = Field(min_length=1, max_length=1000, description='该单元需要交付给下游的具体结论或产物。')
    depends_on: list[str] = Field(default_factory=list, description='仅引用本提案内必须先交付的子单元 key。')
    tool_groups: list[Literal['project_read', 'project_write', 'execution']] | None = Field(
        default=None, description='确需写入或执行时声明所需工具组，权限受所属 step 的限制。',
    )


class WorkProposal(SchemaObject):
    units: list[UnitSpec] = Field(
        min_length=2, max_length=16, description='必填。列出可独立调度的子单元。依赖必须指向已有子单元且无环。',
    )
    combine: str = Field(
        min_length=1, max_length=2000, description='必填。写明根单元如何使用各交付来完成本 step。',
    )

    @model_validator(mode="after")
    def validate_dependencies(self):
        graph = {unit.key: unit.depends_on for unit in self.units}
        if len(graph) != len(self.units) or 'root' in graph:
            raise ValueError('子单元 key 必须唯一，root 为保留名称')
        if any(len(deps) != len(set(deps)) for deps in graph.values()):
            raise ValueError('依赖不可重复')
        if any(set(deps) - graph.keys() for deps in graph.values()):
            raise ValueError('未知依赖')
        try:
            tuple(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            raise ValueError('工作单元依赖有环：' + ' → '.join(exc.args[1])) from exc
        return self


class EvidenceRef(BaseModel):
    """A traceable source, tool result or deliverable."""

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    kind: Literal[
        'file', 'tool_result', 'execution', 'artifact', 'change', 'message', 'external', 'other',
    ] = Field(default='other', description='引用类型。message 也可引用历史任务结果。')
    ref: str = Field(
        min_length=1, max_length=500,
        description='实际可定位的引用，例如文件路径与行号、工具调用 ID、执行 ID、产物 ID 或 URL。',
    )
    note: str = Field(default='', max_length=240, description='说明该引用支持的结论或供下游复用的用途。')


WorkUnitDetail = Annotated[str, Field(min_length=1, max_length=240)]


class FinishWorkUnit(BaseModel):
    """Handoff from a child work unit to its dependents."""

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    result: str = Field(
        min_length=1, max_length=16000,
        description='必填。提供独立可用的交接内容，回应本单元的 goal 和 output。'
                    '把主要结论、产物和关键缺口放在开头。受阻时说明已尝试什么、原因和后续所需条件。',
    )
    outcome: Literal['completed', 'partial', 'blocked'] = Field(
        default='completed',
        description='建议显式选择。completed 已达到交付目标，partial 有有效结果但未全部完成，'
                    'blocked 缺少继续执行的条件。省略时为 completed。',
    )
    evidence: list[EvidenceRef] = Field(
        default_factory=list, max_length=8, description='下游可核对或复用的来源、工具结果和产物引用。',
    )
    covered: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='本单元实际检查、读取、执行、修改或比较的范围。',
    )
    not_covered: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='尚未完成或未验证、且可能影响下游结论的范围。',
    )
    assumptions: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='影响结论的前提，包含从用户或上游采用的假设。',
    )
    blockers: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='阻碍继续执行的原因。partial 或 blocked 时建议填写。',
    )
