# Artorias Agent 上下文构建：架构设计与分析

> 本文档描述 `src/artorias_runtime/context/`、`agent/`、`tasks/` 与 `integrations/memory/` 协同构建 Agent 上下文的方式，覆盖会话、规划、执行三条路径的上下文结构、优先级、注入顺序、压缩规则与模块依赖，并给出结构优化建议。

## 1. 总览

### 1.1 三个生命周期

| 生命周期 | 模式 | 入口 | 主要产物 |
|---|---|---|---|
| 会话（Conversation） | `conversation` | `TaskRuntime.execute` → `engine.converse` | 直接回答 / `plan_task` 交接 |
| 规划（Planner） | `planner` | `TaskPlanner.plan` | `Plan`（tasks/steps） |
| 执行（Execution） | `execution` | `engine.execute` | Step / Work Unit 交付 |

三者使用同一套抽象，但**不是同一个 agent loop**：会话与执行各自有独立 graph/checkpoint，Planner 是一次结构化模型调用，无工具。

### 1.2 核心抽象

```text
ContextEnvelope
  ├─ mode: conversation | execution | planner
  ├─ instructions: str                        # 静态行为规则
  └─ sections: list[ContextSection]           # 有序数据段

ContextSection
  ├─ name: 内部段名
  ├─ kind: instructions|state|request|memory|evidence|preferences|...
  ├─ content: 数据 / 文本
  ├─ priority: ReductionPriority
  ├─ role / wire_name: provider 消息 role 与 name
  ├─ group: 用于整组裁剪的分组键
  ├─ json_content: 是否 JSON 序列化
  └─ source_position: 稳定定位（grouped 段才有）

Reduction(section, priority, apply, refs)
ReductionPriority: REQUIRED=0 < DEPENDENCY=1 < SUMMARY=2 < RECENT=3 < PREVIEW=4 < OPTIONAL_GUIDANCE=5
```

关键约定：

- `priority` 是**裁剪优先级**（数字越大越先被移除），不发给模型；
- 注入顺序决定模型“先看谁/更信谁”；
- 动态数据用带 `wire_name` 的具名消息发送，静态规则放 `instructions`；
- 内部定位 `source_position`（如 `artorias-context:<run>:<message_id>`）与 provider 消息 `name` 分离，使 checkpoint 升级不污染 provider 协议。

模块文件：

| 文件 | 职责 |
|---|---|
| `context/__init__.py` | `ContextSection` / `ContextEnvelope` / `render_message` / `render` / label/unlabel |
| `context/budget.py` | `ReductionPriority` / `Reduction` / `budget_options` / `fit_context` |
| `context/projection.py` | `snapshot_reductions` / `_optional_groups` / `_named_projections` / `fit_messages` |
| `context/agent.py` | `agent_context` / `workspace_section` / `unit_section` / `data_section` |
| `context/instructions.py` | 会话/执行静态规则、`file_instructions`、workspace/unit 说明 |
| `context/planning.py` | `planning_context` / `planning_options` / `planner_messages` |

---

## 2. 三条流程与上下文

### 2.1 Conversation（会话）

**流程**

```text
用户消息
  → TaskRuntime.execute（无已存 plan，planner 为空，非 resume/decision）
  → ConversationEntry.tools(task_search)          # 6 个会话工具
  → engine.converse(run, tools)
  → DeepAgentRuntime.execute(conversation=True)
  → create_agent(system_prompt=instructions)
```

**上下文结构（按注入顺序）**

| 顺序 | 段 | priority | 内容 | 来源 |
|---|---|---|---|---|
| 0 | system prompt | — | 英文会话规则 + scope_guidance + workspace 使用说明 | `conversation_instructions()` |
| 1 | `artorias_workspace` | REQUIRED | `{runtime_location, workspace...}` | `conversation_environment()` |
| 2 | `artorias_prior_task_choices` | REQUIRED | 上轮候选任务 | `ConversationEntry.prior_choices()` |
| 3 | `artorias_session_summary` | SUMMARY | 会话摘要 | `SessionMemory.context()` |
| 4 | 历史消息 | RECENT | user/assistant 消息，带 `[Historical message_ref: ...]` | `session_history(fallback_turns=15)` |
| 5 | current request | REQUIRED | 本轮用户消息 | `run['input']` |

**工具**：`read_interaction`、`read_task`、`search_tasks`、`search_interactions`、`plan_task`、`ask_task_choice`。

**注意**

