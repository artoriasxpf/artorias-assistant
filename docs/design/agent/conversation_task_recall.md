# 会话入口、历史事实回读与跨会话 Task 设计

四个阶段均已实现。基线为 feature/memory-foundation 的 cea3205。该提交的 Planner 使用 GroupedPlan；另一个本地工作区有已测试的 PlanDraft 改动。实施前应合入精简草案，并保留本分支新增的会话摘要与预算逻辑。

## 1. 产品行为

用户消息进入会话 Agent。模型依据本次要求分别判断「指哪个对象」和「现在要做什么」。已经找到 Task 时仍可以直接聊天。明确的新工作可以直接提交规划。没有历史指代的请求无需先搜索。用户指定的任务 ID、界面选中的引用、历史消息链接优先于文本匹配。界面选中属于候选线索，用户文本明确指向另一任务时以本次要求为准。

| 场景 | 行为 |
|---|---|
| 上次为什么没有保存报告？ | 查相关交互与 Step 状态、错误或交付后解释。记录不足时说明能核实的范围。 |
| 把上次没保存的报告保存一下 | 查明目标 Task，按 continue 提交；执行前核对已有副作用。 |
| 把那个报告以后都改为中文 | 查明 Task，按 refine 修改长期约束，保留用户原话作为依据。 |
| 基于上次报告再写一份英文简介 | 按 followup 创建独立 Task，携带原 Task 和具体交付引用。 |
| 写一个独立的安装示例 | 按 new 创建。 |
| 两份报告都合理且选择会改变答案或操作 | 返回少量候选的日期、目标和会话名称，请用户选择；澄清期间不安装执行计划。 |

## 2. 入口与执行时序

```mermaid
flowchart TD
    A[收到消息] --> B{已有计划或待恢复操作}
    B -->|是| C[按已保存状态续跑]
    B -->|否| D[会话 Agent]
    D -->|需要历史| E[搜索或按引用读取]
    E --> D
    D -->|信息足够| F[回答或询问用户]
    D -->|需要执行| G[提交规划请求]
    G --> H[Planner 生成 Task 草案]
    H --> I{授权、版本和依赖校验}
    I -->|通过| J[事务安装并调度 Step 和 Unit]
    I -->|目标有歧义| F
```

入口沿用当前会话模型、流式事件、用户偏好和按主题选择的 Session Summary。近期消息附 message_id、run_id 和角色，保留摘要来源 ID。已识别的显式记忆管理命令沿用原处理路径。会话 Agent 的工具白名单仅含以下五项，构建时也排除框架默认文件工具和子代理。文件、命令、写入与执行留在受权限策略控制的 Step/Unit。会话 Agent 可组合多次只读调用；plan_task 单独提交，一个请求可包含多个业务目标。成功提交即结束入口循环，由调度器接管后续，最终用户回复仍按同一个 Run 汇总。

## 3. 五个工具的契约

所有工具使用独立 Pydantic 参数模型。服务端从已认证 Run 推导用户、部署来源和当前会话。模型只提供业务参数。

| 工具 | 请求 | 返回及规则 |
|---|---|---|
| search_tasks | task_ref 或 query 二选一；scope=current_session / accessible_sessions，默认当前；limit | 精确引用直接回业务库；文本检索返回 task_ref、归属会话、goal、status、revision、更新时间、命中片段及来源。精确查无结果禁止偷偷按相似名称替代。 |
| search_interactions | query，可选时间范围、role、cursor | 首版查当前 Session 的用户消息和最终回复，支持中文分词、关键词排序、时间过滤。按 Run 合并相邻命中，返回 message_ref、角色、日期和短片段。语义检索可单独演进。 |
| read_interaction | message_ref、offset、limit | 从消息定位 Run，返回当前页原文、同一交互另一端的引用、实际触发的 Task/Step 列表。助手最终回复先定位所属 Run 再找用户输入。一条消息可触发多项任务；纯聊天返回空列表。 |
| read_task | task_ref，可选 step_ref=(run_id,step_key)、cursor | 默认返回目标、约束、版本、进度和分页步骤目录。指定 Step 则读状态、交付、已记录的失败原因、产物引用、触发消息。校验 Step 属于指定 Task。产物引用本身不授予访问文件的权限。 |
| plan_task | request、可选 source_refs、候选 task_ref/关系提示 | request 描述本次要执行的目标，原始用户消息由程序传入。可带多个目标与不同来源。返回持久化的受理状态和 run_id。最终关系、步骤和依赖由专用 Planner 形成，安装时重新校验。 |

