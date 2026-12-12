# Artorias Assistant 记忆架构与实施方案

**修订 2.0 · 2026-12-09**　基于远端 master 的 `44f461212c8409596a591fcc083b31fe7c9cdf13`。下文“现有”指该提交的代码，“新增”指待实现契约。面向本机部署和云端多实例，共用领域规则。本文完成静态源码核对，性能参数为试运行配置。

## 部署决策与本分支改造

部署名为 Memory Service，代码位于 `services/memory`，启动命令为 `artorias-memory`。同一服务提供 Task 索引搜索以及记忆生成、查询和搜索。Memory 关键词搜索限定为当前 Session 的摘要与该用户的生效偏好。摘要 Worker 暂时通过 Runtime 推理接口调用模型，后续将模型供应商适配与凭证配置迁入 Memory Service。

本节定义当前部署边界。后文的 P2–P4 继续描述分阶段能力。短期统一由 Memory 服务的生命周期运行摘要 Worker，后续归纳 Worker 可以沿用同一部署。

| 所属服务 | 负责的工作 | 本地 All-in-One | 云端 |
|---|---|---|---|
| Runtime | 业务事务、在线会话、Outbox relay、归属校验与来源读取 | API、SSE 和 Runtime 同进程，使用业务 SQLite | 业务 PostgreSQL database 与业务角色 |
| Memory | Task Search、记忆 API、摘要待办领取、重试、版本与游标 | 独立托管进程，Memory API 与 Worker 同进程，使用独立 Memory SQLite | API 与 Worker 可同部署，使用独立 Memory PostgreSQL database 与角色。需要分别扩缩容时再拆进程 |
| 模型推理适配 | 根据已授权的 Session 调用已配置供应商 | Runtime 提供带认证的专用摘要推理接口 | 复用 Runtime 持有的模型设置与凭证，摘要请求使用独立并发限额。后续可迁移到专用模型网关 |

```mermaid
sequenceDiagram
    participant R as Runtime
    participant B as 业务库
    participant M as Memory API
    participant W as 摘要 Worker
    participant D as Memory 库
    R->>B: 回复与 Outbox 同事务提交
    R->>M: 提交后投递事件
    M->>D: 去重并持久化待办
    W->>D: 领取带租约的待办
    W->>R: 按归属和 ordinal 读取已提交来源
    W->>R: 请求固定摘要推理
    W->>D: 校验来源并提交摘要和游标
    R->>M: 在线读取已保存的记忆
```

在线摘要读取直接查 Memory 库。来源接口直接查业务库。来源回查和推理只发生在后台任务中，服务就绪探针可独立通过。Runtime 在 Memory 读取不可用时继续使用已有业务上下文。Memory 即使暂时不能回查 Runtime，也能提供已保存的摘要和偏好。用户显式记住、纠正、忘记时，Runtime 等 Memory 确认提交后再回复成功。

### 本分支改造点

1. **Runtime 退回生产者角色。** 保留业务 Outbox relay、Planner 与 Chat 的读取和显式偏好入口。把摘要领取循环、合并和持久化移到 Memory 进程。
2. **建立反向来源接口。** 使用专用服务令牌，按业务库身份、用户、会话和连续交互序号限定读取。只读取已完成配对，限制每批范围和正文大小。推理接口只接受该范围与历史摘要，模型凭证由 Runtime 保管。
3. **部署与配置。** 本地启动器把 Runtime 回访地址和令牌传给托管子进程。Cloud Compose 在 Search/Memory 中启动 Worker，Runtime 副本只运行自己的调度与 Outbox。生产云端为 Memory 配置单独的 PostgreSQL database 和角色，可共用 PostgreSQL 集群。
4. **保留已有数据的升级路径。** 复用业务来源 ID、现有 Outbox、Memory 待办、摘要和偏好表。先升级 Runtime 以提供来源接口，再启用新版 Memory Worker。升级短窗口内旧租约会自然过期。已有摘要可继续读，待办按游标接续。
5. **验收。** 检查跨用户、跨会话和错误令牌的拒绝，验证 Runtime 尚未就绪时 Memory 的读取与后台重试，并核对既有 Task Search 和新会话摘要的 SQLite、PostgreSQL 行为。

## 1. 设计决策与现状评估

### 主题化会话摘要

摘要正文使用 `schema_version=2`，存储在 `memory_session_summaries.body`。每个主题有稳定的 ID、标题、概述和来源消息。提案、决定、约束和待解决问题归属到具体主题，每项保存状态和证据。明确适用于整段会话的约束单独保存。