- 历史消息按 `run` 分组（`group=run`），整轮裁剪；
- `plan_task` / `ask_task_choice` 触发 `PlanHandoff` 直接 `jump_to end`；
- `recursion_limit = 24`。

### 2.2 Planner（规划）

**流程**

```text
plan_task 成功
  → TaskRuntime.execute 读到 conversation_entries.state = planning_requested
  → TaskPlanner.plan(run, candidates)
  → planning_context 生成 payload
  → planning_options 生成降级序列
  → planner_messages 渲染
  → prepare_structured → 结构化输出
  → install → task_steps
```

**上下文结构**

```text
system
  ├─ PLANNER（业务路由器规则）
  ├─ JSON 示例
  ├─ handoff 说明（有 conversation_handoff 时）
  ├─ PREFERENCE_GUIDANCE（有 user_preferences 时）
  └─ feedback（重试时）

artorias_workspace（有 workspace_environment 时，REQUIRED）

artorias_planner_validation（重试 feedback，REQUIRED）

user: planner_request（payload，REQUIRED）
```

**payload 字段与降级优先级**

| payload 字段 | 降级优先级 | 说明 |
|---|---|---|
| `input` | REQUIRED | 当前用户请求 |
| `confirmed_handoff` | REQUIRED | `{request, sources}` |
| `workspace_environment` | REQUIRED（拆到 workspace 消息） | 当前 workspace |
| `user_preferences` | OPTIONAL_GUIDANCE | 先被移除 |
| `session_summary` / `session_summary_guidance` | SUMMARY | 之后移除 |
| `recent` | RECENT | 按 run 逐轮缩短 |
| `candidates`（preview） | PREVIEW | 先去除 summary/progress/previous_attempt 明细 |

**降级顺序**（`planning_options` → `budget_options`，按 `-priority`）：

```text
user_preferences(5) → candidate_previews(4) → recent(3) → session_summary(2) → base_payload
```

**注意**

- 注入的 custom planner 走 `planner_messages` + `check_request(model=None)`（按传输字节上限），但回调仍收到内部 payload 以保持契约；
- 默认 planner 用 `create_model` + `check_request(model)`。

### 2.3 Execution（执行）

**流程**

```text
Plan 安装
  → ordered_steps 依次执行
  → ContextBuilder.build(run, step) → run['task_context']（含快照）
  → engine.execute(run)（conversation=False）
  → create_deep_agent(...)
```

**上下文结构（按注入顺序）**

| 顺序 | 段 | priority | 内容 | 来源 |
|---|---|---|---|---|
| 0 | system prompt | — | `execution_instructions` + `WORKSPACE_INSTRUCTIONS` + `UNIT_INSTRUCTIONS` | `instructions.py` |
| 1 | `artorias_work_unit` | REQUIRED | unit name/goal/dependency_results | `unit_section(general)` |
| 2 | `artorias_workspace` | REQUIRED | `ws.describe()` + interaction_locations | `workspace_section()` |
| 3 | `artorias_file_guidance` | OPTIONAL_GUIDANCE | 文件读取/搜索/分页指引 | `file_instructions(tool_names)` |
| 4 | `execution_rules` | REQUIRED | source_messages / task_result_read 使用说明 | `agent_context()` |
| 5 | `artorias_task_snapshot` | REQUIRED | 完整 task_context JSON | `ContextBuilder.build()` |
| 6 | `artorias_available_evidence`（请求期） | — | 可用交付证据 refs | `FinishStepEvidence` |
| 7 | request | REQUIRED | `execution_request` / `run.input` | `run` |

**工具**：workspace 文件工具 + `finish_step` + `result_tool` + `interaction_read_tool(source_messages)` + work unit 控制工具 + project memory 工具。

**Work Unit 分支**

- `thread_id = unit:<unit_id>[:combine]`；
- child 单元移除 `finish_step`，用 `finish_work_unit`；
- `recursion_limit = 200`；
- checkpoint 恢复通过 `decision` / `device_resume` / `unit.resume_graph`。

**无 `task_context` 的执行**（如 `plan.kind == 'chat'`）

- 不生成 `artorias_task_snapshot`；
- 改用会话历史策略（summary + 历史消息）；
- 仍保留 workspace 与 workspace 工具。

---

## 3. 压缩规则

### 3.1 统一降级框架

`context/budget.py` + `context/projection.py` 提供两类可组合的 `Reduction`：

```text
_optional_groups(sections)     → 按 (priority, group) 整组删除
_named_projections(messages)   → 具名快照/unit 里把“正文”换成“引用”
fit_messages(messages, sections, fits)
  = budget_options([*optional_groups, *named_projections])
```

