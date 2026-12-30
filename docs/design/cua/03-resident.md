# 阶段 C · Main Agent 常驻服务和事件驱动

[返回总方案](README.md) · 2026-12-18 · 本地与云端共用实现

主 Agent 常驻独立于 CUR。设备侧 CUR 后续有自己的任务队列和 Worker。常驻是 Main Agent 持续接收事件、创建或恢复任务并执行的能力，与部署位置无关。业务规则、事件匹配、持久化、入队与调度共用一套 Runtime；本地和云端仅在进程托管、认证、存储、设备事件来源上采用不同适配器。各部署的权威 Runtime 单独拥有规则与任务，不隐式跨库同步。

## 1. 本地部署与生命周期

```mermaid
flowchart TD
  UI["SwiftUI / Web（可断开）"] --> API["本地 HTTP API"]
  subgraph Service["launchd 托管服务"]
    API --> EI["Event Intake"] --> DB[("SQLite Main Queue")]
    L["Automation Scanner"] --> EI
    DB --> W["Main Scheduler / Worker"]
    W --> R["Memory / 通用工具 / Runner"]
    R --> DB
  end
  T["时间 / 文件 / 进程退出 / 运行终态"] --> L
```

- macOS 采用用户级 launchd。打开客户端遇到端口空闲时通过 resident 模块 bootstrap LaunchAgent；UI 退出不 terminate 服务。登录启动由用户在助理菜单中选择。显式停止通过 bootout 停止管理进程并取消登录启动。已有终端服务可连接，仍由原启动者管理。启动失败按 launchd 的 15 秒 throttle 重试，错误查看日志；尚无启动失败次数上限或系统通知。
- 服务保留仓库根目录、虚拟环境、.env、原 SQLite 和 Workspace 路径。日志位于 ~/Library/Logs/Artorias.log。SQLite 独占 Scheduler 锁沿用不变。
- 本地 API、调度器、自动化扫描、Runner、Memory 等在同一 Runtime 生命周期内，健康检查报告关键后台协程。CLI 监控协程与托管 Memory 子进程退出，退出服务以便 launchd 重启。旧的终端手动启动也能使用事件能力。
- 服务暂停是持久化的全局新任务领取开关。已开始的尝试可以继续至原有边界，已经挂起的单元等待恢复派发。此开关不终止子进程、不撤销权限。停止服务保存原运行状态，启动时沿用 Store.recover；未建立可恢复图的中断请求仍标为 interrupted。
- macOS 睡眠期间无法执行。恢复后定时规则按 UTC 时间检查并补跑。本轮不申请唤醒或阻止系统休眠。

## 2. 云端与本地共享事件驱动实现

公共 Event Intake 与部署事件能力注册表已接入；详细接口、路由与持久化语义见 [公共事件接入层](08-event-intake.md)。

```mermaid
flowchart TD
  U[用户消息 / API] --> E[公共 Event Intake]
  I[外部事件 / Profile 校验] --> E
  T[定时 /手动 / Run 和进程终态] --> A[公共 Automation Service]
  F[本地 / 远程 Workspace 文件快照] --> A
  A --> DB[(规则 / 事件 / 游标)]
  A --> E
  E --> IDB[(Inbox / Delivery)]
  E -->|创建或恢复 Run & Job| Q
  Q --> W[Main Scheduler / Worker / Runtime Loop]
  W -->|终态持久化| DB2[(Run / Execution / Task State)]
  DB2 --> T
  W -.按需委派，后续 CUR.-> C[设备 CUR Queue / Worker]
```

| 层 | 本地运行 | 云端运行 |
|---|---|---|
| 常驻进程 | launchd 或 CLI | Runtime 服务 / Worker 集群，独立于 API 和客户端 |
| 事件引擎 | artorias_runtime.event_intake + automations | 同一引擎，独立 EventProfile |
| 持久状态与任务队列 | SQLite | PostgreSQL（单机配置可用 SQLite） |
| 规则所有者 | 单机身份 | 认证 principal；每个用户独立 |
| 扫描者 | 本地 Runtime 生命周期 | 现有 maintenance 所有权机制，PG advisory lock 保证单一维护者；事务内再次去重 |
| 文件来源 | 本地 POSIX stat | Workspace Connector / 已连接 Device Agent；只收文件版本快照，不直接读取云 Runtime 宿主机目录 |
| 停用 | 单规则或本地全局暂停 | 用户只管理自己的规则，不允许暂停其他用户或集群 |
| 客户端关闭 | 不影响运行 | 不影响运行，也不依赖本地设备在线处理纯云任务 |