Worker 继续按交互游标分批读取。一次推理接收新回合与按相关度筛出的旧主题，只返回变化。程序分配新 ID，拒绝未知或重复 ID，并检查每次变更至少引用本批一条消息。未更新的主题和条目维持原样。合并成功后，Memory 在同一事务提交摘要版本和覆盖游标。Plan 和普通聊天共同读取与当前输入相关的摘要视图，再接上覆盖游标之后的原文。上下文预算按完整条目选择，存储中的其他主题仍可查询。

旧版摘要可读取。升级后用 [回填与重建脚本](../../../scripts/backfill_session_memory.md) 为相应会话提交重建事件。Memory 删除旧摘要并重置任务租约，从第 1 轮生成新版，历史消息和既有交互编号沿用原记录。

保留五层记忆、两条链路、三个消费入口、四种作用域。**第一项工程改动应落在 Runtime 与 Search 的边界**。Runtime 已经能恢复执行、生成任务摘要、按依赖读取交付。Memory Service 需要解决的是另一组问题：跨轮次总结、跨任务找经验、跨会话记住事实，以及按执行权限和目标选出值得放入模型上下文的少量内容。

| 原方案中的假设 | master 实现 | 本次修订 |
|---|---|---|
| 工作记忆需要另建执行事件和运行快照 | 已有 `events`、图 checkpoint、`context_snapshots`、`context_compactions`、Unit 结果和待处理提交 | 沿用其不同粒度，只补充实际注入的长期记忆引用 |
| Controller 判意图，执行型请求再进 Job，Chat 绕过 Job | 提交时建 Run/Job；`TaskRuntime.execute` 首次调用 Planner，随后分 clarify/chat/任务；已有 Plan 的 Run 直接加载 | 在真实分支处消费；恢复时不会为召回记忆重新规划 |
| 会话按 message.seq 增量总结 | `messages` 有 id/session/run/role/content，没有该序号；`events.seq` 属于事件流 | 新增按会话分配的已完成交互游标，避免乱序完成和双副本跳过消息 |
| 所有已完成 Task 都是经验证的经历 | `deliver_result` 已区分 submission、evidence、verdict、用户审核和过期交付；完成 Step 可让 Task 进入 needs_review | 保留证据等级和来源版本；以可复用片段为情景单位 |
| 给每个执行图注入同一会话摘要 | master 已隔离同一请求的多个 Step；独立 Unit 有自己的目标、依赖和线程 | 完整摘要仅给规划和普通聊天。执行侧必须先裁出本 Step/Unit 可见的材料 |
| 服务内直接读业务库，所有索引事件走同一队列 | 现有 Search 接收有序索引投影；一个 collection 有一个消费游标，snapshot 可重建整个集合 | 保留 Task 投影协议；新增异步提炼事件通道和受控来源读取端口 |

### 两条链路与三个入口

同步读取链路有三个入口：**固定注入**少量已确认偏好或会话摘要，**执行前检索**与当前子目标相关的经历、事实和策略，**Agent 主动检索**执行中才出现的问题。长期写入主要异步；用户明确要求记住、更正、忘记时同步确认权威记录，索引仍可异步。

```mermaid
flowchart TD
    Submit["用户消息与 Run"] --> Plan["Planner / Chat"]
    Plan --> Unit["Step 或 Unit 首次执行"]
    Unit --> Loop["Agent Loop"]
    Plan --> Fixed["固定注入"]
    Unit --> Recall["执行前检索"]
    Loop --> Tool["主动检索工具"]
    Fixed --> Reader["Memory 读取与授权过滤"]
    Recall --> Reader
    Tool --> Reader
    Loop --> Commit["业务提交与 Outbox"]
    Commit --> Inbox["Memory 收件箱"]
    Inbox --> Extract["提取、核对来源、归纳"]
    Extract --> Records["记忆实体与检索投影"]
    Reader --> Records
```

## 2. 五种类型如何落到实体

