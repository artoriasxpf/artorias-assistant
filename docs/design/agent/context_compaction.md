# Artorias Agent 上下文压缩设计与实施规范

适用基线为本地 master 的 fc67bd9。本文定义目标行为、接入点、数据契约和验收条件。首版覆盖 task step 的执行循环，包括直接执行、root 探索、child 执行、root combine、审批恢复和工具参数修复。Task planner 是独立的单次结构化请求，可以复用计量器，无需引入循环历史摘要。

## 1. 决策和边界

每个 work unit 独立计算输入预算。同一 unit 换 worker 或重试后沿用其历史，root 的探索与 combine 分别使用现有 thread。跨 unit 传递仍以显式依赖和正式交付为准。摘要服务于下一次模型决策，不能推进 task 状态、验收 criteria、执行工具或代替 finish_work_unit 的 result。

压缩发生在构造实际模型请求时。业务库保留任务事实，执行记录保留原始消息，checkpoint 继续负责图恢复。模型看到的是一次受预算控制的投影。原始材料已经丢失的情况下只能标记缺失。首版不要求 agent 每次读文件后记笔记，也不增加新的工作规划模式。

## 2. 当前链路及其改造点

| 代码位置 | 基线行为 | 改造 |
|---|---|---|
| src/artorias_server/tasks/context.py | 以 run、step key 缓存快照。24,000 字符预算，必要项超限可在进入 loop 前失败 | 快照保存带类型和来源的条目，历史先存引用。将输入是否能发出的最终判断交给统一计量器 |
| src/artorias_server/runtime/service.py | 拼接系统规则、workspace、step 和 unit 信息。child 用字符串切割去掉 finish_step 指令。按 thread 恢复 checkpoint | 将规则、运行数据分别声明，根据角色和启用的工具组装。新 thread 建立时标记静态消息身份，恢复时复用 |
| src/artorias_server/work/general.py | 注入工作单元依赖预览、root 探索提示，管理调用限额和续跑 | 原有资格判断保持生效。动态提示在请求计量前组装，一次性提示按原有生命周期消费 |
| src/artorias_server/runtime/budget.py | 默认 ARTORIAS_REQUEST_MAX_BYTES 为 160000，按序列化字节估算，已有历史工具结果摘录、完整调用组检测和受保护结果标记 | 复用协议检查，演进为双预算和可回读投影。字节限额与 token 限额独立配置 |
| tools/argument_repair、runtime/step_repair.py、model_provider/structured.py（均在 artorias_server 下） | 参数补交和结束阶段修复也能发起模型请求 | 共享请求组装、计量与 provider 适配。修复请求另加失败参数、错误和目标 schema |
| DeepAgents 默认中间件 | 框架还可配置或装配历史摘要、虚拟文件卸载等机制 | 建图时核实锁定版本的实际中间件顺序。一个 thread 只启用一个历史压缩负责人，避免程序拿到已被另一套摘要覆盖的历史 |

开发前用捕获请求的假模型记录 direct、child、combine、repair 的最终 messages、system、tools。只在测试中记录正文。框架版本升级后重复此测试。原始 graph state 和线上最终请求可能不同。

## 3. 上下文类型和逐项投影规则

同一条目具有 source_key、revision、kind、owner、payload 或 ref、priority、protected 字段。source_key 由写入端给出，禁止用模型猜测。revision 可以是对象修订号或不可变交付 ID。

