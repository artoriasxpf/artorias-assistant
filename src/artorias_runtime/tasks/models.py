from typing import Literal
from pydantic import field_validator, Field, ValidationError, model_validator

from artorias_runtime.tools.schemas.common import SchemaObject as PlanObject, Text
from artorias_runtime.tools.schemas.step import (
    Blocker as Blocker,
    Claim as Claim,
    Delivery as Delivery,
    FinishStep as FinishStep,
    Milestone as Milestone,
)
from artorias_runtime.tools.schemas.work import WorkProposal


class SelfAssessment(PlanObject):
    method: Literal["self"] = Field(default="self", description="执行模型根据本步交付自评。")


class UserReview(PlanObject):
    method: Literal["user"] = Field(description="必须由用户确认时使用。")
    question: Text = Field(description="直接询问用户是否认可指定产物或标准。写成可作出明确判断的问题。")


class Criterion(PlanObject):
    text: Text = Field(description="可以按交付成果判断是否达成的验收条件。")
    required: bool = Field(default=True, description="是否为必选验收条件。")
    verification: SelfAssessment | UserReview = Field(default_factory=SelfAssessment, description="默认自评。只有用户明确要求确认时才填 user 及 question。")


class Initial(PlanObject):
    goal: Text = Field(description="新任务的业务目标。")
    constraints: list[Text] = Field(default_factory=list, max_length=30, description="任务长期约束，程序按顺序分配 K1、K2 等 ID。")
    criteria: list[Criterion] = Field(default_factory=list, max_length=30, description="任务长期验收标准，程序按顺序分配 C1、C2 等 ID。")


class RequirementOperation(PlanObject):
    op: Literal["add", "replace", "remove"] = Field(description="长期要求的新增、替换或移除操作。")
    field: Literal["goal", "constraints", "criteria"] = Field(description="操作目标。goal 仅支持整体 replace。")
    id: str | None = Field(default=None, description="替换或移除时填现有条目 ID。新增和替换整体 goal 时省略。")
    client_ref: str | None = Field(default=None, description="为新增标准提供可在本计划内引用的临时别名。永久 ID 由程序分配。")
    value: Text | Criterion | None = Field(default=None, description="goal 或约束用文本，criteria 用 Criterion。remove 省略该字段。")
    evidence: Text = Field(description="支持这一永久变更的本次用户原文片段，必须逐字出现。")


class RequirementPatch(PlanObject):
    expected_revision: int | None = Field(default=None, ge=0, description="程序根据候选任务绑定版本。模型省略。")
    operations: list[RequirementOperation] = Field(default_factory=list, max_length=30, description="只填写用户明确要求的永久变更。")


class LocationIntent(PlanObject):
    intent: Text = Field(description="保留用户原文中的位置或文件名。只有明确路径时才写绝对路径。")
    resolved_path: str | None = Field(
        default=None,
        description="只有能从用户明确给出的位置或已知设备上下文确定本机绝对路径时才填。"
                    "目录填实际目标目录，文件填文件本身。路径不确定时省略，禁止猜测或扩大到父目录。",
    )
    device_id: str | None = Field(default=None, description="仅填写已知设备 ID。")
    workspace_id: str | None = Field(default=None, description="仅填写已知工作区 ID。")


class Wait(PlanObject):
    step_key: Text = Field(
        description="待验收交付由哪一步产生。从同一计划的前置步骤复制 item.key，用于定位用户要确认的交付。",
    )
    criterion_ref: Text = Field(
        description="用户要确认的验收标准。填写前置步骤所用的任务标准 ID，或其 step_spec.local_reviews 的键。"
                    "引用该前置步骤新建的任务标准时可填 client_ref。所引用标准的 verification.method 必须是 user。",
    )
    verdict: Literal["met"] = Field(
        default="met",
        description="放行所需的用户验收结论。固定为 met，可省略。用户确认该标准对应的交付版本后，当前等待条件才满足。",
    )
    artifact_role: Text = Field(
        default="response",
        description="要让用户确认前置步骤的哪份交付。确认回复正文时填 response 或省略。"
                    "确认文件时填前置步骤在 finish_step.deliveries 中为该文件使用的 role，并让该验收标准引用这份文件。",
    )


class LocalReview(Criterion):
    key: Text


def stored_review_rules(spec):
    reviews = spec['local_reviews']
    if isinstance(reviews, dict):
        return reviews
    return {rule['key']: rule for rule in reviews}


