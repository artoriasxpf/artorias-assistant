# Task 如何从用户意图变成可追溯的交付

实现基线为 2026-12-06 的项目工作区。本文以实际入口、数据库写入和调度条件为准。贯穿示例是用户要求“预检目录，确认清单后再清理，另外写一份使用指南”。这个例子能把业务目标、运行步骤、操作权限和用户验收放在同一条时间线上观察。

## 一次请求中有哪些身份

| 对象 | 身份与生命周期 | 承担的职责 |
| --- | --- | --- |
| Session | 会话 ID，跨多轮输入 | 限定聊天记录、候选 Task、用户审核及模型选择的范围 |
| Turn / Run | 一次提交生成 turn ID 和 run ID，持久化在 runs | turn 标识交互回合，run 汇集本次输入、消息、事件和最终回复。一次 run 可多次入队和被领取 |
| Task Plan | task_plans.run，每个 run 一份 | 决定直接聊天、澄清或执行业务任务。模型输出按 Task 分组，持久化为带分组的步骤列表 |
| Task | tasks.id，属于一个 Session | 跨回合维护一个可独立交付的目标、长期约束、验收标准、工作空间和进度。示例中清理和写指南各是一项 Task |
| TaskStep | task_steps 的主键为 (run,key)，task 指向 Task | 在本轮承担一个有范围的交付。预检和清理共享 Task，各有工具范围和结束条件。另一回合可继续该 Task，生成新的 Step |
| WorkPlan / WorkUnit | execution_steps 对应一个业务 Step；execution_plans 保存可选拆分；execution_units.id 在重试间稳定 | 把一个 Step 内部的工作分给 root 和子单元。单元依赖使用本工作计划内的键。业务验收发生在 root 提交 Step 时 |
| Attempt / 工具调用 | execution_runs.id 标识一次单元领取；call_id 关联一次工具调用与结果 | 同一单元可能多次请求模型、调用工具、让出执行或重新领取。脚本和命令的 execution_id 另指实际执行回执 |
| 交付 / 验收 / 操作授权 | 交付属于 Step；验收绑定标准版本与证据版本；授权绑定相关操作与范围 | 交付记录“交出了什么”，验收记录“是否满足要求”，操作授权决定“当前是否可以执行”。用户认可清单后，写入工具仍会检查权限 |

## 从用户输入得到可执行计划

```mermaid
flowchart TD
  A[提交消息并绑定当前工作空间] --> B[召回同会话候选 Task 和最近执行事实]
  B --> C{规划器输出 GroupedPlan}
  C -->|chat| D[普通 agent 回复]
  C -->|clarify| E[返回澄清问题]
  C -->|tasks| F[每个业务目标一组 steps]
  F --> G[校验任务关系 步骤依赖 验收引用]
  G -->|可修正错误| H[带错误和原请求重新规划一次]
  H --> G
  G -->|再次失败| X[记录规划失败并结束 run]
  G -->|通过| I[事务内安装 Task Step 和审核依赖]
```

