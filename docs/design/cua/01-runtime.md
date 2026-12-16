# 阶段一 · 连续执行、等待与副作用核对

[返回总方案](README.md) · 进度：本地阶段一连续执行核心已实现，实机验收待完成。范围为本地 SQLite 的 Work Unit。下文明确区分当前行为和目标行为。

## 1A 已实现：短时挂起

现有设备唤醒依赖 gateway_commands 和带租约的领取路径。本地调度缺少该前提。保留 device_wait，单独实现 scheduler/waits.py，并复用 Work Unit 的 execution.boundary 和 resume_graph。

执行阶段可以单独调用 `wait_for_retry(seconds=5)`，参数必须是 1 到 300 的整数。它适用于短暂等待后重新查询，不负责定时委托、审批或判定命令是否成功。会话和规划不暴露这个工具。

```mermaid
sequenceDiagram
    participant A as Agent
    participant W as Worker
    participant S as SQLite
    participant Q as Scheduler
    A->>W: wait_for_retry
    W->>S: 同事务写入截止时间、挂起和事件
    W-->>Q: 释放 Worker
    Q->>S: claim 检查到期与租约
    S-->>Q: 恢复 ready 并保留回执
    Q->>W: 新 attempt 继续原图
    W->>S: 按 unit_id 和 call_id 读取回执
    W-->>A: elapsed 和 recheck_required
```

- 表 unit_timers 的主键为 (unit_id, call_id)，另存 run_id、seconds、due_ms 和 resumed_ms。按未完成截止时间建部分索引，按 run_id 清理。时间采用 UTC Unix 毫秒，休眠期间计时，系统时钟跳变可能导致提前或推迟唤醒。
- 工作单元从 running 进入 timer_waiting，清空当前 attempt 并保留图恢复标志。其他就绪单元可继续执行。到期扫描每次最多处理 32 条，跳过仍有持有者的单元。唤醒与更新回执在同一领取事务内完成。
- 重放相同调用时只读取回执。相同调用 ID 携带不同参数时拒绝。终态清理计时器。已有的审批、预算暂停和依赖关系仍控制实际领取。
- 观察 timer.waiting 和 timer.resumed 事件，前端显示“等待重试”。恢复后需要重新查询目标状态，等待本身不产生业务成功证据。

**验收与回退。** tests/test_general_execution.py 使用假时钟、真实 SQLite 和模型替身，覆盖提前领取、释放 Worker、重开数据库、继续原图、取消、参数类型及边界。运行 `python -m pytest -q tests/test_general_execution.py -k timer`。升级自动建表，回退前等所有 timer_waiting 完成或取消，旧版本无法唤醒该状态。此增量未启用 PostgreSQL 计时器。

## 1B 原设计：通用等待与后台进程

将已验证的等待模式抽象为 WaitCondition。共用 resource、run_id、unit_id、kind、correlation_id、deadline、resume_strategy 和状态。业务载荷分开存储，事件到达和到期扫描均按条件版本更新。迁移时先兼容读旧设备表，逐一切换写入方，旧等待清零后再移除兼容代码。

| 条件 | 唤醒来源 | 到期后的行为 |
|---|---|---|
| timer | 到达时间 | 重新查询 |
| device | 设备回执 | 核对命令投递状态 |
| process / download | 进程终态或下载回执 | 主动对账，未知则挂起 |
| resource | 租约释放 | 再次竞争资源 |
| UI / external | 可信事件或有限轮询 | 重新观察，超限交给用户 |
| approval | 对应请求的有效决定 | 过期不视为批准 |

将 tools/workspace_execution.py 的长轮询拆为 prepare、approve、start、park、reconcile。保留原 execution_id 和 plan_hash，独立 Runner 管理生命周期。进程记录关联执行 ID、所有者、启动标识、输出游标、超时、退出码、产物引用。禁止只凭 PID 重连或终止。事件早于挂起时在注册等待后重查结果，避免丢失通知。取消分别确认工作单元和真实进程状态。

## 1C 原设计：动作日志、资源和进度

- action_journal 持久化 action_id、任务层级、目标、参数摘要、意图键、风险、前后观察引用、预期效果、回执及时间。先记录 prepared，再授权和执行。执行回执与效果核验分栏。崩溃后 executing 进入 unknown，核对远端结果后决定完成、重试或人工处理。
- resource_leases 按设备和资源键互斥，包含 holder、递增代次和过期时间。续租失败时设备拒绝旧代次。统一申请顺序，等待资源期间不占 Worker，释放租约前确认正在执行的动作已停止。
- 组合限制模型调用、工具调用、GUI 动作、活跃时长、总时长、截图、恢复次数和费用。初始建议同一动作两次无变化强制观察，三次切换策略，多轮无里程碑则重新规划，超过上限暂停。区分进度缓慢和毫无进展。
- 对不可逆操作，权限范围、授权撤销和本地暂停入口必须先于执行开放。

**阶段出口。** 单 Worker 启动 30 分钟的转码，另一任务可执行，重启后核对原执行和产物，无重复进程。分别注入启动前、启动后未写回执、挂起后、收到回执未提交四种崩溃。测试资源抢占、撤权、取消竞态、失败回执及预算耗尽。此处为首批实施时的验收条件，最新状态见第二批实施记录。

## 2026-12-16 验证记录

本地执行 `python -m pytest -q tests services/memory/tests`，320 项通过、27 项跳过。跳过项不计入已验证能力。没有进行真实 macOS 操作、30 分钟转码或长时间稳定性测试。

## 2026-12-16 第二批实施记录

### 已落地的本地执行路径

