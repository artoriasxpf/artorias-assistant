from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema

from artorias_shared.browser import origin
from artorias_shared.cur.contracts import ComputerScope
from .common import SchemaObject
from .issues import field_issue


# Stored plans can still contain the retired browser group.
ToolGroup = Literal['project_read', 'project_write', 'execution', 'computer_use'] | SkipJsonSchema[Literal['browser']]


class UnitSpec(SchemaObject):
    executor_type: Literal['main_agent','computer_use'] = Field(default='main_agent',description='Optional executor. Use computer_use for one complete interactive UI goal. Default main_agent handles files, scripts, analysis, and synthesis.')
    computer_use: ComputerScope | None = Field(default=None,description='Required only for computer_use. Provide the starting surface. Name any required deliveries or exact destinations in the unit goal and output. CUR selects actions and asks for file permission as needed.')

    @model_validator(mode='after')
    def executor_scope(self):
        if self.executor_type == 'computer_use':
            if self.computer_use is None:
                raise ValueError('computer_use requires a surface')
            if self.computer_use.surface.kind=='browser':
                origin(self.computer_use.surface.url)
            elif self.computer_use.upload_paths or self.computer_use.download_paths or self.computer_use.capture_paths:
                raise ValueError('Desktop delegation does not support browser file transfers')
            if self.tool_groups is not None and self.tool_groups != ['computer_use']:
                raise ValueError('Keep non-UI work in a separate main_agent unit')
            self.tool_groups = ['computer_use']
        elif self.computer_use is not None or 'computer_use' in (self.tool_groups or ()):
            raise ValueError('Set executor_type=computer_use and provide computer_use.surface')
        return self

    key: str = Field(min_length=1, max_length=64, description='Required unique key within this plan. root is reserved.')
    goal: str = Field(min_length=1, max_length=2000, description='Required independent goal. Specify known inputs, scope, and constraints.')
    output: str = Field(min_length=1, max_length=1000, description='Required verifiable result or artifact for downstream work.')
    depends_on: list[str] = Field(default_factory=list, description='Optional unit keys whose results are needed. Forward references are allowed. Do not use step keys, artifact names, or root.')
    tool_groups: list[ToolGroup] | None = Field(
        default=None, description='Optional tool groups. Defaults to read-only. Write, execution and computer_use groups trigger exclusive scheduling and remain limited by step permissions.',
    )


class WorkProposal(SchemaObject):
    units: list[UnitSpec] = Field(
        min_length=1, max_length=16, description='Required work units. A single unit is allowed for a computer-use workflow. Dependencies, not array order, determine scheduling.',
    )
    combine: str = Field(
        min_length=1, max_length=2000, description='Required root synthesis goal. Describe how to use child results, resolve conflicts or gaps, and deliver the final result.',
    )

    @model_validator(mode="after")
    def validate_dependencies(self):
        if len(self.units)==1 and self.units[0].executor_type!='computer_use':
            raise ValueError('Only computer_use may be a single child')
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
    ] = Field(default='other', description='Defaults to other. Select the actual source type when known.')
    ref: str = Field(
        min_length=1, max_length=500,
        description='Required source reference. Use a path with optional line for file, call_id for tool_result, execution_id for execution, artifact_id for artifact, change_id for change, a message or delivery reference for message, and a URL for external.',
    )
    note: str = Field(default='', max_length=240, description='Optional explanation of what this source supports or how to reuse it.')


WorkUnitDetail = Annotated[str, Field(min_length=1, max_length=240)]


class FinishWorkUnit(BaseModel):
    """Handoff from a child work unit to its dependents."""

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    result: str = Field(
        min_length=1, max_length=16000,
        description='Required usable handoff that addresses goal and output. Put findings, artifact locations, and gaps in the first 1200 characters. If blocked, explain what was tried and what is needed.',
    )
    outcome: Literal['completed', 'partial', 'blocked'] = Field(
        default='completed',
        description='Default completed. Use partial for incomplete results or blocked when progress cannot continue. All outcomes end the child and allow downstream work.',
    )
    evidence: list[EvidenceRef] = Field(
        default_factory=list, max_length=8,
        description='Optional references for verifying or reusing the result.',
    )
    covered: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='Optional scope actually inspected, processed, changed, or verified.',
    )
    not_covered: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='Optional gaps that may affect downstream conclusions.',
    )
    assumptions: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='Optional assumptions behind the result, including inherited assumptions.',
    )
    blockers: list[WorkUnitDetail] = Field(
        default_factory=list, max_length=8, description='Optional obstacles. Include them for partial or blocked outcomes when known.',
    )