1. **识别意图。** 规划器接收本次输入、会话最近六条其他 run 的消息及候选任务。使用当前会话模型的结构化正文接口。首次请求和一次纠正都要通过本地校验。可纠正的结构错误和计划安装错误带反馈重试；普通运行异常、部分 provider 错误可直接终止。失败尝试记入 `task_plan_failures`，包含阶段、模型输出摘录和错误详情。
2. **选定业务归属。** `new` 填初始需求并新建 Task；`continue` 延续已有目标；`refine` 对已有 Task 的长期要求作调整；`followup` 用已有 Task 作为来源，为衍生目标新建 Task。后三种引用本轮候选 ID。两个步骤即使可并行，也可以服务同一目标。跨回合的来源关系用 `source_task` 表达。
3. **描述需求与步骤。** Task 的有效需求由 `goal/constraints/criteria` 组成。初始条目按序分配 K1、C1 等 ID。Step 单独保存 `step_spec.goal/constraints/criteria`、适用的 `criterion_refs`、局部验收规则 `local_reviews`、位置意图、工具组，以及可选 `work_proposal`。局部文字条件指导执行，结构化验收规则才能产生对应 assessment。长期补丁支持 add、replace、remove，需引用本次用户输入原文；新增标准的临时别名在安装时解析。规划器按候选绑定 expected_revision，仓库在写事务内复核。
4. **建立依赖。** 全计划合计最多六步，步骤键全 run 唯一。`depends_on` 等待指定步骤完成交付。`wait_for` 还指定生产步骤、用户验收标准及交付角色，默认角色为 response。两种边都限于同一 Task，图必须无环。示例中“预检后删除”可用普通依赖；“等我确认清单后删除”需要挂审核条件。
5. **安装和快照。** 编译器把模型的 `tasks[].steps[]` 转成调度用 `Plan.items`，用 `task_group` 保留归属；调度器按拓扑顺序处理。仓库在同一事务内创建或更新每组 Task、应用一次补丁，逐步保存原始范围、来源消息、基线与有效需求、版本及等待边。安装失败整体回滚；重复安装同一 run 读取已存计划。新任务绑定本次 run 的工作空间，继续已有 Task 时沿用其绑定。

## 部署中的实际调用链

```mermaid
sequenceDiagram
  participant U as 客户端
  participant A as HTTP API
  participant DB as SQLite
  participant S as Scheduler worker
  participant R as TaskRuntime
  participant M as 模型及工具执行器
  U->>A: 提交输入和 request_key
  A->>DB: 同事务写入 run、用户消息、job、绑定和事件
  S->>DB: claim 领取请求 job
  S->>R: execute 并启用 dispatch_work
  R->>DB: 安装或读取计划，选择可运行 Step
  R->>DB: 创建 execution_step 和 root，停放请求 job
  S->>DB: claim 领取 ready unit，创建 attempt
  S->>R: execute_unit 并检查版本和提交记录
  R->>M: 构建上下文，运行 agent loop
  M-->>R: 单元结果、审批请求或 Step 提交
  R->>DB: 核验 attempt 归属，事务内结算并刷新依赖
  S->>DB: 再领取已唤醒的请求 job
  S->>R: 扫描剩余 Step 或汇总已交付结果
  R-->>S: 用户可读的最终回答
  S->>DB: 写 assistant 消息和 run.completed
  U->>A: 按回合和事件序号读取结果
```

**进程布局。** 本地组合入口 `artorias_local_app/bootstrap.py` 装配 FastAPI、Store、TaskRuntime、DeepAgentRuntime、本机设备及托管工作空间适配器。远程入口 `artorias_server/remote_app.py` 通过配置的 runner 路由委派执行。远程 runtime 访问本地目录依赖对应设备连接器和可达的执行端。搜索采用远程模式时，应用还启动索引同步 worker。LLM、文件执行端、搜索服务可以在不同位置；Task 的权威记录和调度状态保存在 runtime 的 SQLite。

**入队与领取。** `POST /api/sessions/{sid}/messages` 经 Store.submit 用同一个事务记录 runs、messages、jobs、run_workspace_bindings 和 message.accepted。同会话内相同 request_key 和输入复用 run，键相同而内容冲突会报错。应用启动时先处理执行服务恢复，Scheduler.loop 执行 Store.recover，再启动协程池。默认四个 worker，由 ARTORIAS_RUNTIME_WORKERS 配置，空闲时约每 150 ms 轮询。Store.claim 在写事务内先尝试领取 unit，再领请求 job；请求队列优先恢复已创建 execution_step 的 run，同会话另有 waiting run 时暂缓领取。这个条件只检查特定状态，不能推导出同一 Session 的所有请求均串行。

