# 通用 Task Work Plan 与跨 Run 执行设计

当前实现见文末。代码基线为 master 的 `25f68dcd6b913a060febcf95c896f48965ceaca6`。本文定义通用执行模型，并取代旧 [Task Work Plan 设计](task_workplan.md) 中以只读分析驱动调度的目标架构。旧文档保留其历史实现说明。

## 1. 要解决的两件事

一个业务 step 可以连续用完多次执行额度，仍交付同一份结果。实现这一点需要稳定的 step 身份、持久进度和可重派的执行尝试。另一个独立需求是把复杂目标拆成多个可单独调度和汇合的子问题。这才需要显式 work plan。**先让没有 plan 的 step 跨 run 续跑，再接入按需规划。**

例如，“根据历次谈判逐项推导最终报价”可能很长，每项依赖上一项。它适合一个执行单元、多次尝试。“比较三家供应商并给出采购建议”可以在同一 step 内分别评估三家，再综合。两种情况享有相同的预算保护和恢复保证。

## 2. 改造前的 master 基线

| 入口 | 实际行为 | 改造落点 |
|---|---|---|
| [task_schema.sql](../../../src/artorias_server/storage/task_schema.sql)、[tasks/executor.py](../../../src/artorias_server/tasks/executor.py) | task_plan 按 run 保存，task_steps 主键为 (run,key)。执行器按 run 重载原 plan、遍历 step，按 applied_revision 检查要求，图线程以 run:key 起始，交付后再汇总回复。 | 将首次意图规划和已创建 step 的派工分开。保留原始 turn、revision 与回复聚合关系。 |
| [runtime/service.py](../../../src/artorias_server/runtime/service.py) | 新 work plan 入口位于 analysis_plan 分支，默认只对符合条件的只读 step 开启。单元类型决定工具和上下文。部分额度、超时、请求过大异常依据 analyses.revision 是否推进选择重排或暂停，无 plan 时该分支重新抛错。 | 通用 attempt 执行器统一处理进度、预算和结果；领域工具提供自身回执。 |
| [work/schema.sql](../../../src/artorias_server/work/schema.sql)、[work/repository.py](../../../src/artorias_server/work/repository.py)、[work/budget.py](../../../src/artorias_server/work/budget.py) | 已有 unit 依赖选择、活动 attempt 唯一索引和模型调用预留。plan 唯一键仍是 (run,step_key)。默认 attempt/plan/task 调用上限分别为 24/80/300，consume 还检查 attempt 启动时间。 | 保留分层限额思路，将累计额度挂在稳定 step/task 上，覆盖直接执行、修复和最终汇总。 |
| [scheduler/service.py](../../../src/artorias_server/scheduler/service.py) | 本地单 worker 领取 run；work.requeue 更新原 run 的 step/job，work.pause 停放原计划。现有轮转能释放 worker，但依赖原 run。 | 按 unit 投递持久 job，用执行 run 记录一次实际派工，turn 维度单独聚合。 |
| [tools/analysis/workplan.py](../../../src/artorias_server/tools/analysis/workplan.py)、[location.py](../../../src/artorias_server/tools/analysis/location.py)、[repository.py](../../../src/artorias_server/tools/analysis/repository.py) | analysis 同时参与 initial_units、定位、分组、汇合、结果失效以及批次笔记管理；analysis_executions 以 run_id 为主键。 | 移出通用编排与执行态归属。保留批次、工具回执与笔记查询。 |
| [tasks/reply.py](../../../src/artorias_server/tasks/reply.py)、[sse/timeline.py](../../../src/artorias_server/sse/timeline.py) | 最终回复与 timeline 已有独立代码入口，底层事件仍携带 run。 | 以原 turn 展示一条业务时间线，每次执行 run 可展开追踪。 |

本次为静态代码核对；表中默认值用于说明现状，目标预算由部署策略配置。

## 3. 身份和执行边界