| 类型 | 回答的问题 | 权威实体、字段与来源 | 何时形成 |
|---|---|---|---|
| 工作 | 当前做到哪里，能否续跑？ | 现有 `context_snapshots(run,key,body)` 固定 Step 输入；图 checkpoint 保存线程消息及下一节点；`execution_units(id,step_id,goal,status,result,resume_graph)`、`unit_jobs(unit_id,attempt_id,submission,decision,…)`、`unit_result_details(unit_id,details)` 保存独立执行与交接；`context_compactions(session,thread,digest,body)` 缓存线程压缩 | ContextBuilder 首次 build 时存 Step 快照；图以同步 durability 运行；Unit 结算和等待时保存相应业务状态；混合压缩实际生成摘要时按 digest 写入 |
| 会话 | 本会话以前明确了哪些决定、还有什么没解决？ | 已有 messages、runs；新增 session_summary 和交互游标。结构化条目为 topic、decision、constraint、open_question，每条附来源和可见范围 | Run 完成且最终消息落库后的异步增量总结；记住完成顺序，展示时保留交互顺序 |
| 情景 | 以前遇到这个问题时做了什么、结果怎样？ | 新增 episode；主来源 task_steps.result/result_json、task_criterion_assessments、审核决定；补充 unit_result_details、可归属的工具事件和产物版本 | 交付事务或可归属失败事务提交后，按来源提取 0..N 个片段；审核变更再修订 |
| 语义 | 用户有何稳定偏好、这个项目有哪些已知事实？ | 新增 semantic_fact、evidence、cluster；依据用户明确声明、持续行为证据、已确认决策、带版本的项目证据 | 显式命令同步；普通交互在完整交互入队后异步；达到证据门槛才归纳隐式偏好 |
| 程序性 | 在什么前提下可以复用哪套做法？ | 新增 procedure、procedure_version，引用已验证情景或用户定义的流程；保存适用条件、步骤、停用条件和验证记录 | 新情景或用户提交流程触发候选构建；经评审/验证发布；反例触发重新评估 |

`tasks/memory.py` 当前维护单个业务 Task 的 progress、status、summary、验收头和 Search 更新。它继续作为任务事实源；Memory Worker 无权写这些字段。按来源定位某次交付沿用 `(run,step_key)`，审核看 criterion 和证据版本；相同文字出现在两个 Step 中不能作为同一交付的依据。

### 四种作用域

| scope | 服务端确定 ID 的依据 | 可见范围及提升级别 |
|---|---|---|
| User | 云端从认证主体及 session_owners 解析；本地为部署生成持久 owner ID | 跨该用户的 Session 生效。只保存与人有关的陈述；项目惯例留在 Project |
| Project | 首版把明确登记的单项目 workspace 映射为 project_id；新增 project_binding(owner,project_id,workspace_id,relative_root) | 一个 Workspace 可有多个项目。由已解析资源匹配最长已授权根；普通目录、歧义目录默认不产生项目级结论。绑定多个设备需显式映射 |
| Session | 已校验所有权的 session ID | 同一会话；会话里切换 Workspace 后，项目限定条目仍校验其 Project |
| Task | 已安装的 task ID、所属 Session，执行时结合 task_workspaces 和 run_workspace_bindings | 只给当前 Task 或显式授权的关联；同一 Run 的另一个 Task 不构成可见条件 |

Agent 是预留的第五种 scope，适合管理员发布带版本的通用策略。Device/Location 表示执行位置和证据来源，不扩大记忆范围。默认新事实留在最窄 scope；从 Task 提升到 Project/User 需要独立依据。多用户云端每条数据带 owner，未来团队共享另设 ACL。服务端解析身份，模型不能指定 owner 或扩大 scope。旧本地数据在归属确认前不参与云端跨会话召回。

## 3. 数据所有权与建议字段

下表是新增逻辑结构；业务库、Memory 库各自独立迁移。SQLite 可用 TEXT 保存结构化 JSON 并在端口入口校验，PostgreSQL 可用 JSONB。业务库只增加投递、游标和引用，不复制长期记忆正文。派生表通用字段含 owner、created_at、updated_at、processor_version。可检索实体带 scope_kind、scope_id、status、version；按 owner/scope/status 建索引。

| 位置与实体 | 主要字段与约束 |
|---|---|
| 业务库 interaction_commits | session, ordinal, run, user_message_id, final_message_id, accepted_order。唯一(session,ordinal)、唯一(run)。在终态事务按 Session 锁分配下一序号，accepted_order 在接收时分配；分开处理并行 Run 的进入和完成顺序 |
| 业务库 memory_outbox | event_id, stream, aggregate_id, source_rev, event_kind, owner, scope_refs, source_refs, payload_version, attempts, retry_at, ack_at。事件 ID 唯一；保留最小脱敏快照或支持按版本取回的来源 |
| 业务库 memory_selections | owner, session, thread_key, phase, input_fingerprint, policy_version, selected_refs, used_tokens。唯一(thread_key,phase,input_fingerprint)；只记录参与组装的 id/version 和分项预算，可追问某次请求为何带入该记忆 |
| Memory 库 inbox / jobs | inbox(event_id PK,received_at,payload_digest)；jobs(id,kind,source_ref,source_rev,extractor_version,state,attempts,next_at,lease_owner,lease_until,fence,last_error)。提取唯一键含 owner、种类、源、版本、处理器版本 |
| session_summaries | owner,session,version,covered_ordinal,summary_text,entries_json,source_refs,token_count。当前头唯一(owner,session)，按 revision CAS 更新 |
| episodes | id,task_id,step_ref,unit_ref?,problem,environment,attempts[],resolution,outcome,verification,applicability,source_refs,source_revision,segment_key。每个 source_revision 可产出多个 segment，重放沿用同一片段键 |
| semantic_facts | id,subject,predicate,value_json,assertion_kind,confidence,valid_from,valid_until,supersedes；显式唯一值如 preferred_language 以 owner/scope/subject/predicate 维护一个生效版本；多值事实按规范化 value 分开 |
| evidence / clusters | evidence(id,origin_ref,origin_version,observation,polarity,cluster_id,observed_at)，规范化来源+断言唯一；cluster(id,topic,revision,processed_revision,dirty)。同时存反例；主题名可改 |
| procedures / procedure_versions | id,active_version；版本行含 applicability,preconditions,steps,branches,stop_conditions,checks,risk,validation,episode_refs。唯一(id,version)，旧版本保留使用反馈 |
| sources / revisions | (entity_id,entity_version,source_kind,source_id,source_version,scope_tags) 建正反向索引；版本行含 supersedes、reason、author、validity。删除请求覆盖快照、索引、嵌入及历史正文 |
| recall_documents / embeddings | collection,owner,scope_kind,scope_id,entity_id,entity_version,search_text,projection_version,tokenizer_version；向量单列或子表，以 entity_version、embedding_model、维度和文本摘要作代际键。索引能从记忆权威表重建 |