**两级调度。** 请求 job 每次选一个可执行 Step，检查 revision，再建立 execution_step 和 root，把 Step 标为 executing、run 标为 work_active、请求 job 标为 parked。worker 独立领取 ready 单元，要求依赖均为 done，并检查同 Step 正运行兄弟单元的互斥标记。带 project_write 或 execution 的子单元按独占规则执行，具备条件的只读子单元可并行。每次领取产生新 attempt，并绑定 unit_jobs。完成、等待或失败都会重新计算下一批就绪单元或唤醒请求 job。测试和定制 runtime 还可走直接执行 Step 的路径；生产组合的常规入口使用单元调度。

**长任务。** 已知拆分时，规划器随 Step 给出 WorkProposal，描述每个单元的 key、goal、output、depends_on、tool_groups 以及最终 combine。否则 root 可先探索，直接交付或调用 propose_work_plan。目录范围及连续阅读等观察可以触发一次规划复评提示，实际拆分仍由模型决定。安装 proposal 后 root 等待各子单元，再承担综合交付。子单元以 finish_work_unit 记录结果、覆盖范围、空缺、证据等；后继先看直接依赖的预览，需要时用 read_work_unit_result 分页取详情。root 用 finish_step。Step 的 allowed_tool_groups 选择工具组，子单元的请求组再与父 Step 范围相交；子单元省略组时默认只读。实际工具访问路径与副作用另受工作空间、授权和执行沙箱限制。

**切片、暂停与重启。** 默认单 attempt 的模型调用预算为 24，Step 的共享预算为 80，由 ARTORIAS_WORK_ATTEMPT_CALLS 和 ARTORIAS_WORK_MODEL_CALLS 控制。切片结束可以重新领取，Step 暂停后可经 execution-steps/{step_id}/resume 接口续跑。提交先随 unit_job 持久化，再结算；过期 attempt 不能代替当前持有者提交。启动恢复时，有未结算提交的单元可复用该提交。已标记开始副作用且无提交的中断单元走失败路径，提示核对实际产物；其余可恢复单元重新就绪。该算法假定旧调度进程已退出。

## 什么算交付，什么算验收

```mermaid
flowchart TD
  A[root 调用 finish_step] --> B[检查参数、证据归属、文件版本和标准覆盖]
  B -->|可修复| C[反馈字段问题并修正]
  C --> B
  B -->|纠正耗尽| F[记录失败，依赖步骤无法放行]
  B -->|有效| D[事务保存结果、评估与 Task 进度]
  D --> E{生产者交付状态和验收条件}
  E -->|普通依赖且 outcome 为 completed| N[后继可调度]
  E -->|需要用户确认| Q[创建绑定版本的 review request]
  Q -->|接受| Y[追加 met 评估，满足匹配等待边]
  Y --> N
  Q -->|要求修改| X[记录反馈和 blocker，等待边 needs_replan]
```

| 提交内容 | 程序如何解释与验证 |
| --- | --- |
| step_outcome、final_text、delivery_summary | outcome 允许 completed、partial、blocked、failed；每种都要求非空正文。摘要可选。提交协议合法即可记录一次交付，普通依赖只把 completed 加入已满足集合 |
| deliveries | 为交付文件指定唯一角色和真实 ID；response 保留给回复正文。可引用已提交且有 after_hash 的工作区变更，或成功执行后已发布的写入产物。删除没有可校验的后像文件。程序读取被引用的 blob 或产物复核 SHA-256 |
| milestones、blocker_changes | 用正文说明进展或阻塞，用 evidence_refs 引用 response、可用文件证据或本步骤已结束的执行回执。回执含成功、失败或超时状态，对“执行过”的证明与“已成功”的判断要结合状态 |
| criterion_claims | 当前标准与局部规则共同给出 required_ids、allowed_ids。显式 criterion_refs 选择本步范围；省略时使用 Task 必选标准，并纳入局部必选项。检查漏填、重复、越界，以及用户评审指向的产物是否已申报 |
| 服务端结果 | task_steps.result 存完整正文，result_json 固化提交字段、正文哈希、已验证证据、初次评估 ID 和合并状态。相同结果重放幂等，不同内容重放报冲突。有效 revision 和当前 attempt 归属在结算时再次检查 |