| 对象 | 生命周期及职责 |
|---|---|
| Turn / TaskPlan | 表示一次用户输入及其业务规划。step 拥有稳定 step_id，origin_turn_id 保存归属。自动续跑跳过意图识别和 TaskPlanner。 |
| TaskStep | 一次业务交付，固定任务、workspace、有效需求及其 revision。拥有累计预算、工作状态和最终交付。 |
| WorkUnit | 最小独立调度对象。每个 step 创建一个 root unit，简单路径无需 plan 表记录或额外 LLM 调用。未拆分时 root 直接交付；拆分后 root 等待子单元并负责综合。 |
| WorkPlan | step 可选的、可修订的单元依赖图。初次拆分时创建，后续修订有版本；创建 plan 不改变 step 或 task revision。 |
| Job / Run / Attempt | Job 是持久派工记录。目标设计中每次成功领取创建一个 execution run 和一个 unit attempt，两者一对一。run 用于 worker、模型和工具追踪，attempt 记录此次对 unit 的推进与结算。重派产生新 run/attempt，沿用 step/unit。若实现时共用一张物理表，保留这两种查询语义。 |

首次从现有按请求建 run 的 API 过渡时，将原请求标识保留为 origin/request 关联；客户端以 turn 或 step 订阅整个任务。不要让新的 execution run 隐式创建消息、task plan、workspace 绑定或新 step。

## 4. 何时规划，以及模型要提交什么

| 时机 | 行为 |
|---|---|
| 已知交付，工作量或分解方式不明 | TaskPlanner 只创建 step。root 直接尝试，在普通模型循环内探索。每个 step 无条件增加一次规划调用没有必要。 |
| 初始阶段已知可独立消费的成果 | TaskPlanner 可附 work_proposal，由同一个校验和安装入口接收。建议失败时保留有效的业务 step，允许 root 后续再提。 |
| 探索中发现可独立调度的子问题 | root 在已落盘的工具边界调用 propose_work_plan。运行时校验后结束当前 attempt，将 root 置为等待前驱。已完成探索以引用传给子单元。 |
| 接近单次额度、上下文不足或超时 | runtime 优先查安全恢复点。同一条串行推导继续原 unit。只有拆分有可说明的收益时才建立或修订 plan。 |
| 需要改变用户目标、授权范围、验收或交付 | 进入需求变更/用户确认链路，按新 revision 重规划；工作计划没有修改业务承诺的权限。 |

**建议的规划提示词**

> 结合 step 的交付要求、已确认事实、资源余量和各项工作的依赖选择下一步。如果能在当前单元推进，继续执行。若拆分能缩小上下文、减少重做、支持独立等待或并行满足时限，提出少量子目标。逐个说明预期结果、依赖和结果用途，并说明合并成本。信息不足时先做低成本探索。预算将尽且工作仍串行时，保存已取得的结果和下一动作。分页、记笔记、换 worker 均无需单列为子目标。

runtime 在上下文中提供已用和剩余调用数、请求空间估算、图步和时间余量、累计预算，以及可用并发能力。模型只估算拆分收益。总量未知时允许标记 unknown；硬限额由程序执行。

**提案最小契约**。模型只传局部 key 和语义字段，身份、预算、权限由程序绑定。例如：

```json
{
  "reason": "报价与履约风险依赖不同材料，可分别核实并重试",
  "units": [
    {"key":"price","goal":"核算报价","output":"可比成本和假设","depends_on":[]},
    {"key":"risk","goal":"评估履约风险","output":"主要风险及依据","depends_on":[]}
  ],
  "combine": "按成本和风险给出采购建议"
}
```

安装时按 step_id、expected_plan_version 和操作幂等键，原子校验引用、无环、节点上限、工具授权和共享写资源。默认所有叶子结果均为 root 综合的前置输入。成功后释放可执行 unit。格式错误返回字段级反馈，有限次修复仍失败且执行安全时回到直接路径。运行中修订只替换未执行工作；已完成结果保留版本，输入变化使相应结果和下游派生结果失效；运行中旧版本回报须经过 fencing 校验。

## 5. 派工与恢复协议

```mermaid
flowchart TD
  A["创建 step 与 root unit"] --> B["领取就绪 unit，开始新 run 和 attempt"]
  B --> C{"执行到安全边界"}
  C -->|有拆分收益| D["安装计划，派发就绪子单元"]
  D --> B
  C -->|单次额度将尽| E["提交进度，结束 attempt"]
  E -->|还有累计额度且可安全推进| B
  E -->|总额用完或连续无进展| F["暂停，等待明确决定"]
  F -->|批准续跑且条件满足| B
  C -->|等待外部结果| G["登记依赖，释放 worker"]
  G -->|收到匹配事件| B
  C -->|子单元完成| H["保存结果，唤醒后继"]
  H --> B
  C -->|root 完成| I["幂等交付 step，唤醒依赖 step"]
```

