# Artorias 本地执行与云端部署拆分方案

分析基线为 `master` 提交 `addd876`。本文定义目标目录、部署边界与实施顺序。

## 1. 可实现性与范围

现有实现已具备本机 Runner、Workspace Connector、执行 DTO、Checkpoint Provider 和独立 Search HTTP 服务。第一步可以复用这些能力拆分入口，第二步再替换跨进程调用和任务恢复机制。代码包拆分、进程拆分和多副本扩容分别交付。

| 当前实现 | 可复用部分 | 改造重点 |
|---|---|---|
| `artorias_local_app/bootstrap.py` 与 `artorias_server/remote_app.py` | 两套装配已能注入 Workspace 和执行适配器 | 把 ASGI 生命周期中的 Scheduler 启停移到独立 Worker 入口，All-in-One 保留组合启动 |
| `api/app.py` 与 `application/service.py` | API 路径、Web 静态资源、SSE 事件和浏览器游标 | API 当前直接调用 `scheduler.cancel`，审批还访问 `scheduler.runtime.repo.search`。恢复端点直接调用 Work 仓储。提取应用用例与查询接口 |
| `storage/sqlite.py` 与 `scheduler/service.py` | 持久 Job、Work Unit、运行事件 | 领取、取消、恢复需要跨进程语义。当前启动时的全局恢复仅适用于单个调度进程 |
| `workspace/connectors/remote_device.py` | 已有远程 Connector 边界 | 补文件操作传输，处理同步 Workspace 接口与异步网络 I/O |
| `artorias_local_app/runner.py` 与 `artorias_device/tools/workspace_runner.py` | Runner HTTP 入口、`prepare/start/status/cancel`、`runner.sqlite` | 将 Runner 启动入口归入设备包，新增主动连接 Gateway 的客户端，以及文件操作回执 |
| `tasks/verification.py` 与 `api/app.py` | 变更和版本的业务校验 | 将直接查询 `blob_root` 后读本机路径的调用替换为按 Workspace、设备和版本取内容 |
| `services/memory` | 现有 HTTP API、独立索引库、部署与测试 | 迁移 Server 侧 Search 客户端和 Outbox 消费者的包归属，服务目录保持现状 |

## 2. 目录与依赖

| 包 | 职责和现有代码归属 | 独立运行形态 |
|---|---|---|
| `artorias_device` | 文件系统、沙箱、命令及 Python、设备 SQLite、Blob、目录授权、Runner 启动入口 | 用户后台进程，或云端镜像内 Runner |
| `artorias_device_gateway` | 设备发现和注册、连接、路由、指令派发与回执接收。拥有设备数据模型和仓储 | Gateway ASGI 服务 |
| `artorias_web` | 浏览器资源、交互和设备在线状态展示 | 由 API 托管或独立静态服务 |
| `artorias_api` | REST、SSE、认证入口、请求 DTO 和响应转换 | API + SSE ASGI 服务 |
| `artorias_runtime` | Scheduler、Worker、Agent loop、Task 规划与执行、模型适配、工具编排、上下文和 Checkpoint。包含 Runtime 侧 Search 集成 | Worker 进程，可独立扩容 |
| `artorias_shared` | 现有业务模型、ID、事件、Workspace 与执行契约、跨进程 DTO 和 Protocol | Python 库 |
| `artorias_local_app` | 装配 API、Scheduler、Runtime 与本机设备适配器 | 本地 All-in-One |
| `artorias_cloud_app` | 装配 API、Runtime、Gateway 的进程入口和远程连接器 | 同一发行版提供各服务入口，分别部署 |
| `services/memory` | 现有 Search 服务 | 保持现有独立部署 |

同一目标版本删除 `artorias_server` 包及其旧导入。API 拥有对外协议与读查询，Runtime 拥有执行状态迁移及其事务。共享包仅发布契约。两个装配入口负责选择具体实现。实施提交可以分批，发布验收覆盖下述两种拓扑。

依赖约束如下。