来源示例：`{kind:"task_step",run:"r1",step_key:"report",final_hash:"…"}`；工具类引用绑定 run、unit、event seq 或 tool_call_id，文件引用还带 Workspace 与版本。引用必须由服务端按当前主体和来源表核对。图内隐藏推理、供应商密钥、设备 Blob 全文不作为提取输入。历史记录缺少 Unit 标识时只允许用能证明归属的部分。

## 4. 构建流程、事务与错误处理

```mermaid
sequenceDiagram
    participant R as Runtime
    participant B as 业务库
    participant M as Memory API
    participant W as 提取 Worker
    R->>B: 同事务提交交付或完整交互及 outbox
    R->>M: Relay 批量投递已提交事件
    M->>M: 同事务去重入 inbox 并建 job
    M-->>R: 持久接收 ACK
    R->>B: 清除或确认已投递事件
    W->>M: 领取有租约的 job
    W->>R: 按授权和来源版本补读
    W->>M: 校验来源后提交实体版本与索引待办
```

**工作记忆。** `TaskRuntime._scope → ContextBuilder.build` 在首次执行形成快照。单元路径通过 `execute_unit → DeepAgentRuntime.execute` 注入本单元目标和直接依赖。直接 Step 使用 run:key，单元使用 unit:id，根单元合成阶段使用 unit:id:combine。审批、设备回执和 resume_graph 走现有图状态恢复，已保存 submission 时直接结算。新增长期记忆选择记录绑定实际线程和阶段；长时等待后只重新核对权限、记忆撤销及来源版本。保持原有 `decision`、`device_waits`、lease 和 checkpoint 的处理顺序。

**会话记忆。** 在业务 store.finish 写入最终 assistant 消息并提交 completed 的同一事务生成 interaction_commit 及 outbox。提交重复返回同一 ordinal；等待、审批回调、SSE 分片不创建完整交互。Worker 从 covered_ordinal+1 连续取到截止序号，保留最近完整交互；结构化模型输入仅含旧摘要与此前未覆盖的 user/final 配对，输出条目和源消息 ID。程序拒绝引用范围之外的条目，CAS 保存；并发覆盖则重读。落后时 Planner 读最近消息并标注摘要上界；新一轮不等待后台模型。建议初值为未覆盖内容累计达到会话预算的 75% 后总结，保留约 25% 给原文；短会话直接使用原文。混合任务的最终回复只能形成会话级摘要，面向执行的条目须另有可验证的 Step 来源。

**情景记忆。** 在 `TaskRepository.deliver → deliver_result` 持久化 result_json 与 assessments 的事务加事件；直跑和托管 Unit 的 deliver 分支共用此处。失败片段另挂实际失败状态提交点，仅对有可定位错误和可复用信息的片段提取。Worker 先按 step_ref 定位结果，再取其相关 Unit、工具事件和审核版本；预筛平凡交付，模型给出经历候选和证据，程序校验引用并去重。把 self claim 标为 self_reported；可回读的执行产物、测试或用户确认分别标注依据。历史 Step 晚到、要求已修订时保留历史适用版本。审核通过/驳回在审核事务发新版本事件，更新旧经历的验证等级。Task 索引刷新和 step 的情景提取可独立发生。

