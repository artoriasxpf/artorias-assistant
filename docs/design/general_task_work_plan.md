# 通用 Task Work Plan 与跨 Run 执行设计

状态为待实现。代码基线为 master 的 `25f68dcd6b913a060febcf95c896f48965ceaca6`。本文定义通用执行模型，并取代旧 [Task Work Plan 设计](task_workplan.md) 中以只读分析驱动调度的目标架构。旧文档保留其历史实现说明。

## 1. 要解决的两件事

一个业务 step 可以连续用完多次执行额度，仍交付同一份结果。实现这一点需要稳定的 step 身份、持久进度和可重派的执行尝试。另一个独立需求是把复杂目标拆成多个可单独调度和汇合的子问题。这才需要显式 work plan。**先让没有 plan 的 step 跨 run 续跑，再接入按需规划。**

例如，“根据历次谈判逐项推导最终报价”可能很长，每项依赖上一项。它适合一个执行单元、多次尝试。“比较三家供应商并给出采购建议”可以在同一 step 内分别评估三家，再综合。两种情况享有相同的预算保护和恢复保证。

## 2. master 代码现状

| 入口 | 实际行为 | 改造落点 |
|---|---|---|
| [task_schema.sql](../../src/artorias_server/storage/task_schema.sql)、[tasks/executor.py](../../src/artorias_server/tasks/executor.py) | task_plan 按 run 保存，task_steps 主键为 (run,key)。执行器按 run 重载原 plan、遍历 step，按 applied_revision 检查要求，图线程以 run:key 起始，交付后再汇总回复。 | 将首次意图规划和已创建 step 的派工分开。保留原始 turn、revision 与回复聚合关系。 |
| [runtime/service.py](../../src/artorias_server/runtime/service.py) | 新 work plan 入口位于 analysis_plan 分支，默认只对符合条件的只读 step 开启。单元类型决定工具和上下文。部分额度、超时、请求过大异常依据 analyses.revision 是否推进选择重排或暂停，无 plan 时该分支重新抛错。 | 通用 attempt 执行器统一处理进度、预算和结果；领域工具提供自身回执。 |
| [work/schema.sql](../../src/artorias_server/work/schema.sql)、[work/repository.py](../../src/artorias_server/work/repository.py)、[work/budget.py](../../src/artorias_server/work/budget.py) | 已有 unit 依赖选择、活动 attempt 唯一索引和模型调用预留。plan 唯一键仍是 (run,step_key)。默认 attempt/plan/task 调用上限分别为 24/80/300，consume 还检查 attempt 启动时间。 | 保留分层限额思路，将累计额度挂在稳定 step/task 上，覆盖直接执行、修复和最终汇总。 |
| [scheduler/service.py](../../src/artorias_server/scheduler/service.py) | 本地单 worker 领取 run；work.requeue 更新原 run 的 step/job，work.pause 停放原计划。现有轮转能释放 worker，但依赖原 run。 | 按 unit 投递持久 job，用执行 run 记录一次实际派工，turn 维度单独聚合。 |
| [tools/analysis/workplan.py](../../src/artorias_server/tools/analysis/workplan.py)、[location.py](../../src/artorias_server/tools/analysis/location.py)、[repository.py](../../src/artorias_server/tools/analysis/repository.py) | analysis 同时参与 initial_units、定位、分组、汇合、结果失效以及批次笔记管理；analysis_executions 以 run_id 为主键。 | 移出通用编排与执行态归属。保留批次、工具回执与笔记查询。 |
| [tasks/reply.py](../../src/artorias_server/tasks/reply.py)、[sse/timeline.py](../../src/artorias_server/sse/timeline.py) | 最终回复与 timeline 已有独立代码入口，底层事件仍携带 run。 | 以原 turn 展示一条业务时间线，每次执行 run 可展开追踪。 |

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

## 7. Analysis 收敛为批次结果存储

通用执行、续跑和单元完成均可在 analysis 完全关闭时工作。一个 unit 有零到多个 batch，一个 batch 可在创建它的 attempt 结束后补交笔记。batch 不获得调度权，不决定下一 unit、预算或 step 完成。

| 能力 | 工程契约 |
|---|---|
| 批次和客观回执 | analysis_batches 绑定 step_id、unit_id、逻辑 batch_key、状态；analysis_receipts 保存 batch_id、operation_key、来源/版本/范围、结果引用、摘要校验值和工具状态。批次及回执按逻辑键去重。实际读取、调用或产出由原工具完成。 |
| 记录语义结果 | record_batch_note 接受 summary，可附 findings、open_questions；runtime 绑定当前批次和 receipt。多个待记批次时由运行上下文提供不透明短句柄供选择。单批可用唯一活动批次自动绑定。回执已保存但语义结果尚缺时，恢复同一批次并仅补笔记。 |
| 查询 | read_batch_notes 支持 step、unit 或批次过滤、有界分页、按需取回执；服务端限制当前 session/workspace 的可见范围。综合时先取前驱 unit 结果，必要时查笔记。工具成功和模型已形成判断分别记录。 |