云端公开 API 将已认证用户身份传入私有 Runtime Command API，创建规则时校验源会话归属和工作区权限。每次派发重新校验，将 owner、工作区绑定、模型选择与 Run/Job 在同一事务写入。云端模型密钥按新会话的现有账户凭据选择机制解析；自动化不复制密钥或跳过审批。文件规则创建时连接器必须可用；掉线后规则保留并显示错误，恢复后重新观察快照。远端 I/O 在数据库事务外完成，并用扫描版本 CAS 防止过期快照覆盖。定时/终态与文件各自独立扫描，慢设备不阻塞定时触发。

### 事件类型

| 触发器 | 条件与事件键 |
|---|---|
| manual | 用户立即运行，request_key 幂等 |
| once | 带时区的固定日期时间，按该 UTC 时刻唯一 |
| daily / weekly | 时区、小时、分钟、周几，按实际计划时间唯一。休眠或服务离线错过多次合并补跑一次。DST 跳过不存在时间、重复时间取首次 |
| file | 已授权且连接器支持快照的 Workspace 中指定输入子目录及后缀；每轮结束后间隔 2 秒非递归扫描，可配置稳定等待。事件键为相对路径与 stat 版本指纹的 SHA-256 |
| process_exit | 绑定源会话中的指定 execution_id，只有已确认的退出码才触发一次。unknown、prepared 和无退出码的失败不触发 |
| event | 按部署允许的外部 event_type 与 topic 精确匹配；已接受事件持久化等待派发 |
| run_finished | 绑定源会话中的指定 run_id，进入 completed、failed、cancelled、interrupted 时触发一次 |

所有触发器可手动运行。同一规则已有未结束的 Run 时不会再次派发，时间事件保留待补状态。文件事件等待最新版本稳定后派发，未完成的中间版本不保证处理。规则停用立即阻止新事件创建，不取消已提交的 Run。重新启用可补跑。新运行创建独立会话，固定规则创建时的 Workspace 及读写限制、所选模型 ID 和推理配置。没有显式模型时沿用原缺省选择。触发规则不会预批准文件、命令或外部操作。

文件监听创建时将已有版本记为基线，后续新增/变化才触发；监听范围固定为工作区内单个非递归输入目录、最多 5000 项、指定后缀，不跟随符号链接，过滤隐藏文件与其他后缀。稳定判断依据设备、inode、大小、mtime、ctime 连续一致的时间。文件事件发生后仍可能改变，任务须使用原文件版本机制核验。建议独立输入目录与输出目录，规则会提示 Agent 将输出放在其他目录；尚未对任意外部程序写入输入目录做强制来源识别，因此需避免将相同后缀的产物重新写入监听目录。当前本地和远程设备端监听使用 POSIX 目录描述符，Windows 文件监听尚未适配。远端扫描是拉取快照而非设备主动推送；连接器未实现 file_event_snapshot（例如尚未适配的云存储）时明确返回不支持，不回退为 Runtime 本地路径。

### 持久化与事务

| 表 | 关键字段 |
|---|---|
| automation_rules | id、owner、trigger_kind、规则 JSON、workspace_id、access、selected_model、reasoning_level、enabled、next_fire、last_error、scan_revision |
| automation_files | rule_id + path 唯一、fingerprint、since；-1 表示基线或已投递 |
| automation_events | rule_id + event_key 唯一、payload、session_id、run_id；run_id 唯一 |
| local_runtime_control | 持久新任务派发开关 |
| sessions/messages/runs/jobs/run_workspace_bindings | 复用现有提交路径 Store.enqueue，事务内创建常规任务入口 |