**语义记忆。** 为明确记住/纠正/忘记增加受认证的记忆命令入口，聊天可用带意图和用户原句引用的窄工具；仅当原句授权该变更才调用。写权威实体或撤销标记成功后才向用户确认，服务不可用时告知未保存。普通 Run 完成后，按 owner/session 聚合少量交互；提取结构限定 assertion_kind、scope 建议、主体、谓词、值、逐项来源。程序先筛候选再匹配语义键，显式陈述优先；本轮临时要求只进 Task。隐式偏好初始需三个独立交互证据，重复工具输出不累计。证据加入只标相应 cluster 为 dirty；归纳读取新证据、反例和旧版本，产生新增、修订、合并、失效或无变化。用户纠正立即关闭旧版本，检索回表挡住尚未清理的旧索引；删除后对旧事件重放设 tombstone 屏障，避免重新学回。

**程序性记忆。** episode 版本提交后检索同 scope、同类问题的成功和失败经历；建议至少三个有独立验证的经历才自动生成候选，用户明确编写的流程可直接建候选。结构化输出带前置条件、动作、检查点、终止条件和依据；服务校验来源后保存 candidate。审核/受控测试通过，原子切换 active_version。Runtime 只消费适用的已发布文本建议，实际命令、授权和审批仍走现有工具。使用记录归到具体 procedure_id/version 与 Step/Unit；持续失败或反例使版本停用、重审。

```mermaid
flowchart TD
    U["用户原句或项目证据"] --> F["语义候选与反例"]
    F --> V{"明确声明或证据充分？"}
    V -->|是| S["生效事实版本"]
    V -->|待观察| C["局部证据簇"]
    C --> F
    D["Step 交付与可归属结果"] --> E["情景及验证等级"]
    E --> P["归纳流程候选"]
    P --> A{"审核或验证通过？"}
    A -->|是| R["发布程序性记忆"]
    A -->|否| H["保存反例与候选"]
```

**重放与失败。** 数据库事务内只写来源和投递记录。HTTP 和模型调用放在事务外。Memory 收件箱确认表示已可靠接收；任务索引旧协议的 ACK 仍表示索引事务已提交。Worker 在租约世代有效且源版本仍适用时提交结果；超时退避，毒事件进隔离队列，按事件重驱。单一事实更新使用版本比较，跨来源聚合使用 CAS；撤销优先。所有提取请求使用严格字段模型和现有 model_provider 的正文结构化路径或等价抽象，生成失败留待重试，不影响业务交付。Memory 服务通过受控模型推理端口取得绑定主体的模型能力和额度，不复制用户 API key。

## 5. 消费位置与召回规则

| 当前真实调用点 | 新增读取动作 | 哪些材料可以进这次请求 |
|---|---|---|
| 首次 `TaskRuntime.execute` 查不到 task_plans，调用 repo.candidates，随后 `TaskPlanner.plan` 组装 payload | 固定读 User 明确偏好、当前 Session 摘要；按当前消息保留独立的任务关联召回。结构化重试沿用同一读集 | 现有 Planner 最近 6 条为本 Session 排除当前 Run 的消息行，未要求成对；以 message_id 去除摘要已覆盖且无需保留的重复，保留当前用户原话和候选任务的有效要求 |
| `plan.kind == chat` 进入 engine.execute、构造无 task_context 消息时 | 注入同一批固定记忆，必要时以当前消息检索相关事实。普通聊天当前取当前 Run 或已完成 Run 的末 30 条消息 | Chat 可看 Session 摘要。clarify 分支直接返回问题；取消、审批 API 无需记忆查询 |
| `TaskRuntime._scope` 已确定 execution_request、ContextBuilder 已形成快照，直接 Step 在第一次 engine.execute 前 | 执行前按 step_spec.goal、有效约束、直接依赖和实际 project_id 检索；固定注入适用的核心偏好 | 保留现有 Task 摘要、最近 5 个同 Task 的跨 Run 已交付 Step、直接来源 Task 最多 3 个交付、直接依赖预览。多 Step 不注入原始复合消息或整个 Session 摘要；单 Step 的近期历史沿用现有 completed Run 用户消息最多 6 条规则 |
| `execute_unit` 通过修订检查且无待结算 submission，`DeepAgentRuntime.execute` 已区分 root、child、combine，首个模型请求之前 | 用 Unit.goal + Step 约束 + 直接依赖预览检索；root combine 先取已有交付，只有缺口才检索。以 thread_key 分别固定结果 | 子 Unit 看自己的候选，不继承兄弟 Unit 的记忆查询或工具轨迹。step 级静态偏好可共用，Unit 检索结果不能写回共享 context_snapshots |
| `ContextCompaction.awrap_model_call` 在每次模型请求前 | 合并本次可见的记忆引用、去重、复核撤销、按模型预算裁剪；已装入且仍有效的记忆避免二次拼接 | 系统规则、当前目标、未完成工具协议、直接依赖优先；先删弱相关召回，再压缩旧消息。ContextBuilder 的 24000 **字符**装配上限与最终模型 token 校验分别保留 |
| Agent 在执行中获得新的报错、符号或问题，需要追问经验时 | 注册只读 `search_memory(query,kinds?,limit?)`；按命中句柄调用 `read_memory(ref,offset?,limit?)`。已有任务结果仍走 task_result_read，单元明细走 read_work_unit_result | 只暴露当前 scope 内的版本、摘要、来源、验证等级和是否有更多内容。相同查询与错误签名在线程内去重；每次回读重新授权 |
| 恢复、参数修复、最终答复合成 | resume 复核原选择；repair 使用原调用的可见上下文；compose_reply 使用已交付 Step 结果 | 不为 repair 或合成扩大范围。若已撤销内容存在图消息、工具历史或压缩摘要中，在下一次模型调用的投影中移除/重建相关段；无来源可判定则丢弃污染段，保留工具消息配对 |