工作区变更按 session、run、task、step 及 committed 状态过滤；旧记录缺少 step_key 时仅允许该 run 的 Task 唯一对应一步。脚本和命令回执按 session、run、task 和 task_step_id 查询。向模型提供 finish_step 时，运行时会附上可用引用；最后仍以服务端校验为准。finish_step、finish_work_unit、propose_work_plan 等严格工具的参数修复与 Task Planner 的整份计划重试分别发生在不同调用点。

**审核与权限审批。** assess 对每项 claim 建立初始 pending verdict，记录模型 claim 和理由。user 规则且模型认为 met 时，生成 review.requested，可审核正文或已声明文件。用户提交 decision_key、criterion_version 和 evidence_version。接受会追加 met 评估，更新匹配的等待边；要求修改会追加 unmet 评估并建立 blocker。永久规则的版本变化或评估被替代可使旧门槛失效。审核决策与唤醒在事务中协调，避免决定恰好发生在 park 前后被漏掉。权限审批通过 run decision 路径恢复被暂停的工具执行，业务验收通过 session reviews 路径处理。

**状态分开读取。** Step 的 pending、executing、delivered、failed、interrupted、needs_replan 描述调度与提交；直接执行路径还处理 waiting。Task 的 refresh 按优先级看 blockers、待审请求、最近关联 run 的未交付步骤和标准评估，推导 blocked、needs_review、open 或 done。必选标准全部有 met 判定可进入 done；只有模型自评满足时仍可能是 needs_review。Run 则跟踪 queued、running、work_active、work_waiting、waiting、awaiting_review 和终态。即使 Run 已产出最终答复，Task 仍可等待验收。多步交付或正文含需要改写的内部标准编号时，可以额外请求模型生成最终答复；回退路径优先展示末端交付、保留未解决项。

## 跨回合记忆如何形成

| 权威数据 | 写入或派生规则 | 下一回合用途 |
| --- | --- | --- |
| tasks.goal、constraints、criteria、revision、source_task | 只在安装新目标或有效永久补丁时创建或更新。Step 保存 base_revision、applied_revision、baseline_requirements、effective_requirements | 确认当时执行的要求，区分继续、修订和衍生目标 |
| tasks.progress | last_delivery 存最后合并交付的索引、outcome 和摘要，优先用模型给出的 delivery_summary，缺省取正文前 240 字符。milestones 按 key 替换、保留最近 30 项；blockers 按 ID 开关；deliverables 按 role 替换；assessment_heads 指向当前版本评估 | 供下一步理解已完成的工作、未解决问题和可引用交付 |
| tasks.summary | refresh 用目标、状态、最近交付摘要、阻塞、最近里程碑与交付、验收及约束拼成至多 1000 字符。输入指纹和搜索指纹控制更新 | 轻量候选预览与索引正文 |
| task_steps.result / result_json | 完整交付可分页读取。已有行序更新的已交付步骤时，旧步的迟到交付可以标为 historical_only，避免覆盖较新的进展 | 找回用户要加工、保存、核对的原始成果 |
| context_snapshots | 按 (run,key) 保存首次构造的业务上下文，再次执行复用。模型消息压缩、单元结果和图检查点另有各自生命周期 | 复盘执行模型当时可见的业务信息 |

### 先召回候选，再装配执行上下文

```mermaid
flowchart LR
  T[Task 权威数据] --> P[投影 goal、规则文本、summary]
  P --> I[嵌入式索引或 outbox 同步到搜索服务]
  I --> K[同会话关键词命中]
  U[输入及会话] --> E[显式 ID、未完成候选、最近任务]
  E --> H[按优先级去重，回业务库补全]
  K --> H
  H --> A[追加最近一次未完整交付的执行事实]
  A --> L[模型选择或新建 Task]
  L --> S[Step 快照、直接依赖、来源交付及历史]
  S --> M[执行模型，必要时按引用分页取正文]
```