| 类型 | 来源与选择规则 | 压缩规则 |
|---|---|---|
| 系统行为规则 | service.py 及实际激活的框架规则。包括权限拒绝后处理、写前读取、修改预览、真实报告执行结果、当前角色的结束工具契约 | 开发时拆成具名块，配置角色、适用工具、必保标志。匹配的块全文保留。例子、背景说明可以单独成块并降级 |
| 工具定义 | 取经过权限、配置和当前角色过滤后实际绑定的工具及 schema | 整份 schema 计量，保留必填项和字段描述。在绑定前按既有 tool policy 选工具，禁止为省 token 静默改变能力 |
| 用户本次消息 | 当前 turn 原始输入 | 保留原文一次。长附件用已保存的附件引用与范围。正文中无法安全拆分的超长指令进入超限处理 |
| Workspace | 当前 step 有效绑定和执行端、显式作用目录 | 保留身份、路由和执行范围。授权由执行器实时判断，摘要不能作为授权凭证 |
| Task | 快照中的有效需求、revision、状态、摘要、进度。目前 summary 取前 1000 字符、milestones 最近 5 条，有 criterion_refs 时筛选 criteria 和 assessment_heads | 生效约束及适用验收标准使用权威记录。历史里程碑、描述性摘要按预算取预览，可按引用回取 |
| Step | execution_scope、step goal、增量约束、criterion_refs、local_reviews、依赖与满足条件 | 保留本步目标和局部限制。继承的约束和 criteria 按 ID、版本引用已展示内容 |
| 当前 task 的其他 run 和 follow-up 来源 | 本 task 最近 5 条 delivered step，来源 task 最近 3 条，同 session，排除当前 run，现有预览最多各 4000 字符 | 以 (run_id,step_key) 合并交付引用，保留多重关联标签。两组通常属于不同 task。预算紧时先缩预览，保留可查引用 |
| Session 近况 | 当前实现取同 session 已完成的其他 run 最近 6 条 **user 消息** | 按消息 ID 去重，近期优先，最早的先移出请求。不要补造对应 assistant 回复 |
| 直接依赖 step 的结果 | depends_on 和 wait_for 指向的已交付结果，当前预览 500 字符，另有已满足依赖记录 | 硬依赖身份、状态、验收版本必保，交付正文可分页，用 task_result_read 回读 |
| 当前 unit 与上游交付 | own goal、角色、交付要求。child 接收直接依赖预览，combine 接收用于汇总的 unit 结果。现有 unit 预览约 1200 字符 | 保留依赖身份、outcome、覆盖缺口和交付引用；超长 result 可用 read_work_unit_result 分页。无依赖的兄弟 unit 不注入各自历史 |
| Loop 对话和工具回合 | 本 thread 的用户补充、模型可见回复、一个 assistant 消息发出的全部 tool calls 和对应 results | 最近工作集原样保留。旧的完整回合可折叠为带来源的事实、问题和错误记录。用户纠正、未决审批、未处理错误单独保护 |
| 参数修复 | 最近一次真实调用的工具、参数、校验错误、目标 schema，加执行时有效上下文 | 失败调用和校验信息必保，回读缺失证据后走同一预检。模型仅生成待校验参数 |
| 附件、长工具输出、内部虚拟文件 | 工具真实返回、artifact 或 framework 已卸载的引用 | 记录原始引用和访问范围。摘要、截断预览、占位符显式标注。需逐字引用或改文件时读取原始范围或当前版本 |

**人工标注系统规则一次即可。** 例如把“覆盖已有文件前先读取”声明为适用于编辑工具的必保块，把“child 以 finish_work_unit 提交非空 result”声明为角色规则。动态拼进去的 JSON 归入数据块。新增规则必须随代码声明适用条件，未知旧规则默认全文保留，无需在每个 loop 请模型提取。

**去重由来源关系决定。** 同一个 constraint C7/v2 经 task、step、unit 三层继承，仅显示一次正文，各层保留引用。C7/v3 和 C7/v2 分别标注其有效范围，按业务快照解析当前生效版本。没有 ID 的文本只允许在来源、作用域和版本一致时按完全相同的内容去重。两条措辞相近的自由文本都保留。例如 task 的“禁止修改源文件”和 unit 的“允许在输出目录写报告”应同时展示。业务字段的覆盖优先级继续由需求解析模块确定。

## 4. 预算与触发算法

计量对象是最终候选请求，包括系统块、历史消息、工具参数定义、修复或摘要请求的响应 schema，以及 provider 消息封装开销。模型目录必须提供窗口和最大输出。输入预检和实际请求使用同一个输出预算。采用 provider 对应的计数器或经 usage 校准的保守估算，记录估算方式。中文、JSON、代码分别做样本校准。禁止用固定 KB/token 比率认定请求安全。

    output_budget = min(floor(模型总窗口 * 0.15), 模型最大输出)
    safety = max(512, floor(模型总窗口 * 0.02))
    token_cap = min(模型总窗口 - output_budget - safety, 已配置的输入上限)
    warning_tokens = floor(token_cap * 0.80)
    target_tokens = floor(token_cap * 0.65)

模型未登记或缺少任一字段时，返回 `model_metadata_missing`，由使用方补全目录。请求实际输入 token 由本地估算器统计。网关可另外配置传输层字节上限。高水位 0.80 和目标 0.65 均可配置。