**召回顺序。** 服务端在候选生成前校验 owner、有效 scope、状态、来源访问权和版本；按 collection 分别查询 Task、事实、情景、流程。Task 沿用 explicit ID、unfinished、keyword、recent 的融合及回表，现有 keyword 至多 10，近期 8，最终最多 20。长期记忆按精确语义键、词检和可选向量取候选，每路可先取 20，用 RRF 按名次融合，再按当前目标、验证等级、反例和适用环境挑选。固定偏好按键直读，无需 embedding。来源版本改变的项目事实加待核验标记，涉及真实操作先回读资源。检索失败时用业务上下文继续，记忆写入的成功确认须单独处理。

**预算建议。** 令 B 为本次模型的可用输入预算；先扣必需字段、工具定义与未决协议，再从剩余额度分配记忆。初值可取 `min(剩余额度, 0.08 × B, 2000 tokens)`，固定事实优先，执行侧检索起步最多 4 条。相关性低可返回空。模型请求已超限则走现有 compaction 和 budget 路径。对撤销/鉴权服务不可用的 scope 默认不注入。缓存键至少含 owner、scope、权限版本、query 指纹和策略版本。

**隔离例。** 用户同时要求分析目录、保存报告和生成合同。Planner 可参考本会话的完整摘要识别三者；报告 Step 可引用分析 Step 的授权交付。合同 Unit 检索“合同模板”时可命中 Project 已确认的模板约定，但不能借 Session 摘要、同一 Run 的新 episode、主动检索或全文回读拿到报告任务未声明的交付。实现时统一检查来源图：本 Run 的 Step 来源仅允许本 Step 和声明依赖，Unit 来源限本单元及已授权依赖；派生记忆继承来源限制，混合条目须可拆分，否则整条排除。即使两个 Task 位于同一目录，权限检查和执行范围检查仍各自生效。

## 6. Search 演进为 Memory Service

现有 `services/memory` 拥有独立 API、配置、Dockerfile、SQLite 索引和管理台。`integrations/search/tasks/projection.py` 把目标、约束与标准、摘要映射为文档；集合为 tasks，partition 为 session。远端模式以 search_sync_state / search_outbox 协调 source_id、seq、projection_version；服务端 apply_event 在同一事务更新索引和 search_consumers。默认 remote，仍有使用传入业务连接的 embedded 兼容适配器。本地启动器支持托管或外部 Search。可据此迁移服务，而不要求先重写召回或给本机用户安装新集群。

| 目标代码归属 | 具体职责与兼容 |
|---|---|
| services/memory/api、domain、storage | 继承 Search API、鉴权、管理台和测试；分出任务索引和记忆读写路由；维护 Memory 自有库、实体版本与来源反查 |
| services/memory/retrieval、workers | 词法、向量、融合与可见性过滤；收件箱、摘要、提取、归纳、过期、删除与索引重建。API、Worker 短期可同部署，并保留独立扩缩容边界 |
| artorias_runtime/integrations/memory | MemoryClient、来源投影、outbox relay、scope resolver、召回与装配。原 TaskSearch facade 保留至兼容验证完成；Task 关联后的回表仍属 Runtime |
| artorias_shared | 仅存版本化请求/响应、SourceRef、ScopeRef 和错误类型；本地直连与 HTTP 使用相同校验 |
| artorias_local_app / artorias_cloud_app | 本机启动、健康检查和退出托管服务；云端注入服务地址、身份凭证、数据库和并发预算；device / gateway 无长期记忆主库 |