建议默认每次搜索五项、详情每页 2,000 字符，作为可调整首版参数。每轮同时限制工具往返次数及总注入 token；重复查询复用该轮结果。达到预算时以已有材料回答或澄清。检索不可用应返回 unavailable，确保模型能区分「没有命中」和「服务离线」。引用按类型传递、每次回表授权，未授权与不存在对调用方使用相同响应。历史消息、摘要和检索片段在提示中标为历史数据。

## 4. 数据流与存储归属

Runtime 主库保存权威消息、任务和执行结果。Memory Service 管理摘要和全文索引。精确读详情、检查版本、查失败原因走 Runtime；模糊检索由 Memory 返回候选 ID，Runtime 复核权限、删除状态与版本后才向模型返回片段。

- 消息到任务。以 messages.id 定位 session、run、role。优先使用 interaction_commits 的 user_message_id/final_message_id 配对。对失败、中断或旧 Run，使用主库用户消息与 task_steps.source_message_id 查询真实来源，仅展示已存在的最终回复。控制命令、未来交互和同轮并发中尚不可见的消息沿用可见性边界。
- 任务到消息。task_steps.task → (run,key,source_message_id) → messages。任务级摘要只作导航。已交付、失败、待执行分别读取相应状态和证据，避免把计划当成已执行事实。
- 双向引用。read_interaction 返回触发关系；聊天中只提到某个任务时，可由本轮已核实的引用记录一条 referenced 关系。UI 和召回工具区分“提到”与“实际触发”。
- 索引。保留现有 tasks 集合与 Session 搜索。新增按 (source,owner) 分区的 Task 检索投影以支持跨会话，避免逐会话发请求；新增按 (source,owner,session) 分区的 interactions 投影。消息 ID 作文档键，保留角色、时间和 Run。通过事务 outbox 对新增、更新和删除做幂等投递。任务更新使用实际归属更新投影。索引延迟时，明确引用和当前 Run 仍可直接查主库。已有数据按授权分区做可恢复重建，切换前核对游标与数量。

### 主库增量

| 表或索引 | 建议字段与约束 | 用途 |
|---|---|---|
| conversation_decisions | run_id 主键、source_message_id、state、request_json、refs_json、created_at、updated_at | 持久化 planning_requested、installed、answered、clarifying 等入口状态。请求快照包括候选 revision 与用户原话引用。 |
| conversation_refs | run_id、source_message_id、ref_type、ref_id、ref_run、ref_step_key、relation、created_at；规范化空值后按 Run、完整目标和关系唯一 | 保存本轮选中的交互、Task 或 Step 引用及来源，供澄清续接和来源追溯。只记录选中或实际使用项。 |
| 现有表与索引 | tasks.session 作为创建会话；runs.session 为本次发起会话；task_workspaces 指向 Task 默认执行空间。检查并补齐 task_steps(source_message_id)、task_steps(task,updated_at)、messages(session,run) 的查询索引 | 一轮可推进多个 Task，同一 Task 的 Step 可来自不同会话，无需复制 Task。 |

澄清时把候选引用连同展示顺序持久化。下一条“第二份”通过上次明确展示的选项解析，并复核访问权与版本。不要使用新检索结果的排序解释历史选择。

## 5. 跨会话策略与并发

基础策略为同部署、同一已认证用户自己的会话；本地一体化复用现有 local owner。服务端根据 session_owners/ScopeResolver 解析 owner。后续共享协作可接显式 ACL。详情读取需要 read，continue/refine 需要原 Task 的 update，followup 需要来源 read 和在当前会话 create。每次查询、安装及恢复均复核相应权限。

| 关系 | 任务与执行空间 | 消息与事件 |
|---|---|---|
| new | 新 Task，默认绑定发起 Session 的 Workspace | 本次 Run/回复/SSE 归发起 Session |
| followup | 当前 Session 新建 Task，保留原 Task/Step 引用；默认采用新 Task 的 Workspace | 来源产物按其自身权限读取 |
| continue / refine | 对原 Task 新增 Step；refine 在同一事务更新需求版本；沿用原 Task 默认 Workspace | Run、用户交互、审批和回复归发起 Session；原 Task 页面可从授权的步骤目录查看活动 |

继续旧任务时，不能直接继承另一 Session 的目录/命令授权。按本次发起 Session、实际 Workspace、设备和操作类型重新决策。当前按 tasks.session=run.session 连接的 repository、context、previous_attempt、results、workspace.catalog/routing 需分别改用任务归属校验或本次 Run 可见性校验，保留 Step 工具的直接依赖限制。SSE 权限仍按事件所属会话控制。