1. **领取**。worker 按 ready_at、公平队列、依赖状态与并发配额领取 job。一个事务内取得 unit 租约、增加 lease_epoch、建立 run/attempt、校验需求版本并预留额度。每一活动 unit 仅有一个有效 owner。独立 unit 可并行，存在写冲突的 unit 用依赖或资源锁串行化。
2. **执行**。加载有效需求、unit 目标、依赖结果、最新进度、已执行动作回执和剩余额度。大结果按引用回读。用户与 workspace 的实际授权每次调用时重新检查。固定 workspace 的可访问性丢失时进入等待。
3. **提交进度**。每个可重放边界保存 progress_seq、已完成事实/结果引用、未决问题、下一动作和输入版本。工具数据由程序落盘，语义判断由模型给出简短摘要。没有新增结果时不增加进度序号。只有模型内尚未输出的推理无法恢复，最多重做最后一个未提交片段。
4. **换段**。调用、图步、请求上下文或时间接近软阈值时预留一次提交空间；突遇硬限制则从最近一次已提交点恢复。在事务内关闭 attempt/run、结算、更新 unit 并插入下一 job 或 wait，提交后释放 worker。新 run 用紧凑上下文；只有需要精确恢复的图中断，才按已持久化的 thread/checkpoint 和关联的工具调用恢复。审批决定必须匹配原请求，仅消费一次。
5. **汇合与交付**。子单元结果用 finish_work_unit 提交，只改 unit；root 在必需前驱都完成后运行，集中消费其结果并调用 finish_step。只有此入口按需求快照完成自评、更新 task progress/summary、推进 step 依赖和触发 review；正常与补交重试走同一校验。交付与业务事件幂等。子单元失败可重试、修订方案或显式报告缺口，禁止将预算结束当作成功交付。
6. **控制与展示**。暂停、取消、追加预算、唤醒均按 step_id/unit_id 与版本处理，操作请求可去重。取消阻止新派工，撤销旧租约，保留已发生的副作用。一个 step 等待时，同 turn 其他就绪 step 仍可运行。最终用户回复按 origin_turn_id 汇合，交付只发一次。

### 预算与故障决策

| 条件 | 程序动作 |
|---|---|
| 单请求放不下 | 按引用裁剪工具正文、加载必要摘要，保留目标、约束与待处理调用；最小可用上下文仍超限则暂停并说明原因。原样重新排队没有收益。 |
| 单次预算/图步耗尽 | 有新进度且剩余工作可重放时换 attempt；短暂失败允许有限退避重试。按 unit 连续无进度次数停放，重启不会清零。 |
| step/task 累计预算用尽 | 进入 paused_budget，展示已完成部分和剩余估计。显式追加额度或授权部分交付后继续。预留、结算以调用键去重，进程失联的未知成本按预留保守记账。 |
| 外部等待、审批 | 用稳定 dependency_id 登记等待，回调或轮询入持久 inbox；登记和唤醒需处理事件先到、重复到达及取消竞争。等待不占 worker。 |
| 进程失联 | 租约过期后收回，检查回执，再决定续跑或对账。旧 worker 的迟到提交因 epoch 过期被拒绝。 |
| 写文件、发消息、提交外部任务后结果未知 | 调用前保存 intent 和跨 attempt 不变的 operation_key。目标支持幂等键时可重放；有可查外部标识时先对账；两者皆无则进入 needs_reconciliation，由用户核实。数据库事务无法单独保证外部副作用恰好一次。 |

## 6. 持久化与接口

以下为目标逻辑表，沿用既有实体时更改键和约束。各表记录创建/修改时间，状态迁移使用事务与期望版本。