| API 契约 | 关键行为 |
|---|---|
| 兼容 POST /v1/events、/v1/status、/v1/search | 保留现有 tasks collection、快照/增量、分词版本、分页/limit 与响应语义。snapshot 仅可替换其拥有的集合 |
| 新增 POST /v2/memory/events | envelope 含 event_id、kind、source_revision、scope、refs；ACK 表示收件箱已落盘；重复接收返回同一确认，ID 相同但摘要不同报冲突 |
| 新增 POST /v2/memory/recall、/v2/memory/read | 请求含 mode、query、kinds、budget、服务端签发的范围；返回 id/version、短文本、依据、等级和截断标记。客户端提交的 scope 只能收窄 |
| 新增 POST /v2/memory/commands | remember、correct、forget 带 idempotency_key、expected_version 和显式依据；返回已生效版本或冲突。优先回表保证写后可见 |
| 内部 SourceReader、管理接口 | Runtime 提供受限的按引用取证或随事件附版本快照；管理端查看积压、死信、重驱、重建进度及脱敏样本。禁止任意 SQL/路径读取 |

### 部署与中间件选择

| | 本机 All-in-One | 云端多实例 |
|---|---|---|
| 运行形态 | 优先沿用现有托管子进程模式，Memory API 与一个后台提炼消费者同进程，用户只启动一个入口。保留外部服务模式；embedded 作为兼容路径单独测试 | Memory API 和摘要 Worker 可同部署。需要独立扩缩容时拆分启动入口。Runtime 多副本和 Memory Worker 各自持有独立租约 |
| 权威存储与检索 | memory.sqlite，WAL、短写事务、单写入调度；沿用 FTS5 和现有中文分词。少量向量先按 scope 限定后精确打分，原生扩展可选 | Memory 独立 PostgreSQL 库，支持事务/CAS/行锁；优先 pgvector，先在授权集合内精确检索，按规模启用 ANN 并评估过滤后召回。中文沿用现有分词；PG 词检实现单独验收与 SQLite BM25 的排序差异 |
| 队列与大对象 | SQLite 持久 jobs + 定时轮询，重启恢复；大结果保留在原设备/业务存储 | 初版 PostgreSQL jobs，按就绪时间索引、SKIP LOCKED 领取、续租与 fencing。积压或独立消费组需求达到阈值再引入消息代理。对象存储仅放允许外置的脱敏大字段，引用带所有权与保留期 |
| 降级 | 未配置 embedding 仍可完成任务搜索和关键词记忆召回；本机应可关闭外部提炼或 embedding，显示功能状态 | 生成与查询分别限流，按 owner 公平分配模型预算。词检、向量失败可独立降级；权威撤销不可用时关闭对应记忆注入 |

**迁移注意。** 现有 Task 索引协议要求同 collection 按序，快照能跨缺口，不能把多个业务库的独立 seq 混入 tasks，也不能用 memory 提炼的慢事件阻塞它。并行 relay 按源和 stream 分配租约；服务端事务解决重复与并发。首轮云端可将兼容 tasks 查询路由到现有单写 Search 实例，Memory PG 专管新集合；完成中文词检回归、快照分代构建与读别名切换后再退役旧实例。云端多个 API Pod 不共享一个网络盘上的 SQLite 文件。

```mermaid
flowchart TD
    RT["Runtime 多副本"] --> Main["业务主库与 Outbox"]
    Main --> Relay["按流领取的 Relay"]
    Relay --> API["Memory API 多副本"]
    RT --> API
    API --> DB["Memory PostgreSQL 与索引"]
    DB --> Jobs["持久化待办"]
    Jobs --> Workers["提炼与索引 Worker"]
    Workers --> DB
    Workers --> Src["按版本读取来源 / 模型推理端口"]
```

## 7. 改造顺序与验收门槛

| 阶段 | 改动与顺序 | 可独立验收的结果 |
|---|---|---|
| P0 边界与回归 | 固定本提交样本，涵盖 Chat、双 Task、并行 Unit、审批/设备恢复；抽 MemoryClient、ScopeResolver，保留 Search API 和本地启动参数；云端先建立 PG schema 与迁移测试 | 旧 Task 搜索接口、候选融合、搜索不可用降级结果与基线一致。跨用户调换 session/task/ref 全部被拒；未开启记忆时模型上下文与基线一致 |
| P1 可靠来源 + 会话记忆 | 为 submit/finish、交付和 review 两种数据库路径补事务事件；实现 inbox/jobs、来源读取、session_summary。接 Planner/Chat 固定注入，复用 Step 快照和图恢复 | 双副本重复投递、处理器崩溃、Run 逆序结束均不漏记；同一配对只总结一次；摘要不含未完成 Run；审批恢复不会重发已结算工具 |
| P2 显式语义与同步读取 | 上线命令、版本、撤销屏障、Project 绑定；加执行前召回、只读工具、线程选择记录；联通预算及 checkpoint 历史投影 | “以后用中文”跨 Session 可见；“这次用英文”仅本任务；忘记后下一次模型请求不出现旧值；合同 Unit 无法召回同 Run 的报告内容 |
| P3 情景与归纳 | 交付/失败/审核事件驱动 episode；上线行为证据、反例、局部 cluster、可选向量检索与后台重建 | self claim 不升级为客观成功；审核翻转使旧经历失效；一 Step 多经历可去重；重建期间仍能查询旧代，删除标记在新代继续有效 |
| P4 程序性与云端放量 | 程序候选、审核发布、效果回流；多副本公平调度、重试/死信、索引切换及旧 Search 下线；按 owner 灰度 | 策略版本能追溯来源、停用后不再注入；Worker 在领取后宕机可接管；两个实例不能同时发布冲突版本；本地和云端通过同一契约测试 |