- API 路由依赖应用用例和查询接口。取消、审批、恢复等行为归入用例，各自只有一份状态推进实现。
- Runtime 依赖主库仓储、模型适配器和设备/Workspace 端口。Gateway 和设备包无需导入 DeepAgents 或 Runtime。
- 两个 App 包是装配入口，负责注入具体适配器。首版可用同一个 wheel 提供不同进程入口和容器启动命令，避免为了独立部署同时拆 Git 仓库。
- 启动时显式选择 local 或 cloud 配置。云端 API 进程仅启动 HTTP/SSE，Runtime 进程仅启动 Worker，Gateway 进程仅管理设备通道。数据库迁移由明确的发布入口执行。

## 3. 两种运行形态

```mermaid
flowchart LR
    W["Web"] --> A["API + SSE"]
    A --> P["Server 主库"]
    R["Scheduler + Runtime"] --> P
    R --> G["Device Gateway"]
    G --> P
    D["用户设备或云端 VM"] -->|"主动建连"| G
    R --> S["Search Service"]
```

| 交互 | All-in-One | Cloud |
|---|---|---|
| Web 到 API/SSE | 本机 HTTP/SSE | 云端 HTTP/SSE，按会话授权并支持游标续读 |
| API 提交和取消 | 直接调用同一应用用例 | API 调用 Runtime 内部 HTTP 命令。目标由主库持久化任务及取消请求，领取方处理取消 |
| Runtime 到 Workspace / Runner | 注入本机 Connector 和 Runner 对象 | 注入 Gateway 客户端。普通查询与短操作走有界的内部 HTTP RPC，长任务返回执行引用并查询或等待回执 |
| Gateway 到设备 | 本机直连适配器 | 设备主动建立 WebSocket，复用工具请求和回执模型 |
| Runtime 到 Search | 现有 Search 客户端和 Outbox | 同一接口 |

首版复用现有 Workspace 端口和执行 DTO。跨进程消息只传可序列化字段。至少关联 `request_id`、目标设备和 Workspace、操作类型、输入参数以及超时。涉及写入时传目标版本或既有审批计划标识。以小批操作替代逐文件远程调用。同步 Workspace 调用若位于异步事件循环，先在明确的线程边界执行同步适配器，再按实际瓶颈迁移到异步端口。

API 写入用户消息、Run 与 Job 要保留同一事务。取消和恢复以持久命令为准，进程内通知可以作为加速。SSE 从已提交事件读取，按会话维护可重放的顺序和去重边界。多写入者引入新的数据库后，验证游标不会跨过尚未提交的事件。

## 4. Gateway 和远程执行

1. 用户设备注册时建立用户与设备关系，上传可用能力和已授权 Workspace 标识。云端 VM 启动后运行同一 Runner，通过短期身份注册。云端 VM 的创建、卷挂载、回收由独立的云执行资源适配器承担。
2. Gateway 管理 `device_id → 当前连接`，按用户、Workspace 和设备归属校验路由。用户设备长期注册，云端 VM 的连接绑定到当前实例和有效期。同一 Workspace 可以在 VM 回收后绑定到新的实例。
3. Gateway 持久化待下发指令并派发。设备以请求 ID 记录接收、执行和完成状态。同一 ID 重投时返回已有状态或结果。设备重启时先核对进行中的副作用，再决定恢复、提交回执或标记待核对。
4. Runner 在本机执行目录解析、权限与版本校验，记录本机操作状态并回传回执。Gateway 持久化回执，随后在同一主库事务内记录可消费的唤醒信号，或由 Runtime 消费持久信号并原子推进 Job。收到相同回执时只推进一次。
5. 第一版复用现有 Runner 轮询，跑通完整闭环。后续在安全的工具等待边界保存 Checkpoint 和请求 ID，释放 Worker。恢复时先消费已有回执。设备离线、动作结果未知、任务取消与结果晚到分别处理。Gateway 多副本时，再增加跨副本路由和连接代次校验。