class StepSpec(PlanObject):
    goal: Text = Field(description="本步骤具体可交付目标，包含本步操作范围。")
    constraints: list[Text] = Field(default_factory=list, description="仅适用于本步骤的临时约束。")
    criteria: list[Text] = Field(default_factory=list, description="本步文字验收条件，用于执行指导。用户确认规则写在 local_reviews。")
    local_reviews: list[LocalReview] = Field(default_factory=list, max_length=30,
        description="本步骤独有的验收规则列表。每项以唯一 key 供后续步骤引用。用户确认时填写 user 和 question。")
    @field_validator('local_reviews', mode='before')
    @classmethod
    def legacy_reviews(cls, value):
        if isinstance(value, dict):
            return [dict(rule, key=key) for key, rule in value.items()]
        return value

    @field_validator('local_reviews')
    @classmethod
    def unique_reviews(cls, value):
        if len({rule.key for rule in value}) != len(value):
            raise ValueError('本地验收规则 key 必须唯一')
        return value

    criterion_refs: list[str] = Field(
        default_factory=list, description="适用于本步的任务标准 ID，或本步骤新增标准的 client_ref。空列表使用任务必选标准。本地验收键留在 local_reviews。",
    )
    wait_for: list[Wait] = Field(default_factory=list, description="如果当前Step需要依赖 前序Step的产物被用户确认 才能执行，则填写该字段；普通先后顺序依赖只填 depends_on。")
    source_message_refs: list[str] | None = Field(
        default=None, max_length=6, description="Historical message IDs from the verified conversation handoff that this step needs.",
    )


class PlannedStep(PlanObject):
    @model_validator(mode="after")
    def check_executor_access(self):
        if self.work_proposal and any(u.executor_type=='computer_use' for u in self.work_proposal.units):
            if self.allowed_tool_groups is not None and 'computer_use' not in self.allowed_tool_groups:
                raise ValueError('A computer_use unit requires computer_use in the step permissions')
        return self

    work_proposal: WorkProposal | None = Field(default=None, description="已能明确拆分本步骤的执行单元时填写。需要探索后才能拆分时省略。")
    key: Text = Field(description="本计划内唯一的步骤键，供依赖字段引用。")
    step_spec: StepSpec = Field(description="本步骤的目标、临时约束与验收规则。")
    depends_on: list[str] = Field(
        default_factory=list, description="普通执行顺序。仅引用本计划内必须先交付的其他 item key。禁止自引用和环。需要先获用户确认时使用 wait_for。",
    )
    input_locations: list[LocationIntent] = Field(default_factory=list, description="当前用户交互明确指定或可确定的输入文件或操作目录。")
    output_target: LocationIntent | None = Field(default=None, description="当前用户交互明确指定或可确定的输出文件或目录。")
    allowed_tool_groups: list[Literal["project_read", "project_write", "execution", "browser", "computer_use"]] | None = Field(default=None, description="仅允许本步所需的工具组。只读步骤可指定 project_read。")



class TaskDefinition(PlanObject):
    relation: Literal["new", "continue", "refine", "followup"] = Field(default="new", description="new 新建，continue 延续同一目标，refine 调整已有目标或要求，followup 以已有任务为来源另建任务。")
    task_id: str | None = Field(
        default=None, description="continue、refine、followup 必须从本轮候选中选取 ID。new 省略。",
    )
    initial_requirements: Initial | None = Field(default=None, description="new 或 followup 必填。continue 或 refine 省略。")
    task_patch: RequirementPatch = Field(default_factory=RequirementPatch, description="continue 或 refine 的永久需求变更。没有变更时省略。new 和 followup 使用 initial_requirements。")
    @model_validator(mode="after")
    def check_initial(self):
        fresh = self.relation in ("new", "followup")
        errors = []
        if fresh != (self.initial_requirements is not None):
            action = "填写" if fresh else "省略"
            errors.append(_plan_error(("initial_requirements",),
                                      f"relation={self.relation} 时应{action} initial_requirements。"))
        if fresh and self.task_patch.operations:
            errors.append(_plan_error(("task_patch", "operations"),
                                      "新任务的要求写入 initial_requirements。"))
        if errors:
            raise ValidationError.from_exception_data(type(self).__name__, errors)
        return self


class PlannedTask(TaskDefinition):
    steps: list[PlannedStep] = Field(min_length=1, max_length=6, description="同一业务目标下的步骤，包括并行步骤；依赖和审核仅可引用本组。")


class Item(PlannedStep, TaskDefinition):
    task_group: int | None = None  # Internal group ordinal in a compiled plan.