先回填现有 Task 投影，再按用户授权回填已完成交互和有来源的交付。历史缺少工具证据时标注证据不足。读侧先 shadow 记录命中和预算，随后按固定注入、执行前检索、主动检索分别放量。保留独立开关和旧 Task 读路径至回归通过；关闭记忆功能不会阻断现有 DeepAgents 恢复。

**评测。** 固定测试集至少含同一用户多项目、同项目多 Session、复合用户输入、兄弟 Unit、显式纠正、来源删除和设备离线。分别记录 Task 关联 Recall@10/MRR、经验 Precision@5、来源支持率、每次 LLM 附加 tokens、检索 P95、提炼积压年龄和写后可见时间。硬门槛为跨用户/越 Step 泄漏为零、旧证据无法覆盖撤销、权威工作状态可独立恢复。性能目标在本机和集群分别压测后冻结。

### 源码复核入口

以下路径相对仓库根目录，便于开发者按调用顺序复核。

| 主题 | 路径与入口 |
|---|---|
| 身份、Workspace、输入和终态事务 | src/artorias_runtime/application/user_sessions.py · UserCommands；workspace/catalog.py · WorkspaceCatalog；storage/sqlite.py · Store.submit / finish；storage/postgres/store.py · PostgresStore |
| 规划、隔离与会话读取 | src/artorias_runtime/tasks/executor.py · TaskRuntime.execute / _scope / execute_unit；tasks/planner.py · TaskPlanner.plan；tasks/context.py · ContextBuilder.build；tasks/results.py |
| 工作记忆与恢复 | src/artorias_runtime/agent/service.py · DeepAgentRuntime.execute；agent/checkpoints.py；agent/compaction.py · ContextCompaction；work/schema.sql；work/general.py |
| 任务事实与审核 | src/artorias_runtime/tasks/memory.py · deliver_result / refresh；tasks/repository.py；tasks/reviews.py；storage/task_schema.sql |
| 索引生产和消费 | src/artorias_runtime/integrations/search/tasks/{projection,indexing,recall}.py；integrations/search/{outbox,worker,embedded}.py；services/memory/src/artorias_memory_service/{api/routes,indexing,engine/sqlite_index}.py |
| 部署和测试起点 | src/artorias_local_app/{main,memory_process,bootstrap}.py；src/artorias_cloud_app/；tests/test_task_search.py、test_search_service.py、test_context_compaction.py、test_postgres_storage.py |

[本次审阅的固定源码版本](https://github.com/artoriasxpf/artorias-assistant/tree/44f461212c8409596a591fcc083b31fe7c9cdf13)

## P2 B/C 当前实现

项目通过 `/project register <目录>` 显式确认。Runtime 登记同一用户、存储位置和项目根的稳定 ID。在 Step 或 Unit 解析资源之后，Runtime 用实际输入与输出位置匹配最深根，未明确提供路径时使用 Task 工作区。多位置未一致绑定时不注入项目记忆。

`/project remember <目录> :: <约定>` 生成带来源 ID 的已确认事实。业务库保存项目登记、用户原消息归属及线程已选引用，Memory 库保存事实版本和撤销标记。显式撤销删除事实正文并保留旧 ID 的撤销标记。当前来源类型是用户显式确认消息，历史任务的自动归纳属于 P3。

自动召回按 Step 或 Unit 目标和生效约束进行。主动检索的引用仅在签发它的线程内可以回读。每个模型请求复核当前作用域、原消息的归属、事实版本与撤销状态，然后在最多 2,000 tokens、模型窗口输入预算的 8% 和当次剩余预算内装配。事实正文通过请求投影传入模型，图状态仅记录工具引用。线程记录实际注入的 ID、版本、方式、偏移及估算 token 用量。恢复后的新请求重新计算这些条件。