一般状态、摘要和回执走控制通道。大文件和 Blob 按引用在需要时取用。API 下载与验收统一使用内容读取端口，校验版本和权限。设备离线时可展示已同步历史，并将依赖本机文件字节的操作标记为暂不可用。

## 5. 首阶段只保留三个逻辑数据库

| 数据库 | 权威数据 |
|---|---|
| **Server 主库** | Session、Message、Task、Run、Job、Work、审批、事件、Workspace 目录、模型配置、服务端执行记录，以及已有文件变更三张表。Gateway 拥有专属设备、路由、指令及回执表，由其仓储管理，首阶段仍部署在同一主库。Runtime Checkpoint 在云端也归主库，可划独立 schema |
| **Search 库** | 现有索引和 Search 内部状态。Server 的索引 Outbox 仍留主库 |
| **Device Runner 库** | 已有本机 Job，后续加入文件副作用恢复日志和待回传回执，同一 Runner 可在用户设备或云端 VM 内使用。真实路径映射、目录授权和 Blob 留在执行端的受控存储 |

这里的 Gateway 独立存储是**数据所有权和仓储边界**。单独部署 Gateway 数据库将增加第四个物理库，留到确有隔离需求时实施。All-in-One 沿用 `app.sqlite`、`checkpoints.sqlite` 和 `runner.sqlite` 文件布局；同机调度期间使用独立的 SQLite 锁文件，用户已有数据可继续使用。表中三库是云端目标的逻辑数据边界。

文件日志拆分按前面确认的边界处理。云端查询继续走主库的 `workspace_operations`、`changes`、`resource_changes`，远程设备通过回执更新。设备本机日志用于崩溃恢复和重复投递处理。历史下载、内容验收和回滚按设备、Workspace 与版本路由，云端保留可查询元数据。VM 的持久 Workspace 及其 Blob 保存在云端卷或对象存储，回收 VM 前保障仍待同步的执行回执可恢复。

云端跨机器部署应把主库和 Checkpoint 适配到共享数据库。以 PostgreSQL 为建议，先验证 SQL 方言、迁移、JSON 查询、事件序号、事务和 Checkpoint 兼容。本地单机可继续用 SQLite 验证独立进程。扩成多个 Worker 之前，为 Job 领取增加所有权、租约与原子认领。恢复仅回收失效租约，旧执行者提交时需校验领取代次。

## 6. 目标部署与配置归属

本地用户启动一个 App。启动器管理一个包含 HTTP/SSE、Scheduler、协程 Worker、本机 Runner 的 Agent 主进程，并管理一个独立 Search 子进程。浏览器访问回环地址。Python 与命令执行按需创建子进程。启动器负责 Search 就绪探测、端口冲突、启动失败清理与退出回收，仅终止自己创建的进程。本地启动器已接入托管 Search，详见第 11 节。

Cloud 将 API/SSE、Runtime、Gateway 和 Search 分别部署。用户电脑和云端 VM 均主动连接 Gateway。Runtime 服务至少用两个独立进程验收；副本数由部署平台控制，每副本 Worker 并发度由 Runtime 设置。用户并发额度由共享调度存储约束，设备写入并发度由执行端约束。本地默认一个 Runtime 实例，复用相同的状态机和故障恢复规则。

## 7. 改造顺序和交付条件