| 表 | 关键字段、约束和查询 |
|---|---|
| task_plans、task_steps、step_dependencies | 入站规划按 origin_turn_id 去重；task_steps 主键 step_id，唯一 (origin_turn_id,step_key)，保存 task_id、workspace_id、requirements_revision、requirements_snapshot、status、root_unit_id。跨 step 的依赖、审批、评审、结果、context 和事件引用稳定 step_id。 |
| work_plans、work_plan_revisions | 每 step 最多一个 plan；每次安装保存 (plan_id,revision)、proposal、原因和幂等键。 |
| work_units、work_unit_edges | unit_id、step_id、可空 plan_id、role、goal、output_spec、input_refs、status、result_ref、progress_seq、lease_epoch、expires_at、no_progress_count；每 step 唯一 root。依赖边两端同 step，组合唯一，事务校验无环。 |
| work_jobs、execution_runs、work_attempts | job 带 unit_id、dispatch_generation、ready_at、status，唯一 (unit_id,dispatch_generation)；索引 (status,ready_at)。attempt 带 unit_id、attempt_no、唯一 run_id、epoch、结束原因和用量。每 unit 至多一活动 attempt。 |
| unit_progress、unit_results | 进度按 (unit_id,seq) 不可变，保存 compact_state、input_versions、next_action、checkpoint_ref；结果保存摘要、产物引用和版本。支持按 unit 查最新有效记录。 |
| work_budgets、usage_entries | scope 可取 step/task，记录限制、预留和已用；attempt 记录局部上限。调用和修复同样计费。共享累计预算须原子预留，取消后只释放未使用的预留。 |
| operation_receipts、work_waits、wake_inbox | 稳定动作键、输入摘要、状态、external_ref、结果引用；等待带 unit、依赖、checkpoint_ref 和所需决定；外部事件按来源和事件 ID 去重。 |
| step_deliveries、events | 每 step/revision 至多一次有效最终交付；同事务写业务结果、任务记忆、持久事件与后续派工。事件含 turn_id、step_id、可选 plan_id/unit_id/run_id/attempt_id。 |

建议应用层入口：install_step、propose_work_plan、claim_unit、commit_progress、yield_attempt、register_wait、resume_unit、finish_work_unit、deliver_step。worker 的写入口统一验证 attempt、epoch、revision；模型可见工具仅提供当下允许的提案、进度摘要或交付能力。调用方身份、数据库键、序号和所有权由程序注入。

## 当前实现

`runs` 保留请求、消息和 SSE 的关联。`execution_steps.id` 标识可持续执行的 TaskStep，`execution_units.id` 标识稳定的 WorkUnit。`unit_dependencies` 保存 DAG 边，`unit_jobs` 保存领取、审批和待提交状态。每次领取创建新的 `execution_runs` 记录。普通步骤创建一个 root，预设或动态提案可创建多个子单元。步骤协调器在登记执行后释放 worker，由独立的单元队列继续。

单进程默认有 4 个协程 worker，可用 `ARTORIAS_RUNTIME_WORKERS` 调整。领取和预算计数通过 SQLite 事务串行更新。依赖都成功的单元可以领取，独立分支可以并行。子单元默认只读，可显式申请 step 范围内的写入或执行工具。同一步骤内，写入或命令单元与其他单元互斥运行。未声明的跨步骤或跨请求文件冲突仍走工作空间的版本检查。

前置单元失败会阻塞依赖链，其余分支仍可执行。root 在全部子单元成功后开启独立汇总线程，带上有界结果预览，并可用 `read_work_unit_result` 分页取全文。最终 `finish_step` 与本步骤交付一并提交，最后一条用户回复与请求完成状态在同一事务中保存。

审批和换段保留 unit 的图线程，恢复时只领取该 unit。每次尝试的调用数与整个 step 的累计调用数分别由 `ARTORIAS_WORK_ATTEMPT_CALLS`、`ARTORIAS_WORK_MODEL_CALLS` 控制。累计额度用完后，用户可在页面追加额度。单次模型请求仍受 `ARTORIAS_REQUEST_MAX_BYTES` 约束，历史工具结果只在该单元内部按需裁剪。

单进程重启可从 unit 检查点继续，或补提交已持久化的交付。中断时有未核对写入或命令的 unit 进入失败，避免自动重放。跨进程、跨 Pod 部署需要共享队列及检查点、租约和过期领取保护。旧专用分析计划在升级前应结束或由用户重新发起。

## Root 探索后的 WorkPlan 复评

Task Planner 沿用当前提示。运行时只在仍可调用 propose_work_plan 的 root 探索成功后，提示模型复评一次。模型可继续直接执行、提交计划或交付。只有合法提案进入现有调度流程。