class Plan(PlanObject):
    schema_version: Literal[2] = Field(default=2, description="规划协议版本，使用默认值。")
    kind: Literal["chat", "tasks", "clarify"] = Field(
        description="chat 直接回答，tasks 按 items 调度，clarify 先向用户澄清。",
    )
    question: str = Field(default="", description="kind 为 clarify 时，填写一个可消除歧义的问题。")
    items: list[Item] = Field(default_factory=list, max_length=6, description="tasks 至少一个业务步骤。chat 和 clarify 省略。")

    @model_validator(mode="after")
    def check_references(self):
        errors = []

        def issue(path, message):
            errors.append(_plan_error(path, message))

        if (self.kind == 'tasks') != bool(self.items):
            issue(('items',), 'tasks 需要至少一个步骤；chat 和 clarify 请省略任务列表。')

        by_key = {}
        graph = {}
        reused_tasks = {}
        for index, item in enumerate(self.items):
            base = ('items', index)
            if item.key in by_key:
                issue((*base, 'key'), f'重复步骤键 {item.key}，请分配唯一键。')
            by_key[item.key] = item
            graph[item.key] = set(item.depends_on) | {wait.step_key for wait in item.step_spec.wait_for}
            if (item.relation == 'new') == bool(item.task_id):
                issue((*base, 'task_id'), 'new 省略 task_id；其他 relation 必须从候选中选择。')
            if item.relation in ('continue', 'refine') and item.task_id:
                if item.task_id in reused_tasks and (item.task_group is None or reused_tasks[item.task_id] != item.task_group):
                    issue((*base, 'task_id'), '同一已有任务在本计划中只能执行一次 continue 或 refine。')
                reused_tasks[item.task_id] = item.task_group

        for index, item in enumerate(self.items):
            base = ('items', index)
            allowed_keys = ', '.join(key for key in by_key if key != item.key) or '无'
            for dep_index, key in enumerate(item.depends_on):
                if key == item.key or key not in by_key:
                    issue((*base, 'depends_on', dep_index), f'引用 {key} 无效。可选步骤键为 {allowed_keys}。')

            if item.initial_requirements is not None:
                criteria = _initial_criteria(item)
                for ref_index, ref in enumerate(item.step_spec.criterion_refs):
                    if ref not in criteria:
                        available = ', '.join(criteria) or '无'
                        issue((*base, 'step_spec', 'criterion_refs', ref_index),
                              f'标准 {ref} 不存在。可选任务标准 ID 为 {available}。')
                for key in {rule.key for rule in item.step_spec.local_reviews} & criteria.keys():
                    issue((*base, 'step_spec', 'local_reviews', key), '本地验收键与任务标准 ID 重复。')

            for wait_index, wait in enumerate(item.step_spec.wait_for):
                path = (*base, 'step_spec', 'wait_for', wait_index)
                producer = by_key.get(wait.step_key)
                if producer is None or producer is item:
                    issue((*path, 'step_key'), f'引用 {wait.step_key} 无效。可选步骤键为 {allowed_keys}。')
                    continue
                known = {rule.key: rule for rule in producer.step_spec.local_reviews}
                known.update(_initial_criteria(producer))
                criterion = known.get(wait.criterion_ref)
                if criterion is None and producer.initial_requirements is None:
                    # Existing-task requirements and patch aliases are resolved by the repository.
                    continue
                if criterion is None or not isinstance(criterion.verification, UserReview):
                    available = ', '.join(key for key, rule in known.items()
                                          if isinstance(rule.verification, UserReview)) or '无'
                    issue((*path, 'criterion_ref'),
                          f'{producer.key}.{wait.criterion_ref} 不是用户确认标准。'
                          f'可选 ID 为 {available}。普通先后顺序请改用 depends_on。')

        if not errors and graph:
            remaining = set(graph)
            while remaining:
                ready = {key for key in remaining if not graph[key] & remaining}
                if not ready:
                    for index, item in enumerate(self.items):
                        if item.key in remaining:
                            field = ('step_spec', 'wait_for') if item.step_spec.wait_for else ('depends_on',)
                            issue(('items', index, *field), '依赖形成环或指向环内步骤，请检查 depends_on 和 wait_for。')
                    break
                remaining -= ready

        if errors:
            raise ValidationError.from_exception_data(type(self).__name__, errors)
        return self


def _initial_criteria(item):
    if item.initial_requirements is None:
        return {}
    return {f'C{index}': rule for index, rule in enumerate(item.initial_requirements.criteria, 1)}


def _plan_error(path, message):
    return {'type': 'value_error', 'loc': path, 'ctx': {'error': ValueError(message)}}

class GroupedPlan(PlanObject):
    kind: Literal["chat", "tasks", "clarify"]
    question: str = Field(default="", description="仅 clarify 时填写澄清问题。")
    tasks: list[PlannedTask] = Field(default_factory=list, max_length=6, description="每个独立业务目标一个任务，全计划合计最多六步。")

    def compile(self) -> Plan:
        items = []
        locations = []
        for group, task in enumerate(self.tasks):
            keys = {step.key for step in task.steps}
            definition = task.model_dump(exclude={'steps'})
            for ordinal, step in enumerate(task.steps):
                location = ('tasks', group, 'steps', ordinal)
                refs = set(step.depends_on) | {w.step_key for w in step.step_spec.wait_for}
                if refs - keys:
                    raise ValidationError.from_exception_data(type(self).__name__, [_plan_error(
                        location, f'{step.key} 引用了组外或不存在的步骤 {sorted(refs - keys)}。依赖必须在同一 Task 内。',
                    )])
                items.append(Item(**definition, **step.model_dump(), task_group=group))
                locations.append(location)
        try:
            return Plan(kind=self.kind, question=self.question, items=items)
        except ValidationError as exc:
            issues = []
            for error in exc.errors():
                path = error['loc']
                if len(path) >= 2 and path[0] == 'items':
                    location = locations[path[1]]
                    if len(path) > 2 and path[2] in TaskDefinition.model_fields:
                        location = location[:2]
                    path = (*location, *path[2:])
                elif path == ('items',):
                    path = ('tasks',)
                issues.append(_plan_error(path, error['msg']))
            raise ValidationError.from_exception_data(type(self).__name__, issues) from exc