**索引。** TaskSearch 把 goal 作为标题，约束与验收文字作为关键词字段，summary 作为正文。搜索域按集合 tasks 和 session 隔离。默认 remote 模式由业务事务记录 outbox，后台同步到搜索服务；embedded 模式在本地事务内维护索引。初始化会检查索引及投影版本，必要时分批从 tasks 重建，也可运行 scripts/rebuild_task_search.py。搜索引擎使用规范化、jieba 分词和 SQLite FTS5，最多取 32 个不同查询词，BM25 对标题、关键词、正文分别赋权 5、2.5、1。远程同步存在可见延迟；IndexUnavailable 时仍可使用本地候选来源。

**规划输入。** 依次合并显式 32 位十六进制 Task ID、最近已安装计划发生失败时其中未交付的 Task、关键词前 10 项、最近更新前 8 项。去重并保留来源标签，最多 20 个，以业务库实时状态补全。候选排序只提供线索，最终关联由模型判断。每个候选检查当前 run 之前最近一次涉及它的计划；相关步骤若未全部 completed 交付，提供 previous_attempt，包含 run 状态、各步状态与目标、依赖、审核门槛、可查到的失败原因。历史平铺计划可能跨 Task 连依赖，读取时补齐相连步骤。详细事实共享 16,000 UTF-8 字节预算，超出时退为状态计数。

**执行输入。** ContextBuilder 默认按 24,000 字符预算构造快照。先放有效需求、本步范围、claim_scope、Task 状态与进展、已满足的审核依赖，以及同 run 已交付直接依赖的 500 字符预览和 result_ref。里程碑最多放最近五项。再按预算纳入未完成尝试、直接来源 Task 最近三次交付、本 Task 最近五个历史交付和最近六条来自已完成 run 的用户消息。来源正文与历史结果各条最多预览 4000 字符。task_result_read 根据 run_id 和 step_key 分页核对原文，并检查同会话下的当前 Task、直接来源或明确声明的当轮依赖。多文件阅读的正文覆盖情况还要看单元结果和实际工具记录。

**恢复示例。** 预检执行了读取，但 finish_step 提交的证据无效；删除步骤依赖它，一直 pending。下一轮“重试上次交付”会让规划器看到 failed 的预检和 pending 的删除，可把新 Step 关联到原 Task。用户若要求继续整项工作，规划器可重新建立剩余步骤和审核条件。交付失败的步骤可能已产生副作用，是否重做写入要核对回执和文件状态。历史投影描述最近一次相关尝试，不能当作跨所有 run 的完整待办清单。

## 工程导航和排查顺序

以下路径相对于仓库根目录。排查一次失败时，先用 session 和 run 找到请求，再用 (run,key) 找业务步骤；进入单元执行后，再按 step_id、unit_id、attempt_id 和 call_id 缩小范围。

| 问题 | 代码入口 | 可核对的数据 |
| --- | --- | --- |
| 谁提交、谁领取、何时恢复 | src/artorias_server/api/app.py、storage/sqlite.py、scheduler/service.py；组合入口见上文 | runs、messages、jobs、events、decisions |
| 为什么拆成这些任务、是否修订原目标 | src/artorias_server/tasks 下的 planner.py、models.py、requirements.py、repository.py | task_plans.plan、task_plan_failures、tasks、task_steps.scope 与版本快照 |
| 为什么能用这些工具或访问这个目录 | tasks/executor.py 的 _scope、tools/policy.py、runtime/service.py、workspace/catalog.py、workspace/routing.py（均在 src/artorias_server 下） | task_workspaces、run_workspace_bindings、步骤位置意图、授权及工具事件 |
| 为什么等待、哪个单元在跑 | src/artorias_server/work 下的 repository.py、general.py、plan_review.py、progress.py、schema.sql | execution_steps、execution_plans、execution_units、unit_dependencies、execution_runs、execution_limits、unit_jobs、unit_result_details、unit_submission_repair、unit_plan_review_state |
| 模型交付了什么、服务端认可什么 | src/artorias_server/tools/schemas/step.py、runtime/evidence.py、tasks/verification.py、tasks/memory.py、tasks/reviews.py | result_json、resource_changes、workspace_operations、python_executions、task_criterion_assessments、task_step_waits、task_review_requests |
| 下轮看见什么、为何召回或漏召回 | src/artorias_server/tasks 下的 attempts.py、context.py、results.py；integrations/search/tasks、integrations/search/worker.py；services/memory/src/artorias_memory_service/engine | context_snapshots、tasks.progress/summary、候选来源、投影版本、同步记录 |
| 用户看到哪一层结果 | src/artorias_server/tasks/reply.py、scheduler/service.py、api/app.py 的 timeline、events、reviews 路由 | task.delivered、review.requested/resolved、work.unit.failed、run.failed、assistant 最终消息 |