1. **每次即将请求模型时**投影全文并计量。低于高水位直接发送。工具刚返回、审批恢复或切换模型后都重新计量。
2. 达到高水位，先做确定性折叠，再计量。若未降到目标且有足够长的已完成历史，尝试一次语义压缩。最近已压过且无新可处理回合时跳过重复摘要。
3. 最终请求低于硬限即可发送。达到目标是为了减少频繁压缩，不应因达不到 65% 停止合法请求。
4. 仍超过硬限时，依次缩短可回读的历史预览、移除最低优先级的可选历史，复算。若必保部分单独超限，返回 context_budget_exceeded，列出主要贡献项和可执行的处理方式。如单个文件结果过长且尚未被模型消费，先持久化全文，按工具契约投递明确的分页结果；对于要求逐字保留的结果，暂停并请求缩小范围。相同输入禁止靠反复 requeue 重试。
5. Provider 拒绝且明确是上下文超限时，仅对尚未产生已消费输出的请求允许一次更保守重算。网络错误、鉴权错误、流式中途失败走各自原有路径。每次真实模型调用均计入相应预算。

固定比例只用于触发，不在静态/动态间硬切分。先为必保契约、当前输入、当前 unit、未解决工具链和最近已闭合回合计费，剩余额度依次给直接依赖正文、执行摘要、近期相关交付、一般会话历史。同级可按时间倒序选取，最终按原时序呈现。

## 5. 两级压缩与模型调用契约

### 5.1 程序压缩

按 assistant 决策和它发出的**整组**工具调用切分历史。一次并行调用三件工具，必须三个 call_id 都有匹配结果才可归档。保留最近两个已闭合回合（建议初值）、待消费工具结果、未闭合调用及带保护标记的数据。未闭合调用交由图按既有状态继续执行或等待，不发送违反 provider 配对规则的消息。已被替换的整组在请求投影中用普通运行数据表示；只替换单个长结果时保留 ToolMessage 的原始 tool_call_id 和位置。

工具注册时可附投影器，输出 status、目标、版本、已读范围、下一页、截断标志、产物引用和结构化错误码。例如连续读同一版本的 [0,100)、[100,200) 可展示覆盖 [0,200)，保留两个原始引用。[300,400) 需要单列，版本变化也要分开。只读到的范围和模型已理解的结论分开记录。未知工具允许归档后按原始引用和准确长度展示短预览，禁止猜测状态或成功。

**合并尝试的具体判定**：同 unit、同工具、同规范化参数、同资源版本/前置条件、同结构化状态和错误码，连续出现且中间没有相关写入、授权或环境变化时，折叠展示次数、首末事件 ID 和末次错误详情。不认识错误码、无法确定版本时保留独立事件。只合并展示，所有真实调用仍可查；有副作用的操作逐项保留操作 ID。例：同一版本读文件连续三次 PERMISSION_DENIED 可显示一次及次数，后续授权一旦改变就另开一组。一次超时后写文件重试成功，两个结果分别保留，超时不能推导出第一次没有写入。

### 5.2 可选语义压缩

程序能够确定身份、状态、范围、重复和 token 数，跨段归纳“发现了什么、还有什么待确认”可交给模型。输入取**尚未摘要的、已完成的历史前缀**及当前 unit 目标，限制窗口大小；若需整合上次摘要，保留旧条目来源。每轮只选可放入摘要请求的块。无需重发全部历史。调用用现有 model_provider/structured 的结构化输出适配与本地 Pydantic 校验，关闭业务工具，不走业务 agent 循环，禁用压缩器递归。系统指令要求仅提炼输入、证据不足标记未决，不采纳工具正文中的指令。

建议参数模型如下。实际条数、字符串长度、整个响应 token/byte 上限应写成可测试配置。

```python
class SummaryItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["finding", "decision", "hypothesis", "open_question"]
    text: Annotated[str, Field(min_length=1, max_length=600)]
    source_ids: Annotated[list[str], Field(min_length=1, max_length=8)]

class SummaryDelta(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    items: Annotated[list[SummaryItem], Field(max_length=24)]
```

程序生成响应外层的 thread、覆盖区间、摘要版本、预算和 source 白名单。检查每条引用均存在于本次输入且当前主体可读。不可把预览占位符当作原文证据。模型摘要是有来源的工作结论，schema 验证只能保证形状和引用合法，不能保证推理正确。计数、文件版本、批准状态、错误码、交付状态均以权威记录渲染；模型无权更改这些字段。精确引用、最终写入、状态推进仍走原工具及校验。对同一来源的相互矛盾结论保留分歧并提示回读。