| 顺序 | 开发内容 | 可执行验收 |
|---|---|---|
| 1. 包归属与装配 | 拆出 API、SSE、模型配置路由、Runtime 和 Cloud 装配包。API 通过共享命令契约提交、审批、恢复、取消。逐个迁出剩余读查询和设备内容访问 | 构建 wheel，检查 SQL 和 Web 资源，启动本地入口，测试已有 API、审批和 Workspace；检查依赖方向 |
| 2. 独立进程和主库 | API 通过内部控制客户端调用 Runtime，使用稳定用户身份和请求幂等键；新增 API 与 Worker 独立入口。迁移集中在发布时执行。Cloud 使用 PostgreSQL 和共享 Checkpoint，本地保留 SQLite。持久事件驱动 SSE 重放 | 从不同 API 实例重复提交同一消息，只生成一个 Run；其中一个进程退出后从原游标继续读取；API 进程不启动 Worker |
| 3. Runtime 多副本 | 同时覆盖普通 Job 和 Work Unit 调度。以事务领取就绪 Job；保存 owner、租约到期时间、递增 attempt。续租、Checkpoint 发布、终态提交均校验所有权与代次。撤掉每个副本启动时全局 recover。用共享库时间比较租约；取消请求持久化，由持有者消费 | 两个进程同时领取独立 Unit；启动 B 不影响 A 的活跃租约；强制终止 A 后 B 接手；拒绝迟到的旧 attempt；依赖完成后综合 Job 唯一 |
| 4. Gateway 和设备 | 设备主动建连，绑定用户、设备、Workspace、连接代次。Gateway 持久投递，设备记录操作和结果，回执唤醒 Runtime。设备侧移入 Runner 入口。文件和 Blob 经版本化内容端口路由 | 断网重连、重发回执、Gateway 重启、审批后换 Worker；跨用户访问被拒绝；用户设备及挂卷 VM 都支持修改与回滚 |
| 5. 两种发行形态 | local_app 负责本机所有受管进程；cloud_app 为各服务分别装配端口。补部署清单、运行手册和升级检查 | 从干净安装启动本地 App 并关闭，无残留受管进程；云端双 Runtime 故障注入后可继续执行，验证 SSE、审批、回滚与搜索同步 |

### 故障语义与事务边界

- 创建用户消息、Run、Job、Workspace 快照和接收事件在同一主库事务提交。所有副本按同一请求键返回同一 Run。
- Unit 的业务 ID 和外部操作 ID 在接管时保持稳定。一次成功提交同时持久化结果、解除下游依赖并幂等创建综合 Job。租约失效的 Worker 无权覆盖新执行结果。
- 等待设备或审批前保存工具调用 ID、等待条件和可跨副本加载的 Checkpoint 引用。回执与等待登记可任意先到；事务内核对已到达回执，后台定期扫描可唤醒记录。重复回执只消费一次。
- 对能核实效果的设备写入，按操作 ID 和目标版本去重。任意 Shell 命令在执行后、回执落库前崩溃可能留下未知结果，恢复时展示待核对并禁止自动重放。接口保证单次有效结果提交。
- 发布前对 Search Outbox、执行回收器及索引同步分别验证多消费者竞争或设立带租约的单一消费者。副本失效后允许其他实例接管。

### 第一批拆包进度

已迁移 API/SSE、模型目录 HTTP 路由、Runtime 业务包和原远程装配，移除旧包导入。API 的任务验收及暂停恢复调用 Runtime 命令端口。本批保留现有单实例远程组合入口；独立服务入口、查询侧解耦、远程命令适配器、本地 Search 进程托管、Gateway 和跨节点租约按上表继续实施。Cloud 多实例为目标版本的发布条件。

## 8. 剩余工作的优先级与推进记录

| 优先级 | 交付顺序 | 依赖与验收 |
|---|---|---|
| P0 | 先打通同机 API/Runtime 独立进程 | 已提供独立 ASGI 工厂、内部服务凭证、六个命令的 HTTP 适配器、本地直调适配器。两进程共享同机 SQLite；浏览器到 API 继续使用原本机身份机制。 |
| P0 | 再建立共享事务存储、迁移入口、Checkpoint 和有租约的调度 | 云端多实例的前置条件。将 SQLite 方言隔离，用两个独立数据库连接验证原子领取、租约过期、晚到提交、独立 Unit 并行和唯一综合。处理取消、审批、Outbox 和启动恢复，实测杀死持有者。 |
| P0 | 云端用户身份与资源隔离 | API/Runtime 传递经过认证的主体，仓储查询及 SSE 按用户限定。解决跨 API 副本认证与游标续读。与共享存储可并行开发，完成后才对公网开放。 |
| P1 | 设备 Gateway、内容读取接口及本机 Runner | 依赖用户和 Workspace 绑定。先完成单设备文件、执行和回执闭环，再做重连去重、跨网关路由、云端 VM 挂卷与回收。 |
| P1 | 本地 App 托管 Search 与生命周期 | 可与云端开发并行。验证首次运行、启动失败清理、退出回收与外部 Search 配置。 |
| P2 | 发布清单和双模式端到端验收 | 本机安装启动、共享库双 Runtime 故障注入、设备回执与 SSE 重放全部通过后发布。 |