扫描线程只做规则匹配、授权复查和入队，不调用模型。内部规则触发的事件记录、会话、普通 Run、Job 和触发游标在同一数据库事务提交（SQLite / PostgreSQL）；外部事件先持久化并冻结订阅投递目标，再独立事务派发；事务失败不留半个 Run。调度器正常领取并执行任务，回执通过现有 runs 状态与事件关联。进程退出和 Run 终态由已有持久化执行记录观察，禁止凭 PID 或临时通知推断结果。没有业务层增量查询游标，next_fire 仅是触发消费游标。升级将旧 local_automations / local_automation_events / local_automation_files 表事务内重命名并补齐 owner、trigger_kind、scan_revision，保留已有 ID、历史和基线。

## 3. 使用与接口

在 macOS 菜单「助理 → 常驻与自动化」或本地/云端 Web 设置进入 /automations。支持创建、立即运行、停用、重新启用、查看历史；全局派发暂停/恢复只在本地显示。需先建立会话并选择工作区、模型。编辑规则、规则删除、全局自动化列表分页和通知中心暂未实现。

| 鉴权 API（本地与云端） | 用途 |
|---|---|
| GET /api/automations | 规则列表 |
| POST /api/automations | 创建规则 |
| POST /api/automations/{id}/enabled | 启用或停用 |
| POST /api/automations/{id}/fire | request_key 手动触发 |
| GET /api/automations/{id}/events | 最近 100 个触发与运行状态 |
| GET /api/local/runtime（仅本地） | 全局派发状态 |
| POST /api/local/runtime/dispatch（仅本地） | enabled 布尔值切换派发 |
| GET /api/local/health（仅本地） | 关键 Worker 健康 |

本地旧 /api/local/automations 路由保留兼容；云端使用现有 API 认证与私有 Command API。

从仓库根目录使用现有虚拟环境启动或管理 launchd。命令仅适用 macOS，其他平台仍可通过原 CLI 常驻。

```sh
.venv/bin/python -m artorias_local_app.resident start
.venv/bin/python -m artorias_local_app.resident enable-login
.venv/bin/python -m artorias_local_app.resident disable-login
.venv/bin/python -m artorias_local_app.resident status
.venv/bin/python -m artorias_local_app.resident stop
```

## 4. 交付边界与后续

当前提供本地与云端共用的常驻事件驱动、持久化事件队列、每日/每周/一次/手动触发、文件版本监听、已知进程与运行终态触发，保留原 Task / Work Unit / Workspace 权限。这些能力无需 CUR。后续再扩展完整 cron 表达式、更多事件来源适配器、业务游标、第三方专用 webhook 签名入口、设备主动推送、云存储快照适配、集群规模下的事件扫描分片和退避、通知中心、原生文件事件和产物来源识别。

验收以 tests/test_resident_automation.py 为主，覆盖真实 SQLite、HTTP API、独立消费、100 次幂等、重启、补跑、暂停、文件稳定、撤权、事务故障和 launchd 命令替身。云端 PostgreSQL 实库与故障转移、macOS 真机登录、退出 UI、系统睡眠、launchd 崩溃拉起及 72 小时运行仍需验收。外部独立 Runner 的 30 分钟转码与进程崩溃测试仍按阶段一标准执行。

回退先停止或停用规则，核对在途 Run 和未知副作用，再停止 launchd 服务。保持新表及历史记录不删除，旧版不会消费自动化规则。若要回退到手动 CLI，先确认 launchd 已 bootout，避免同一 SQLite 存在两个 Scheduler。

## 5. 验证标准

- 本地与云端均通过同一用户 API 创建规则；断开客户端后，定时规则创建普通 Run，使用原 Scheduler 消费。
- 云端用户 A 无法查询、启停、手动触发 B 的规则或访问其派生 Run；工作区授权被撤销后不再派发。
- 对同一规则竞争扫描、重复触发和重启均不得重复创建 Run；本地旧表迁移保留历史与幂等键。
- 远端设备断线或慢响应不阻断纯云定时任务；远端工作区快照只通过授权连接器读取。
- 回归测试见 tests/test_shared_automations.py、tests/test_resident_automation.py、tests/test_cloud_commands.py、tests/test_device_gateway.py。实际 PostgreSQL 集群故障转移、macOS 真机长期常驻仍是上线前验收项。