### 3.2 不同组成部分的压缩规则

| 组成部分 | 生命周期 | 压缩规则 |
|---|---|---|
| instructions / system prompt | run | 永不压缩 |
| `artorias_workspace` | run | REQUIRED，永不裁剪 |
| `artorias_prior_task_choices` | run | REQUIRED，永不裁剪 |
| `artorias_task_snapshot` | 已安装 step | 整体保留；**内部**字段按 `snapshot_reductions` 缩减 |
| `artorias_work_unit` | unit | 整体保留；`dependency_results` 预览可置空、保留 key/ref |
| `artorias_file_guidance` | 请求 | OPTIONAL_GUIDANCE，最先整段删除 |
| `artorias_user_preferences` | 请求 | OPTIONAL_GUIDANCE，最先整段删除，且每次重读/可撤销 |
| `artorias_available_evidence` | 请求 | 当前**不参与缩减**（需确认上界） |
| session summary | run | SUMMARY；摘要本身 ≤5000 字符校验；超限先于 recent 之前/之后按优先级移除 |
| recent / history | run | RECENT；按 run 整轮删除，从最旧开始 |
| source_messages 正文 | step | DEPENDENCY；删正文，保留 message_ref / message_refs / next_offset |
| dependency_results 预览 | step/unit | DEPENDENCY；删 preview，保留 key + result_ref + has_more |
| source_results 预览 | step | PREVIEW；删 content，保留 result_ref + has_more |
| history 中的 task_result 预览 | step | PREVIEW；删 content，保留 result_ref |
| history 中的 user 消息 | step | RECENT；整轮移除 |
| previous_attempt 明细 | step | PREVIEW；有 steps 时退化为 attempt_overview，保留 run |
| task.summary | step | PREVIEW；置空，保留 task id |
| candidates 预览 | planner | PREVIEW；去掉 summary/progress/recent_steps/previous_attempt 明细 |
| project memory | 请求 | token 预算 ≤8% 输入上限，最多 4 条，超预算丢弃 |
| 图内工具结果 | 请求 | deterministic 压缩：旧完成批次折叠为 `_batch_note`，file-read receipt 可用 `context_history_read` 回读 |

### 3.3 三层压缩的执行顺序（模型请求前）

`ContextCompaction.awrap_model_call` 内：

```text
1. usage(messages)                     # token/byte 压力
2. project(...)                        # 工具轮次确定性压缩 / hybrid 模型摘要
3. fit_messages(...)                    # optional groups + named projections
4. 偏好注入（旧偏好先删，再按需加）
5. project memory（token 预算）
6. check_request(...)                   # 硬上限；超限抛 RequestTooLarge
```

另有：

- **快照构建期**：`ContextBuilder` 可选 `budget` 时用 `fit_context(snapshot_reductions)`；
- **Planner**：`planning_options` 独立降级窗口。

### 3.4 硬上限

- token 上限：`model_metadata` 的输入预算，可被 `ARTORIAS_CONTEXT_MAX_INPUT_TOKENS` 压低；
- 字节上限：`ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES`；
- 无模型（注入 planner）：按 `ARTORIAS_REQUEST_MAX_BYTES` 字节上限；
- `ARTORIAS_CONTEXT_COMPACTION`：`off / deterministic / hybrid`；
- 水位：`ARTORIAS_CONTEXT_HIGH_WATER`(0.80)、`ARTORIAS_CONTEXT_TARGET`(0.65)。

---

## 4. 模块/代码依赖关系

### 4.1 依赖方向（自上而下调用）

```text
agent/service.py（编排）
  ├─ context/agent.py        agent_context / workspace / unit / data_section
  ├─ context/instructions.py 系统规则
  ├─ context/__init__.py     Envelope / Section / render
  ├─ agent/compaction.py     ContextCompaction（工具轮压缩 + fit_messages + 偏好 + project memory）
  │    ├─ context/projection.py  fit_messages
  │    ├─ context/budget.py      ReductionPriority / Reduction
  │    └─ agent/budget.py        工具结果摘录助手
  ├─ agent/evidence.py       FinishStepEvidence（请求期证据）
  └─ agent/budget.py         _batch_note / _compact_result / _completed_batches

tasks/planner.py
  ├─ context/planning.py     planning_context / planning_options / planner_messages
  ├─ context/budget.py       Reduction / ReductionPriority
  └─ agent/compaction.py     check_request

tasks/context.py（ContextBuilder）
  ├─ context/budget.py       fit_context
  └─ context/projection.py   snapshot_reductions

integrations/memory/summary.py
  ├─ SessionMemory（摘要校验 + 历史回退）
  ├─ SessionHistory
  └─ fallback_history / _history

integrations/memory/history.py     权威消息/任务回读
integrations/memory/history_tools.py read_interaction / read_task / interaction_read_tool

model_provider/
  ├─ tokens.count_input_tokens（序列化时排除 id/artifact 等）
  ├─ metadata.limits_for_model
  └─ structured.prepare_structured
```