本轮将 API 的六项 Runtime 命令接入内部 HTTP。提交消息沿用业务请求键，恢复 Work Step 在同一事务写入追加额度、恢复事件与请求回执；相同键与相同参数重试返回原结果，参数冲突返回 409。客户端遇到连接中断时报告未确认，避免自动重复创建会话。公共 API 的只读查询暂时直接读同机主库，独立 Runtime 仍有启动全局恢复逻辑。本机两种启动入口在执行恢复前，均对同一主库对应的独立 SQLite 锁文件取得写事务；已有持有者时拒绝第二个 Runtime 启动，进程退出后锁自动释放。API 不取锁。跨节点多实例将使用逐 Job 租约。

## 9. P0 实施进度与上线边界

| 项目 | 本次实现 | 剩余验收 |
|---|---|---|
| 并发调度 | 独立 Runtime 工厂可选择同机多进程。数据库事务内领取普通 Job / Unit，持久化唯一执行令牌和数据库时间的到期值。默认租期 60 秒，每 20 秒续约。主库写事务起止校验令牌，Checkpoint 表有连接级写入保护。多个 Runtime 共享锁与单实例模式互斥 | 跨节点共享事务数据库、方言迁移和真实多节点故障验收 |
| 失联与取消 | 每次领取前回收已过期的领取记录。已提交 Unit 结果可恢复，已开始有副作用且缺少提交的 Unit 转待核对的失败记录。未安装计划的根 Run 可重新规划，已安装任务计划可续跑，中断的聊天保留人工核对。取消撤销租约并在同一事务写事件 | 设备侧操作回执与网关断线恢复另见设备阶段 |
| 身份与资源归属 | 共用主库中的 session_owners。API 和 Runtime 各自验证用户凭证，Runtime 另验证内部服务凭证。会话列表、历史和 SSE 按归属查询，Run 通过所属 Session 授权，审批及恢复同时限定资源和 Session。创建 Session 和绑定用户默认云工作空间在同一事务 | 独立浏览器登录、设备配对授权、管理员和用户配置管理；当前多用户入口只开放已支持的 JSON/SSE 接口 |
| 运行时工作空间 | 路由按用户生成唯一位置，每个用户的会话默认共享该用户的个人空间。文件访问限制在当前绑定；命令和 Python 禁止额外宿主目录。管理员为不同位置配置独立 Runner 和卷 | 已知身份的真实设备与云 VM 隔离测试 |

验证覆盖双 Runtime 进程与独立 API、终止领取者后由另一实例接手、拒绝过期业务和 Checkpoint 写入、跨实例取消、重复交付，以及两个用户对消息、SSE、工作空间和运行控制的隔离。测试中可直接使租约过期以免等待 60 秒。Search Outbox 与 Runner 启动核对使用独立的单主维护锁，正常领取与维护职责分离。本地 All-in-One 默认采用原单实例执行策略。

## 10. API 无状态化与 PostgreSQL 主库迁移进度

多用户 API 的会话列表、Workspace、时间线、按 Run 翻页和 SSE 事件源均通过已认证的 Runtime 查询接口读取。API 进程仅保留 HTTP 连接池与身份配置，可单独部署在其他主机。Runtime 在读取每一页数据时校验用户与 Session 的归属，时间线详情还校验 Run 所属 Session。读快照由 Store 提供。SSE 在发出响应头之前读取第一页以确认权限，此后按游标批量读取；重连时使用查询参数 after 和 Last-Event-ID 中较大的值。