工作进度可以引用 batch/note，也可以引用报价表、已确认决定、外部 job 或其他成果。旧 analysis 的 run 占用、续跑计数、计划扩展、定位与分组策略从存储能力中移出。按领域确有需要的定位与读取保留在领域工具；已有来源范围与覆盖信息可作为回执元数据保留。已有笔记可保留只读访问。新的通用调度器不得导入 analysis 策略或查询其 revision。

## 8. 改造计划和验收

| 阶段 | 代码改动 | 合入条件 |
|---|---|---|
| 1. 稳定身份和通用续跑 | 改 storage/task_schema.sql、storage/sqlite.py、tasks/repository.py、tasks/executor.py 和 workspace 绑定。拆开入站规划与领取执行。work/ 新增通用进度、租约、预算和持久派工入口；scheduler/service.py 按 unit 派工。 | 关闭 analysis，一个无 plan 的 step 连续在两个预算边界换段，以三个不同 run 完成，同一 step、同一 workspace，规划一次、交付一次。 |
| 2. 可选规划与 DAG | 改 tasks/models.py、tasks/planner.py，work/ 新增提案校验和计划修订；runtime/service.py 提供执行中的规划入口，tasks/context.py 分别构建直接、子单元和综合上下文。 | 初始提案和探索后提案走同一入口。无环校验、重复提案、旧版本回报、单 worker 串行和多 worker 独立节点并行均有测试。 |
| 3. 恢复与业务一致性 | 将 runtime/checkpoints.py、工具执行、审批、task review、预算结算接入稳定 ID 和回执。补齐等待、对账及取消协议。更新 API、SSE timeline 和 Web 恢复/追加额度入口。 | 杀死 worker、重复回调、审批早到、外部副作用已执行但未应答、两个 worker 争抢、用户取消与迟到交付等故障注入通过。 |
| 4. Analysis 边界切换 | 修改 tools/analysis/repository.py、service.py；从 runtime/scheduler 移除 analysis 特有派工和续跑分支。替换 tools/analysis/workplan.py 对通用路径的挂接。 | 有笔记和零笔记的 unit 均可完成；跨 attempt 查回执并补记，无重复副作用；其他任务的批次无法越权读取。 |
| 5. 整体切换 | 更新 task_workplan.md、analysis_memory.md 的状态说明和运维指标。存量 (run,key) 建立稳定 ID 映射；部署切换前停接旧任务，将在途任务排空或停在已确认边界后导入。 | 运行态外键无悬挂；老 turn 时间线可回查；新 turn 含多个 step 时单个暂停不妨碍其他就绪 step；重复恢复无法重复生成最终回复。 |

回归套件以 tests/test_tasks.py、tests/test_work_plans.py、tests/test_analysis_memory.py、tests/test_timeline.py 为基础，新增独立的跨 run 恢复与副作用故障测试。上线观测 attempt 结束原因、换段次数、连续无进度次数、恢复后重做量、重复动作拦截量、等待时长及每次交付的总调用量。

**端到端验收场景。** 同一采购建议 step 先探索并保存三份材料引用，按实际发现生成两个独立 unit；其中一个超出单次额度并换 worker，另一个等待报价确认。先后恢复后由 root 综合交付。断言用户只看到一次最终交付，task 的需求版本与初始一致，每个执行 run 独立可追踪，所有用量累计可核对。随后以串行谈判报价任务重复额度耗尽测试，断言全程零 plan 也能正确续跑。两例同时通过，才说明规划和资源续跑已经真正解耦。

### 当前实现映射（本次改动）

普通业务 step 通过 execution_steps 获得稳定 ID，origin_run 保留原用户请求与时间线。execution_units 包含 root 和子单元，execution_plans 只在安装提案时写入。每次派工生成 execution_runs 行，作为本次执行 run/attempt；原 runs 行继续聚合请求。运行中的 propose_work_plan 与初始 work_proposal 共用安装函数。直接执行的换段在模型调用前停下，下一派工用相同 unit 的 SQLite 图 checkpoint 继续；综合阶段使用单独线程。单次和 step 累计模型调用上限分别使用 ARTORIAS_WORK_ATTEMPT_CALLS 和 ARTORIAS_WORK_MODEL_CALLS。累计额度用完后，可通过 GET /api/sessions/{sid}/execution-steps/paused 获取版本，再通过 POST /api/sessions/{sid}/execution-steps/{step_id}/resume 提交 generation、request_key、additional_calls。

当前调度仍采用本地单 worker，DAG 中多个就绪单元依次领取。保留原 analysis 执行链。当前通用路径的恢复边界是模型调用额度，后续还需要多 worker 租约、按 token 和时间结算、通用副作用对账、在途 plan 修订以及 analysis 存储能力切换。