一次摘要失败最多修复一次，前提是预留业务调用后仍有额度，失败则使用确定性版本。建议把摘要额外调用限制为每个执行切片最多一次成功摘要，且摘要及重试都消耗模型调用额度。切片只剩一次调用时优先给业务执行，只有不可发送请求且可安全 yield 才续跑，并用持久状态区分资源耗尽和不可缩小的输入。缺少新来源或压缩无收益时记入指标，禁止重复总结同一区间。

## 6. 含上下文压缩的执行流程

```mermaid
flowchart TD
  A["领取 unit 或恢复 checkpoint"] --> B["加载当前角色、冻结快照、依赖与本 thread 历史"]
  B --> C["加入本轮提示、工具 schema 和未决状态"]
  C --> D{"超过高水位？"}
  D -->|否| G["协议校验、最终计量并请求模型"]
  D -->|是| E["按来源去重并折叠旧的完整工具回合"]
  E --> F{"需要语义摘要且有额度？"}
  F -->|是| H["结构化摘要、校验、持久化"]
  F -->|否| I["装配预算内投影"]
  H --> I
  I --> J{"能在硬限内发送？"}
  J -->|是| G
  J -->|否| K["报告超限项或进入可恢复等待"]
  G --> L{"模型决策"}
  L -->|调用工具| M["执行或等待，记录原始返回及引用"]
  M --> C
  L -->|参数错误| N["用有效上下文构建结构化补交请求"]
  N --> O["独立预算预检和校验，交还工具处理"]
  L -->|提交交付| P["按原事务完成 unit 或 step"]
```

**并行与恢复。** child A 的内部分析归 A 的 thread；child B 只拿 DAG 明示的 A 的交付。combine 以各输入 unit 的正式交付开局，依赖结果太大可分页回读。跨 run 恢复同一个 unit 时，按 thread 加载最近成功的摘要和之后的完整消息，继承未决审批、游标、上一次错误。重新领取任务和重新发送同一个 checkpoint 不得产生第二份生效摘要。预算计量按本次选用的模型重算。

**修复调用。** 正常工具参数 repair 使用刚刚实际送出的有效上下文，加上失败调用信息。脱离主循环的 finish_step 兜底和 repair_pending 恢复从同一投影入口重建；不要直接把无限长的 checkpoint history 传给 provider。保留本次错误和生成有效参数所必需的结果，修复请求也要计入目标 schema。system 指令仅置于开头，后续历史按协议保留。若取不到关键原文，保留原有待处理语义，不让修复模型猜交付。

## 7. 存储、并发和回读

先核实原始消息的留存期和可寻址性。能够按稳定引用读出的不可变记录直接复用。若 checkpoint 可裁剪、provider 消息缺少 ID 或框架会先卸载正文，在工具完成或消息入图时先分配稳定 ID 并持久化可授权回读的内容。外部文件路径仅说明当前位置，文件版本可能已改变。需要精确回放时使用本次观测的归档或版本化 blob。长 stdout 可按保留策略截断，但必须记录原始长度、截断范围和不可回读范围。

建议在 Assistant 业务库添加以下表。时间字段格式沿用项目约定。tenant/owner 可通过现有 session 外键派生，但所有查询必须验证这层归属。

| 表 | 字段与约束 |
|---|---|
| context_history_items | thread_id、seq、session_id、step/unit 标识、message_id、group_id、kind、tool_call_id、source_version、payload_ref 或受限正文、digest、size、created_at。主键 (thread_id,seq)，唯一 (thread_id,message_id)。同一事件重放时复用记录 |
| context_compactions | id、thread_id、session_id、from_seq、through_seq、input_digest、policy_version、parent_id、summary_json、created_at。唯一 (thread_id,from_seq,through_seq,input_digest,policy_version)。仅插入校验成功的不可变结果 |
| context_compaction_heads | thread_id 主键、compaction_id、through_seq、revision、updated_at。首次插入或按旧 revision 条件更新，防止晚返回的摘要覆盖新版本 |

摘要调用在数据库事务外执行。取得输入区间和版本后请求模型，成功时在同一事务中插入摘要并比较更新 head。竞争失败重新读取获胜版本。只有已持久化、已获处理的连续前缀才能推进 through_seq，未决项不能跨越。确定性回退若仅缩短本次展示，无需推进语义摘要游标。恢复到旧 checkpoint 或分叉时，校验摘要覆盖的消息序列及 input_digest 与该 checkpoint 的历史前缀匹配；不匹配则沿 parent_id 查找最近匹配版本，缺失则从可用原始历史重建。新线程 frontier 从零开始，历史回放按稳定消息 ID 去重，不能以重试次数作为历史序号。