plan_task 以 Run 为幂等键。先在短事务保存请求与状态，再在事务外调用 LLM。安装按现有租约校验、候选版本和唯一 task_plans.run 防重，计划、Step 及 installed 标记同事务提交。恢复时已安装直接调度，已受理未安装重新领取；重复模型调用可以发生，重复安装必须被拒绝。跨会话并发 refine 使用 revision 比较更新。冲突时重新加载并评估原意，必要时澄清。没有需求版本变化的并行 continue 仍各有独立 Run/Step；有相互排斥的写操作由资源层的版本检查或串行调度处理。审批回调按原 Run/Step 与产物版本校验，避免另一会话的回复误放行。

## 6. 落地顺序与验收

第一阶段实现 read_interaction 与 read_task，直接读取 Runtime 主库。第二阶段由会话 Agent 承接新的普通消息，模型可以直答、查历史或提交 plan_task。第三阶段为同一入口添加 search_tasks 与 search_interactions。第四阶段增加 ask_task_choice 和跨会话执行。注入式 Planner 与已保存计划继续沿各自的原执行入口运行。

第二阶段在 Runtime 主库中以 conversation_entries(run,state,payload) 保存第一份终态决定。state 为 answered 或 planning_requested。answered 的正文可在重领后复用。planning_requested 保存目标、引用及回查所得事实，结合原始用户消息进入执行 Planner。已安装状态以同 Run 的 task_plans 记录为准，计划及步骤由现有事务一起保存。任务检索继续在当前会话内进行，执行 Planner 使用精简 PlanDraft，再转换为 Plan。已核实来源和澄清选项复用 conversation_entries 的结构化 payload。

第三阶段复用 Memory FTS5 和事务 outbox。现有 tasks 集合按 Session 检索，owner_tasks 按部署和用户分区，interactions 另外加 Session 分区。消息索引按每页 100 条从主库扫描，结束的 Run 同事务登记增量索引，游标与投递记录一起提交。模型收到的片段从主库实时回查，过期索引候选会被过滤。消息搜索从最多 100 条关键词候选中筛选角色、UTC 日期并按 Run 去重，返回不完整标记以提示索引追赶或候选截断。远程配置显式指定集合时需要包含 tasks、owner_tasks、interactions。跨会话 Task 查询和回读遵守现有所有者边界，执行仍使用当前 Session。

第四阶段只把已核实、权限仍有效的跨会话 Task 引用交给 Planner。continue/refine 保留原 Task 的归属与默认 Workspace，followup 在发起会话建新 Task，保留来源 Task 和可定位的 Step 引用。Worker 按发起会话执行授权并发送事件。历史详情、交付、审批证据及归属变更后的恢复重新校验所有者。并发修改比较 revision，冲突回合请用户基于最新版本确认。多个目标无法消歧时，ask_task_choice 会保存原始选项顺序，下一轮使用原编号并复核可见性。

1. **可追溯详情。** 在 integrations/memory/summary.py 与入口消息组装中传递近期消息引用；新增 Runtime 的只读历史仓储与工具。对同一摘要引用、用户消息、最终回复验证能定位同一次交互。覆盖纯聊天、单消息多 Task、失败无最终回复与分页。
2. **会话入口。** 在 tasks/executor.py 的新 Run 路径接入独立会话 Agent，在 tasks/planner.py 提供执行专用规划入口。入口直接处理 chat/clarify，专用 Planner 只产出任务草案或返回确需澄清的原因。PlanDraft 首次请求与纠错沿用同一 schema。已安装计划和审批恢复走原调度。验证纯聊天一次模型调用、先查后答零安装、先查后执行一次安装、两个 worker 重放同一提交仍只安装一次。
3. **模糊搜索。** 扩展 integrations/search 的投影/outbox、services/memory 的检索接口和 scope；接入 search_interactions 与 search_tasks。测试中文短语、同名候选、明确 ID、索引滞后和删除。精确读优先上线，全文索引按覆盖进度切换。
4. **跨会话写入。** 逐项替换任务、上下文、工作空间、交付和审批的单 Session 假设；完整开放 new、followup、continue、refine。测试 A 创建、B 追问、B 修改、A/B 并发修改、权限撤销恢复、不同用户相同关键词，以及原 Workspace 离线。SQLite 与 PostgreSQL 各跑一轮，后者额外覆盖两个 Runtime 实例同时领取。

用成对输入做端到端验收：“上次为什么没保存？”应引用原 Step 的可核实事实并直接回答；“现在重新保存”应选择同一 Task，在正确 Workspace 中产生恰好一个新的执行步骤。记录每轮模型调用数、澄清率、错误任务关联率、重复安装数和检索延迟，分别比较纯聊天与明确执行请求的成本。