### 4.2 数据流向

```text
Store(app.sqlite)
  ├─ messages / runs / interaction_commits
  │     └→ SessionMemory / session_history / ConversationHistory
  ├─ tasks / task_steps / task_step_waits / context_snapshots
  │     └→ ContextBuilder → task_context snapshot
  └─ context_compactions
        └→ hybrid 模型摘要缓存

Memory Service（外部）
  └─ /v2/memory/sessions/read → session summary

Workspace（device/cloud）
  └─ analysis_entries / analysis_search / analysis_text
        └→ project_search / project_search_file / project_read*
```

---

## 5. 代码结构优化建议

当前结构已经收敛为“Envelope/Section + 统一 Reduction 预算”，方向正确。以下为可继续推进的优化点，按优先级排列：

1. **统一 `instructions` 的承载方式**
   `ContextEnvelope.instructions` 目前只有 Conversation 使用；Execution 在 `service.py` 里直接拼 `execution_instructions(...)`，Planner 又把规则当 `planner_rules` section。建议让三种模式都把“静态规则”交给 envelope 或统一由 `render` 生成 system prompt，避免规则散落三处。

2. **把命名消息常量集中化**
   `artorias_workspace / artorias_work_unit / artorias_task_snapshot / artorias_file_guidance / artorias_session_summary / artorias_prior_task_choices / artorias_user_preferences / artorias_available_evidence / artorias_planner_validation` 散落在多个文件。建议集中到一个 `context/names.py`，减少拼写不一致和重构成本。

3. **`artorias_available_evidence` 纳入预算**
   `FinishStepEvidence` 是请求期插入、不在 `sections`，因此 `fit_messages` 不会缩减它。若证据 refs 有上界则明确注释；否则应给它一个 `Reduction`（比如去正文保 ref）。

4. **清理 `RequestBudget` / `check_budget` 死代码**
   `agent/budget.py::RequestBudget` 与 `check_budget` 目前无调用点（实际字节/工具结果压缩已由 `ContextCompaction` 承担）。建议删除或明确保留为调试接口，避免两套预算入口并存。

5. **收敛 `agent/budget.py` 与 `context/budget.py`**
   前者是“字节级工具结果摘录”，后者是“上下文段缩减”。二者配合但边界不直观。建议把 `agent/budget.py` 中仅服务 `projection/compaction` 的纯函数移入 `context/`，只留 provider 请求边界相关逻辑。

6. **Planner 自定义分支再做一次归一**
   当前两条分支都走 `planner_messages + check_request`，差异只剩“默认返回 prepared request / 自定义返回 payload”。可抽一个 `_prepare_plan_request(...)`，用返回值区分，进一步消掉 `_fit_plan` 内外的不对称。

7. **快照构建期补充观测**
   `ContextBuilder` 调用 `fit_context(snapshot_reductions)` 时丢弃了 `changes`；请求期有 `context_reductions` 日志。建议构建期也记录被缩减的段与保留引用。

8. **快照体量监控**
   `budget=None` 后 `context_snapshots` 会保存较完整快照。建议增加单快照字节指标，确认取消总预算后存储可控。

9. **补齐关键测试**
   - checkpoint 恢复不重复追加首条用户消息/工具结果/偏好；
   - 无 `task_context` 的 execution 分支；
   - `ContextBuilder` 有/无 budget 的 golden；
   - `artorias_available_evidence` 超界行为。

---

## 6. 一句话总结

Artorias 的上下文构建采用 **“静态 instructions + 有序 named sections + 统一 Reduction 预算”** 的架构：会话、规划、执行各自选择 section 并决定注入顺序；超限时按 `ReductionPriority` 逐级降级，优先丢可选指引/预览、保留请求与引用，最终由 token/字节硬上限兜底。当前结构合理，剩余工作是统一 instructions/命名/预算入口、清理死代码并补足快照与 checkpoint 场景的测试。