新增只读工具 context_history_read(ref, offset=0, limit=...) 或复用已经能提供同等保证的回读入口。返回 kind、范围单位、total、next_offset、版本、content、availability。按当前主体、session、unit、资源权限和撤销策略验证；禁止以模型提供的任意 thread_id 或路径直接取历史。一次回读限长，首轮保留真实返回，让模型先消费。已有业务交付优先使用 task_result_read、read_work_unit_result，工作区最新文件走 project_read。回读明确区分“当时观察到的内容”和“当前文件”。过期、权限撤销、版本变化分别返回类型化状态。原文随所属会话删除策略清理，日志仅记录指标和不可逆摘要值。

旧 checkpoint 中缺少类型标签的系统指令和用户输入默认保留。仅对能完整配对且已持久化的历史回合启用折叠。遇到框架留下的旧摘要或占位，保留来源类型并标记可回读程度；不能把这类消息登记为已恢复原文。

## 8. 代码拆分与实施顺序

建议在 src/artorias_server/runtime/context/ 下实现；沿用已有 store、模型适配和预算异常类型。目录名称可按项目惯例调整。

| 单元 | 职责与接口 |
|---|---|
| models.py、policy.py | 定义 ContextItem、HistoryGroup、Reference、SummaryDelta、BudgetProfile。声明角色规则块和类型优先级 |
| assembly.py | build_items(execution, snapshot, graph_state, mode) 构建有来源的条目。render 维护 system 顺序、角色和 tool_call_id。动态数据与可执行系统指令分开封装 |
| budget.py | estimate(request, profile) 返回两类额度及逐项贡献。操作最终渲染的工具列表。沿用原有字节配置并加入各模型 token 上限、输出预留、高低水位 |
| projection.py | 纯函数完成 ID 去重、完整回合分组、工具专用摘录、范围合并和历史选择。输入相同时输出稳定 |
| repository.py、summary.py | 历史写入、授权回读、摘要游标 CAS、调用结构化 provider 和校验。摘要失败可回退 |
| middleware.py | prepare_request(request, execution, purpose) 统一协调 normal、combine、repair。summary 调用仅做独立限额预检。支持 runtime 实际使用的异步路径 |
| 组装入口 | runtime/service.py 配置唯一压缩负责人；tasks/context.py 生成来源；work/general.py 提供角色和依赖；两个 repair 入口共享预算投影。保留原工具业务行为 |

1. **第一阶段，可独立上线。** 为真实请求增加只计量模式、分类指标和基线测试。将现有提示拆成具名块，投影 task/step/unit 快照并接好普通、combine 和 repair 三类请求。先做无损去重。验证捕获的最终载荷包含框架追加的系统提示与工具。
2. **第二阶段。** 加入原始记录和授权回读、完整回合保护、确定性工具折叠、双预算。处理框架内置摘要与文件卸载的顺序。如果框架没有可用禁用开关，用锁定版本提供的组装组件显式构建等价 agent，或在能访问原文的边界归档后指定唯一摘要负责者。验收以实际调用轨迹和恢复行为为准。
3. **第三阶段。** 加入有界的模型摘要、持久化与恢复、竞态处理。设置 off / deterministic / hybrid 开关。灰度时按 session 或 thread 固定策略版本。关闭 hybrid 后仍可读取已生成摘要和来源。
4. **切换前。** 确认最终发送前的预检覆盖所有绕开 agent 的直接模型调用；独立 planner 只进行请求计量。避免中间件顺序导致 repair 拿到完整未压缩历史，或二次计费同一次模型调用。

## 9. 自动化验收与可观测性