### 观察范围和成本

普通 project_inventory 的 counts_scope 为 page。max_depth 默认 12，可取 1 到 32，include、exclude、隐藏项和分页均限制覆盖。即使最后一页完成，也只完成声明范围的遍历。project_list 枚举直接子项；本地实现返回路径和类型。目录条目不能换算成后代文件数。空缺的大小记为未知。

inventory 已逐文件取得 size_bytes。在原有遍历中累加本页普通文件数及已知大小，另列可读文本候选的字节数、类型未知的数量。文本候选可按受支持的扩展名粗筛，正文读取成功后可修正分类。size_buckets、samples 和 largest 不足以重建精确总量。list 只贡献已有元数据。评估不额外递归、打开正文或逐项请求文件属性。

同一 workspace、根路径、深度与过滤条件组成观察范围。仅累加同一条续扫链中确认不同的页，重复请求去重；重启扫描或参数变化时重新计量。list 与 inventory 覆盖可能相交，无法去重时分别使用各自的下界。扫描中提示“当前范围已观察到至少 N 个文件，其中已知文本候选共 B 字节”，同时标明深度、截断和未知项。磁盘字节仅衡量潜在输入量，实际进入模型的内容还取决于定向搜索、读取范围和编码。

### 提醒条件与调用位置

首版可试用以下规则，阈值通过回放校准：

- 在同一范围内成功读取首批正文后，已观察文件数达到 30，或已知文本候选字节累计达到大小阈值。首版大小阈值从 ARTORIAS_REQUEST_MAX_BYTES 的两倍起试；这个比值仅表示通读可能有压力。两项可以独立命中，也允许只知道文件数。
- 即使元数据不全，连续三个模型工具轮次成功读取了新的范围，最后一次仍明确有下一页，也可触发。并行批读算一轮，失败或重读同页不推进。
- 提示只报告已观察事实，并引导模型结合目标判断是否存在值得独立调度的产物。例如单个大日志可直接搜索，而多个模块的独立核验可提案并行。

Execution 收集工具结果元数据，在下一次 awrap_model_call 成功预留调用预算后评估。仅向该请求已有的 system prompt 追加一条提示。用 unit_plan_review_state 按稳定 unit_id 保存当前 scope、扫描链及页位置、计数和字节下界、连续读取轮数、各来源已读范围的终点、领取提示的时间及原因。更新轮次时去重，条件更新领取提示，同一 unit 跨 attempt 最多领取一次。进程在领取后宕机允许漏掉软提示，任务照常恢复。

### 验收

覆盖浅层目录只见子目录、截断后续扫、重复页、改变深度或过滤条件、list 无大小、少量大文本、单个大二进制、连续三轮有效分页、换 attempt 和汇总阶段。验证候选范围表述准确，且允许模型在命中阈值后直接交付。用相同仓库分别回放定点查找和跨模块核验，比较交付质量、重复读取字节、调用数及耗时。

### 子单元交付接口

子单元通过 `finish_work_unit` 提交实际产出。最小参数为 `{"result":"预计成本 120 元"}`，`result` 去除首尾空白后须为 1 到 16000 字符。正文应可独立使用，并在开头给出关键结论和缺口。参数校验失败时返回具体错误和补交提示，成功保存交付后结束图执行。

| 字段 | 语义 |
|---|---|
| `outcome` | 默认 `completed`。有可用结果但交付不完整时用 `partial`，缺少继续条件时用 `blocked`。 |
| `evidence` | 可选引用列表。每条必填 `ref`，`kind` 默认 `other`，支持 file、tool_result、execution、artifact、change、message、external 和 other。`note` 可说明用途。 |
| `covered`、`not_covered` | 实际完成的范围，以及影响交付的未覆盖范围。 |
| `assumptions`、`blockers` | 影响结论的前提和阻碍继续的原因。`partial` 或 `blocked` 时建议写明原因。 |

交付成功后的调度状态为 `done`。下游与 root 继续领取，读取交付预览中的 `outcome` 与正文，并判断哪些结论可以复用。运行故障仍遵循调度器的失败传播。交付明细和正文在同一事务中保存，`read_work_unit_result(key, offset=0)` 返回首段正文、outcome 及已保存的交付明细，兼容旧记录中的 references 和 limitations。