1. `wait_conditions` 支持 process 和 resource 等类型化等待，按单元保存关联标识、截止时间、运行 ID。复用调度器的领取事务、timer_waiting 状态、图恢复和取消。旧 unit_timers 同时保留定时器回执，旧 device_waits 仍负责云端投递协议。通用条件在截止时重查，不认定业务成功。Runner 监管器每 500 毫秒查询持有资源的执行，已完成时保存回执并提前唤醒。
2. `run_python` / `run_command` 使用原批准的 execution_id、plan_hash，在本地 Work Unit 中查询后启动。后台执行中释放 Worker，同一执行 ID 多次恢复不会重复启动。长时间后台执行上限扩大到 3600 秒，其他执行器继续限制 300 秒。本地工作单元应单独调用命令工具，防止并发工具批次因挂起产生部分提交。
3. `resource_leases` 按设备和规范工作区根目录预约，记录持有者、递增代次、租约时间。过期不能自动抢占；已确认终止后释放。设备既有 flock 仍是文件和进程互斥的执行端保障。资源冲突时挂起单元。前台桌面租约、GPU 容量分配和设备端 CUA 代次校验随对应工具建设。
4. `action_journal` 在已有权限校验链路中记录工作单元副作用操作意图摘要、调用 ID、attempt、状态及回执摘要。等待审批或进程保留 waiting；正常返回为 returned，效果仍为 unverified；异常、中断、未知执行标记 unknown。实际回执继续保存在原执行记录、文件变更记录与事件中。文件写入的未知结果禁止按原调用盲目重放，命令使用 Runner 的原 ID 去重。GUI 观察引用、业务效果验证在阶段二接入。
5. `ExecutionGuard` 按工作单元和预算代次记录工具调用与活跃耗时。原有模型调用预算继续有效。相同工具 ID 的断点重放不新增工具调用计数。三个连续相同的读取结果会阻止下一次同样操作，允许查询其他目标、改变方案或报告阻塞。原有工具错误护栏仍负责异常。当前未实现 GUI 环境进度判定、动作数、截图和费用预算，因为对应数据源在后续阶段接入。
6. 权限仍由工作区、目录授权、代码和命令审批控制。新增本地步骤手动暂停，现有执行预算恢复入口可继续。暂停阻止之后的模型/工具调用和领取，已经启动的后台进程继续运行；停止任务由监管器取消原进程，不能视为自动撤销外部效果。

| 环境变量 | 默认 | 含义 |
|---|---:|---|
| ARTORIAS_UNIT_TOOL_CALLS | 256 | 每预算代次每单元的不同工具调用数 |
| ARTORIAS_UNIT_ACTIVE_SECONDS | 3600 | 每预算代次模型/工具处理累计秒数，等待不计入；并行调用累计 |
| ARTORIAS_UNIT_WALL_SECONDS | 86400 | 每预算代次从首个调用开始的自然流逝秒数 |
| ARTORIAS_WORK_ATTEMPT_CALLS | 24 | 原每次尝试模型调用限制 |

预算检查发生在调用边界，单次正在执行的工作受其独立超时约束。手动追加预算会切换代次。上述机制默认只用于本地执行路径，不变更云 Postgres 调度行为。

### 独立 Runner 与跨 Runtime 恢复

默认本机 DeviceRunner 仍在 Runtime 进程内运行。只重建图、工作单元和 Worker 时进程不受影响；Runtime 进程被杀死时，不能保证子进程仍可管理。若无法核实原 Runner 的终态，保存 unknown 并冻结其资源，禁止盲目重跑。

需要独立于 Runtime 生命周期执行的长任务，使用既有独立 Runner 部署（见 [本地执行设计](../execution/local_agent_execution.md)）。按设备、workspace、数据目录和 token 配置 Runner，使用单 worker 启动：

```sh
uv run uvicorn artorias_local_app.runner:create_app --factory --host 127.0.0.1 --port 8778
```

Runtime 的 ARTORIAS_RUNNER_ROUTES 中为对应工作区位置设置 `transport: "http"` 和 `local_background: true`，只允许回环地址。独立 Runner 数据目录应与本地文件操作的执行锁目录一致（本地数据目录下 workspace-runner），同时需要确保不会有另一 Runner 使用同一目录。该进程由用户独立启动和管理，登录自启动与生命周期管理在阶段三。重启 Runtime 时原 Runner 保留 execution_id/回执；若 Runner 本身也退出则保守标记 unknown。

### 本地管理 API

- GET /api/sessions/{sid}/actions 读取本会话最多 500 个动作元数据。
- POST /api/sessions/{sid}/execution-steps/{step_id}/pause 暂停后续调用，保留原已执行动作。现有 resume 接口用于继续。
- POST /api/sessions/{sid}/executions/{eid}/acknowledge-unknown 请求体为 `{"confirmed_process_stopped":true}`。仅在同一会话的未知执行中使用；由用户核对进程已停止和实际产物后释放资源，效果仍为 unknown，绝不触发重试。

Web 工具结果提供未知状态人工核对入口，Work Plan 卡片提供暂停入口。退出或回退前确保所有等待与执行已达终态，未知执行已人工处理。新表自动创建，无需清除历史 Task 或 Memory。

### 验证范围与尚未覆盖的目标

自动化测试用真实 SQLite、LangGraph、Scheduler、DeviceRunner 状态机和受控 launch 替身验证：等待期间领取其他任务、Runner 存活时 Runtime 重建、任务取消、同一执行 ID 只启动一次、租约代次、人工核对范围、预算暂停后继续、重复读取阻止及手动暂停。尚未运行真实 Mac 上 30 分钟转码、独立 HTTP Runner 进程级崩溃注入、任意 GUI 的外部副作用对账。阶段一核心本地长任务能力已落地，正式实机阶段出口仍需验证。通用设备、UI、外部事件等待接入与完整业务效果核验随相应模块继续推进。