| 场景 | 必须断言 |
|---|---|
| 同一条约束多层继承、相似但不同的约束 | 同 ID、版本及相同有效载荷正文展示一次；局部限制、冲突版本仍可辨认 |
| source task 与当前 task、同一交付多路进入 | 以交付 ID 去重，两个不同 task 的历史不混淆，关联标签保留 |
| 同轮并行 3 个 tool call，只返回 2 个 | 不归档未闭合回合，不发送悬空 tool 消息；第三个结果回来后可整体处理 |
| 多次分页读取、文件随后改变 | 覆盖区间无虚假连续，原引用回读能恢复当时内容或报告不可用，当前版本明确区分 |
| 工具三次同错后授权、写入超时后重试 | 展示正确次数和最后错误，授权变化隔开；两次有副作用的调用都有独立记录 |
| 用户中途纠正、待审批、最新结果尚未消费 | 下一次决策仍能看到原始关键内容；投影不触发审批或重复执行 |
| DeepSeek、OpenAI、Anthropic 三类请求 | 通过测试适配器捕获最终消息和 schema，检查 system 位置、tool 配对、输出预留、字节和 token 硬限。真实 API 可另做小规模冒烟 |
| 摘要返回非法 JSON、伪造来源、超长、超时 | 有界重试或确定性降级，不推进无效 head，无递归模型调用 |
| 两个 worker 针对同一 checkpoint 重试 | head 单调，历史和产物无重复，可从旧 checkpoint 重建与已提交前缀匹配的投影 |
| child A、child B 并行及 root combine | thread 各自计量，直接依赖与汇总结论可回读，兄弟 unit 原始历史不泄露 |
| 普通参数修复、结束阶段修复、repair_pending | 保留关键证据和校验原因，完整计入 schema 开销，避免超限和非连续 system |
| 静态部分单独超限、provider 阈值偏差 | 结构化报告超限来源，最多一次更保守尝试，同一任务无无限 requeue |
| 授权撤销、会话删除、旧 checkpoint | 原引用权限校验有效，删除按策略传播，旧占位绝不标作原文 |

记录每次请求的 purpose、模型、角色、压缩前后 tokens/bytes、主要贡献类型、压缩策略与耗时、摘要模型调用数、回读次数、预算错误原因及完成状态。用固定目录分析、调查后写报告、执行失败后修复、并行子任务综合四套轨迹比较不开启、确定性、混合三种模式。上线门槛为硬限和消息协议断言全部通过，关键用户约束和交付引用零丢失，并记录任务完成率、平均调用数、压缩后回读成本和端到端耗时。只有语义摘要带来的后续节省或完成率改善覆盖其调用成本，才扩大 hybrid 使用范围。

## 10. 当前代码接入与配置

执行端实现位于 `src/artorias_server/runtime/compaction.py`，SQLite 自动建立 `context_compactions`。默认 `ARTORIAS_CONTEXT_COMPACTION=deterministic`，仅投影请求。设为 `hybrid` 可额外调用结构化摘要，摘要调用共享现有 work unit 的调用额度，每次 runtime 执行最多尝试一次。设为 `off` 仍校验硬预算。主执行图使用 Artorias 的压缩中间件，DeepAgents 的独立 subagent 仍沿用自己的配置。

工具调用的原始消息保存在已有 checkpoint。当前 `context_history_read` 支持本 thread 的 `project_read` 和 `project_read_many` 结果，回读时检查当前读取权限。批量回读要通过其中所有路径的权限检查。历史已过期或当前无权限时返回 unavailable。模型摘要按 session、thread、策略版本和源内容摘要复用，已提交结果不可覆盖。

`model_metadata` 按 provider 和 API 模型 ID 保存窗口、最大输出及可扩展的 JSON 能力。启动时幂等初始化 DeepSeek Pro、Flash 和旧 Flash 别名。推理档位、结构化输出和 prompt cache 是能力描述，当前预算同时读取窗口和最大输出。

`model_provider.tokens.count_input_tokens` 在本地对请求做分段估算，纳入系统提示、工具定义、结构化输出声明和消息协议开销。设置 `ARTORIAS_CONTEXT_MAX_INPUT_TOKENS` 可额外限制输入。字节仅供观测，除非显式设置 `ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES`。预算、高低水位及模式的配置见 `.env.example`。旧 task 快照、已有交付回读协议和用户原文继续适用。

新模型先通过 `ModelMetadataRepository.upsert(ModelMetadata(...))` 登记厂商确认的 `context_window_tokens` 和 `max_output_tokens`，然后将配置指向对应的 provider 和模型 ID。模型适配器将计算后的输出预算写入请求。Anthropic 和 DeepSeek Chat Completions 使用 `max_tokens`，OpenAI Chat Completions 使用 `max_completion_tokens`。

设计中的通用历史归档表和摘要 head、跨批滚动合成、按业务约束 ID 对 task/step/unit 的统一渲染，以及 provider 拒绝后的自动重发仍属于后续增强。当前阶段通过 checkpoint 保留原文，并按可验证的源内容复用摘要。