PostgreSQL 发布命令 artorias-migrate-postgres 执行 001_core.sql 和 002_tasks_and_units.sql，建立会话、用户归属、消息、Run、Job、租约、事件、Task、Step、验收、Work Unit、依赖与执行回执表。迁移使用事务级 advisory lock 串行化发布，记录已安装脚本和内容摘要。同一 Session 的事件先锁定 Session 行，再分配事件序号；其他 Session 可独立写入。该约束使已提交的后续事件不会遮蔽尚未提交的较低序号。真实 PostgreSQL 实例的双连接测试覆盖重复迁移、摘要冲突和跨事务事件可见顺序。

当前 SQLite 调度仍承担真实业务流量。跨节点 Runtime 的下一批工作依次是补齐 Workspace、权限、模型与 Search Outbox 等业务表，接入 PostgreSQL 事务仓储及抢占查询，将 Checkpoint 发布与租约绑定，然后以两个独立节点执行故障注入。只设置迁移命令的连接串不会切换 Runtime 数据后端。

## 11. P1 与 P2 实施记录

| 场景 | 已接入的运行链路 | 持久化与恢复 |
|---|---|---|
| 云端执行本地或 VM 工具 | Runtime 按工作空间位置路由到 Gateway，设备以独立凭证主动轮询。工作空间文件访问、Runner prepare/start/status/cancel 使用同一设备通道 | Gateway 在主库保存按位置隔离的命令、回执和在线时间。设备在 runner.sqlite 记录请求摘要、执行结果及回执确认状态，重连后补发 |
| 工作区变更 | 设备维护原始文件和 Blob，主库保存变更索引。API 按用户、Session 和变更查询版本，下载时校验 SHA-256，回滚路由到原工作区 | 文件与设备日志需同时挂持久卷。不确定的副作用交给用户核对 |
| 本地安装 | App 托管一个独立 Search 进程，也可连接已有 Search。其余本机组件进程内调用 | 启动探测、退出回收及设备重启后的版本恢复有独立测试 |
| 分进程发行 | deploy/cloud 提供 Linux 同机双 Runtime 清单、内部请求负载均衡、配置初始化和独立设备运行说明 | 自动化测试覆盖同机双进程接管、用户隔离、SSE 续读和设备回执；多宿主机 PostgreSQL 运行时及云厂商 VM 生命周期仍待实现 |

设备接入采用管理员预配置位置与工作空间。一条文件工具调用等待回执最多 20 秒，超时后可按请求标识核对结果。跨节点调度、长期设备离线时自动挂起并唤醒 Job、网关数据保留策略和设备自助配对是后续发布项。当前可运行范围和配置样例见[部署手册](../../../deploy/cloud/README.md)。

## 12. 设备离线续跑与 PostgreSQL 执行后端

设备通道为工具调用生成稳定的请求标识，在主库保存指令与最终回执。图停在工具节点时保存 Checkpoint，调度事务将 Run 或 Work Unit 标记为 device_waiting。后续领取发现已提交回执或达到等待截止时间时，原工作重新入队。下一 Worker 从同一图 Checkpoint 恢复，重入工具会消费已保存的回执。脚本或命令已开始时，设备按执行 ID 汇报最终状态。取消会阻止尚未投递的命令，已交付但未确认的副作用需核对。

跨宿主机配置使用同一个 PostgreSQL 数据库和 artorias_runtime schema。会话、任务、租约、审批、事件、搜索 Outbox、设备收件箱及 Checkpoint 共享事务存储。业务写入沿用原仓储并通过 PostgreSQL 事务锁保持串行语义，图 Checkpoint 在写事务中校验 Runtime 租约。各宿主机可独立执行模型与工具，设备 SQLite 和 Blob 仍归设备。SQLite 同机和本地 All-in-One 入口继续可用。启用方法见[拆分部署手册](../../../deploy/cloud/README.md)。
