from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .common import SchemaObject
from .issues import field_issue


class UnitSpec(SchemaObject):
    key: str = Field(min_length=1, max_length=64, description='本计划内唯一的子单元标识。root 为保留名称。')
    goal: str = Field(min_length=1, max_length=2000, description='该单元独立解决的子问题，以及需要保留的约束。')
    output: str = Field(min_length=1, max_length=1000, description='该单元需要交付给下游的具体结论或产物。')
    depends_on: list[str] = Field(default_factory=list, description='填写本单元需要消费其交付的其他 unit key，可向后引用。独立单元省略或填 []。不能填 step key、产物名或 root。')
    tool_groups: list[Literal['project_read', 'project_write', 'execution']] | None = Field(
        default=None, description='默认只读。填写工具组名（如 project_write），不要填 project_edit 等工具名。声明写入或执行会触发独占调度；权限仍受 step 限制。',
    )


class WorkProposal(SchemaObject):
    units: list[UnitSpec] = Field(
        min_length=2, max_length=16, description='必填。列出可独立调度的子单元。数组顺序不决定调度。例如 compare 可依赖排在后面的 collect。',
    )
    combine: str = Field(
        min_length=1, max_length=2000, description='必填。作为 root 恢复执行时的目标，写清如何使用各交付、处理冲突或覆盖缺口，以及最终交付什么。',
    )

    @model_validator(mode="after")
    def validate_dependencies(self):
        graph = {unit.key: unit.depends_on for unit in self.units}
        errors = []
        seen = set()
        for i, unit in enumerate(self.units):
            path = ("units", i)
            if not unit.key.strip() or unit.key == "root" or unit.key in seen:
                errors.append(field_issue((*path, "key"), "invalid_unit_key",
                    "请使用非空、唯一且非 root 的单元 key，并同步更新受影响的依赖。",
                    actual=unit.key, item=unit.key))
            seen.add(unit.key)
            prerequisites = set()
            allowed = graph.keys() - {unit.key, "root"}
            for j, dep in enumerate(unit.depends_on):
                if dep not in allowed or dep in prerequisites:
                    errors.append(field_issue((*path, "depends_on", j), "invalid_dependency",
                        "填写需要消费其交付的其他单元 key，或删除重复、无用的依赖。",
                        actual=dep, allowed=allowed, item=unit.key))
                prerequisites.add(dep)
        if not errors:
            try:
                tuple(TopologicalSorter(graph).static_order())
            except CycleError as exc:
                cycle = exc.args[1]
                for key in cycle[:-1]:
                    i = next(i for i, unit in enumerate(self.units) if unit.key == key)
                    errors.append(field_issue(("units", i, "depends_on"), "dependency_cycle",
                        "工作单元依赖有环：" + " → ".join(cycle) + "。删除不必要的环边。",
                        actual=graph[key], item=key))
        if errors:
            raise ValidationError.from_exception_data(type(self).__name__, errors)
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
                    '下游默认只预览前 1200 字符，把主要结论、产物位置和关键缺口放在开头，不能只写“见 evidence”。受阻时说明已尝试什么、原因和后续所需条件。',
    )
    outcome: Literal['completed', 'partial', 'blocked'] = Field(
        default='completed',
        description='建议显式选择。completed 已达到交付目标，partial 有有效结果但未全部完成，'
                    'blocked 缺少继续执行的条件。三种状态均结束本单元并允许下游继续；blocked 不会自动等待或重试。省略时为 completed。',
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