任务业务表定义集中在 [task_schema.sql](../../../src/artorias_server/storage/task_schema.sql)。单元表定义见 [work/schema.sql](../../../src/artorias_server/work/schema.sql)。流程回归入口包括 [计划与跨回合恢复测试](../../../tests/test_plan_validation.py)、[需求版本测试](../../../tests/test_task_revisions.py)、[记忆与用户审核测试](../../../tests/test_task_memory.py)、[通用单元执行测试](../../../tests/test_general_execution.py) 和 [搜索测试](../../../tests/test_task_search.py)。

## 历史文档的适用范围与下一步演进

| 历史材料 | 当前实现的落点 |
| --- | --- |
| [v0.6 Task 设计](task_design.md) | 仍可了解长期目标的来由。当前模型接口已按 Task 分组，调度分为请求 job 和单元 attempt；全文索引与远程同步已经落地 |
| [交付总结方案](task_delivery_summary.md)、[记忆设计](task_memory.md) | 业务摘要在 Step 交付时合并，Task.summary 由程序派生。实际流程没有在每个 run 结束后强制调用一次专用记忆总结模型 |
| [关键词召回](task_keyword_recall.md) | 搜索投影继续适用。当前候选另外考虑失败计划中的未交付 Task；关联后还会投影执行历史 |
| [TaskStep 与 WorkPlan](task_workplan.md)、[通用 WorkPlan](general_task_work_plan.md) | 以 execution_* / unit_* 表和 root/子单元调度为准。文件分析使用工作区工具和通用单元，无需为每个分析任务建立专用业务 Task 类型 |
| [分组与失败恢复](task_plan_groups_and_recovery.md) | 解释本次分组协议、旧数据处理和最近执行事实的选择依据，可用于细查跨回合重试案例 |

| 演进方向 | 当前边界 | 建议优先验证的改进 |
| --- | --- | --- |
| 交付失败后的定向重试 | 新回合依赖模型重规划；无效提交没有成为可审核的正式交付。最近一次尝试可能遮住更早未完成项 | 保存可引用的失败草稿与字段级问题，区分重试提交和重做业务操作，并测量重复副作用 |
| 自评与最终验收 | self claim 可声称 met，初始 verdict 仍 pending；没有用户审核规则的任务也可能停在 needs_review | 明确自评足够的业务场景及状态出口，保持人工验收和操作授权各自独立 |
| 历史召回的精度与成本 | recent、关键词、显式 ID 和失败补充是有界候选。候选逐项查最近尝试；预算耗尽后只提供计数。没有向量召回 | 用真实“继续/重试/换目标”样本评估命中率、错绑率、规划延迟和输入字节，再决定批量查询或混合检索 |
| 根计划与模型选择 | 目录观察可提示复评，最终能否提出合适的分组和终止条件取决于模型；全计划六步上限跨所有 Task 共享 | 用交付覆盖率、重复读取与单元调用量评估分解效果，区分业务 Step 数与内部单元数 |
| 分布式调度 | 并发池、SQLite 事务和重启恢复适合单调度进程；远程 runner 或独立搜索服务不会提供跨调度进程的所有权协议 | 多实例部署前引入可续租的 attempt、过期接管和副作用对账，用故障注入验证重复领取及恢复 |
