# Artorias 本地 Agent、云端 Agent 与设备注册

**产品与技术评审稿**

当前已实现云端 Web 注册与会话、本地网页配对与 Device 后台连接、本机目录发布和个人 Provider 凭证配置。设备撤销与凭证轮换留待后续实现。

本地网页通过左下角账户弹窗注册或登录，本地服务代理到已配置的云端。登录后在「设备管理」确认绑定设备，由本地服务申请短期票据并用 verifier 兑换设备凭证。云端账号令牌留在本地服务内存中，浏览器使用本地会话。设备凭证与目录绝对路径保存在本机权限为 `0600` 的设备配置中，工作空间发布仅传入目录名称、ID 和访问级别。设备连接随本地进程运行，启动和停止设置跨重启保留。

本期云端交付聚焦本地 Device 和 Workspace 自助注册，以及从已有云端会话入口绑定并使用该 Workspace。管理员模型目录属于本地 Agent 的产品约束，可独立交付。本期设备注册只读取本地已有的设备与 Workspace 信息。

## 用户如何选择运行方式

Artorias 提供本地 Agent 和云端 Agent。界面可以使用相同的聊天与 Workspace 组件，用户通过当前连接的入口选择 Runtime 所在位置。

| | 本地 Agent | 云端 Agent |
| --- | --- | --- |
| Runtime、Agent Loop、Task 和调度 | 在用户机器上运行 | 在 Artorias 云端运行 |
| 模型请求 | 本机持用户配置的 Provider API Key 访问模型厂商 | 用户在云端账户内配置受支持 Provider 的调用凭证，云端 Runtime 使用本次请求所属用户的凭证 |
| 文件、Python 和命令工具 | 由本机设备实现通过进程内调用执行 | 通过 Gateway 将工具调用送到用户已注册的 Device 并在该主机执行。未来可以路由到分配给用户的云端主机，首版提供用户主机路径 |
| 开始使用的条件 | 启动应用，配置至少一个受支持 Provider 的 API Key，选择本机 Workspace。免注册 | 注册或登录云端账户，并配置至少一个受支持 Provider 的调用凭证。要用本机文件时，至少完成一台 Device 注册和一个 Workspace 授权 |
| 会话和任务数据 | 由本地数据目录持久化 | 由云端 Runtime 持久化 |

本地模式的交付标准是任务规划、执行、文件、事件、检查点和任务检索均可由本机承载，模型调用直接走用户配置的厂商。产品默认应装配本机搜索或随应用启动在回环地址的 Search。应用配置模型密钥和选择目录的流程无需连到 Artorias 云端。

### 本地首次使用

1. 启动 Artorias 后进入本地聊天页面。初次使用可以从「模型设置」选择内置 Provider，输入该 Provider 的 API Key。
2. 会话中的可选模型为「管理员发布并启用的模型」与「用户已配置 API Key 的 Provider」的交集。同一 Provider 有多个可选模型时，用户可选择其一，并在模型允许的档位中设置思考程度。没有可用模型时，界面引导补全 Key。
3. 在输入框下选择「添加工作空间」。本机打开系统目录选择器，用户选择或创建目录，完成当前本地会话的绑定。之后由本地 Runtime 调度工具。

### 从本地应用注册设备到云端

1. 用户在本地应用的左下角头像打开账户弹窗。新用户填写用户名、邮箱和密码完成注册，随后在弹窗登录。
2. 用户在「设置 → 设备管理」选择「绑定此设备」。云端返回设备 ID、位置 ID 和设备专用凭证。本机 Device 主动连接 Gateway，云端设备列表显示在线状态。
3. 用户从已有本地 Workspace 选出希望发布的目录，也可以新选一个目录。每个目录分别确认只读或读写。Device 保存授权并上报目录的可见名称、远程标识和权限。云端登记成功后，该 Workspace 就可供云端会话选择。
4. 用户在浏览器登录同一云端账户，在「模型设置」添加受支持 Provider 的调用凭证，然后新建**云端会话**，选择「我的 Mac → 已登记的 Workspace」后发消息。用户可以先注册设备和目录，也可以先配置模型凭证。两者在实际执行远程 Workspace 任务前备齐。云端负责规划、调用模型和调度，本机 Device 执行文件和命令工具。若 Device 离线，页面展示该设备和等待状态。任务到达派发条件后再经原绑定执行。

注册设备和发布 Workspace 可以一起完成，界面分别显示成功状态，便于重试。词汇上，本地「已添加」表示本机可用，云端「已登记」表示云端账户下可选，「在线」表示 Device 当前能接收指令。已有本地会话留在本地应用，已有云端会话继续出现在云端页面。云端账户关联的交付范围是设备和 Workspace，本地和云端模型凭证分别配置。账户关联的导入内容限于设备和 Workspace 元数据。

```mermaid
sequenceDiagram
    actor U as 用户
    participant L as 本地应用及 Device
    participant A as Cloud API
    participant B as 云端网页
    participant R as Cloud Runtime
    participant G as Gateway
    U->>L: 选择注册或登录云端账号
    L->>B: 打开云端登录和设备确认页面
    U->>B: 确认账户及本机设备
    L->>A: 兑换一次性绑定凭据
    A-->>L: 返回设备标识及设备凭证
    L->>G: 建立 WSS
    U->>L: 选择要登记的目录及访问级别
    L->>L: 保存本机目录授权
    L->>A: 发布 Workspace 元数据
    U->>B: 设置云端 Provider 凭证，创建会话并选择 Workspace
    B->>R: 经 Cloud API 提交消息
    R->>G: 派发已绑定设备的工具调用
    G->>L: 推送工具调用
    L-->>G: 本机执行并回传回执
    R-->>B: 经 Cloud API 和 SSE 交付结果
```

## 技术落地

### 管理员模型目录和用户密钥

当前本地设置可增删 Provider 和模型，`model_provider` 同时存 Provider 配置和 Key，`model_metadata` 存模型协议、能力及窗口。Runtime 创建模型时使用这两份数据，结构化调用和上下文预算也读取模型能力。因此，模型元数据属于受管理的运行契约。 [本地模型管理接口](../../../src/artorias_api/catalog_api.py) · [模型元数据](../../../src/artorias_runtime/model_provider/metadata.py) · [模型创建](../../../src/artorias_runtime/model_provider/factory.py)

| 数据 | 写入方 | 首版做法 |
| --- | --- | --- |
| Provider 目录 | Artorias 管理员 | 维护稳定 `provider_id`、名称、API 地址和支持范围。首版随应用发布版本化目录，本地可离线加载 |
| 模型目录 | Artorias 管理员 | 每个模型关联 Provider，保存稳定 `model_id`、厂商模型名、协议、上下文窗口、输出上限、推理档位、正文结构化模式、工具 strict 支持和启用状态。发布前检查 Runtime 关键能力 |
| 本地 API Key | 本机用户 | 以 `provider_id` 为索引存到本机凭证存储，macOS 优先使用 Keychain。界面显示配置状态及设置和清除入口。目录分发、云端设备注册和 Workspace 请求均无需发送 Key |
| 云端调用凭证 | 云端账户所有者 | 在云端模型设置中为受支持 Provider 单独登记，以 `(user_id, provider_id)` 唯一定位。凭证加密保存，部署密钥与数据库分开管理。接口只返回配置状态及更新时间 |
| 会话模型偏好 | 对应环境的用户 | 保存所选 `model_id` 和允许的思考档位。模型列表按启用状态及 Provider Key 过滤。Runtime 在发起规划和执行前再次检查目录项、所属 Provider 的凭证与能力 |

本地 UI 移除普通用户对 Provider 和模型元数据的写入入口，保留设置和更换 API Key、选模型和思考档位。旧 API 也停止接受普通用户写入目录，避免绕过 UI。选中的模型下线、Key 被移除或能力不够时，在本轮启动前说明原因并要求用户重新选择。厂商端返回认证失败时提示更新 Key。「已配置」表示本机存在凭证，实际权限由厂商确认。

首版可复用已有表作为版本化目录和兼容迁移入口，读取时将管理员元数据与用户凭证分开。迁移按稳定 Provider 标识保留可对应的 Key 和会话选项。历史自定义条目留存备查，匹配到已发布目录后才恢复为可选。运行期的模型选择校验部署在服务端，UI 和直接 API 使用同一套规则。本地 Runtime 的默认模型和环境变量配置也遵循同一份目录，禁止通过环境变量启用未发布的模型。

Cloud API 从认证会话取得 `user_id`，Runtime 在后台执行或恢复时从 Run 所属的 Session 解析账户。规划、Agent Loop、修复和最终汇总都使用该账户为所选 Provider 配置的凭证。界面和服务端按「云端管理员已启用的模型 + 当前账户已登记的 Provider 凭证」过滤。如果凭证缺失、已删除或被厂商拒绝，提示到云端模型设置补录或更新。用户请求的凭证解析禁止回退到部署级默认 Key 或其他账户的 Key。凭证明文只交给模型厂商调用层，任务快照、事件和设备派发只携带必要的标识。设备注册、Workspace 登记和账户设置可以在模型凭证尚未配置时完成。

### 账户归属与设备凭证

- **本地安装。** 本机生成持久的 `installation_id`，在回环接口下使用已打开的本地用户环境。免注册时可以继续使用现有本地所有者和数据目录。首次云端登录只建立「本地安装 → 云端账户 → 已注册设备」关联。退出云端登录时，本地凭证、Workspace、会话和历史仍由本机管理。
- **云端账户。** Cloud API 自己处理注册和登录，生成稳定的 `users.id`。注册完成即可登录使用。登录后的浏览器凭证用于同源 JSON API 和 SSE。OIDC 可在后续增加外部身份映射。
- **设备配对。** 本地应用启动短期配对，浏览器展示云端服务和设备信息，用户确认。设备使用一次性凭据换取 `device_id`、`location_id` 或对应映射，以及具限定权限的 Gateway token。配对凭据有过期时间，服务端在事务中一次性消费。设备凭证可以轮换和撤销，服务端保存摘要，Mac 使用本机凭证存储。浏览器登录状态、厂商 Key、设备凭证与内部 Runtime 服务凭证各有独立作用。
- **撤销与退出。** 「退出云端账号」结束网页登录状态。「解除设备绑定」撤销该安装的云端凭证和未来派发权限。已投递操作保留回执供核对，待投递命令停止派发。重新绑定到不同账户时，由用户明确确认并重新选择发布目录。

账户资料只需一张 `users` 表，字段为 `id`、`username`、`username_key`、`email`、`password_hash`、`created_at`。服务端在写入前规范化用户名和邮箱，并以唯一约束处理并发重复注册。首版密码使用标准库 scrypt 生成带盐的哈希。用户名与邮箱用于登录和展示，持久归属统一使用 `id`。配对、设备凭证及用户的模型凭证使用各自的记录，避免把设备列表或 API Key 塞进用户表。 [OWASP 密码存储指南](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)

### 用现有会话归属隔离 Agent 数据

**可以沿用现有运行表结构。** 云端在创建 Session 的同一事务写入 `session_owners(session, principal)`，其中 `principal` 保存 `users.id`。现有 Task、Run、消息、事件、检查点和执行记录继续使用它们原有的 Session 或 Run 关联。改动集中在云端认证和资源访问边界。

| 入口 | 校验方式 |
| --- | --- |
| 会话列表、消息、时间线和 SSE | 按当前用户过滤会话列表。打开会话、订阅 SSE 或续读游标前检查 `session_owners` |
| Task、Step、Run、审批、执行记录、日志和产物 | 如果请求只给资源 ID，服务端沿 `资源 → Run / Session → session_owners` 查明归属。请求同时提供几个 ID 时，还要确认它们属于同一链路。未来新增读写接口复用同一授权检查 |
| Workspace 和 Device | 独立核验设备及目录归属。用户拥有会话时，仍需具备目标工作空间的授权。Gateway 及 Device 继续核验位置和本机权限 |
| Search 与后台执行 | Task 检索沿用以 Session 为分区的索引，用户搜索入口只能查询其有权访问的 Session。调度器领取内部 Run 后从其 Session 恢复用户主体及模型凭证 |

目前 `UserCommands` 已包含 `require_session`、`require_run` 和按所有者列出会话的实现，可作为改造起点。仍需审计所有新暴露的资源接口，以及公共 API 到 Runtime 的用户身份传递。对旧的静态账号，只有通过明确的账号映射或迁移流程才能认领历史会话。缺少归属的会话默认无法通过云端用户接口读取。 [用户资源检查](../../../src/artorias_runtime/application/user_sessions.py) · [Runtime API 认证](../../../src/artorias_runtime/application/http.py) · [Task 召回分区](../../../src/artorias_runtime/integrations/search/tasks/recall.py)

### Workspace 登记与 Runtime 路由

1. **设备端保存真实路径和授权。** 用户在本机逐个授权。设备记录 `workspace_id → canonical_root、access、revision`。选择目录时复用现有原生能力，文件和 Runner 执行时读取同一份授权记录。首版对每个云端账户和设备关联维护明确的远程 ID 映射，本地既有 Workspace ID 仍能用于本地会话。
2. **云端保存目录元数据。** Device 登录后上报标识、名称、权限和授权版本，真实绝对路径留在本机。API 从认证凭证取得设备归属并验证版本，登记可重试。目录的移动、降权或撤销先更新设备授权。设备重新上线后补发元数据，云端状态跟进。
3. **使用现有工具路由。** Cloud Runtime 按用户、会话和 Workspace 绑定解析 Device。动态查找 Gateway 位置与连接器，继续使用 `WorkspaceFilesPort`、`WorkspaceRunnerPort` 和已实现的 WSS 邮箱。Device 以远程 Workspace ID 找本机根目录，并检查路径、读写权限和执行模式。All-in-One 组合根继续用进程内设备实现。后续托管云主机同样可通过位置目录接入。
4. **保持执行范围稳定。** 用户在新云端会话选择 Workspace 时建立绑定。正在运行的任务按已持久化的绑定执行。撤销后拒绝新派发，设备在每次执行前复查权限。断线可继续使用现有挂起与回执恢复机制。

| 落点 | 改造任务 |
| --- | --- |
| Local App / Web | 本地免登启动、Key 管理与模型选择、云端账户入口、注册设备和发布目录显示。Cloud 挂载聊天 Web UI，并提供登录和账户资源管理 |
| Cloud API / Runtime | 账户与配对接口、设备列表和状态、Workspace 登记和撤销、动态设备目录和路由。会话与 SSE 保留账户隔离 |
| Gateway / Device | Gateway 使用动态设备凭证做握手和撤销检查。Device 保存凭证和目录授权。复用现有命令、回执和 WebSocket 传输 |
| 搜索、Task 和数据 | 本地部署默认使用本机检索。两种 Runtime 各自持有会话、Task、检查点和事件，复用本机或云端自己的存储装配 |

当前 Cloud 多用户 API 与本地聊天 Web UI 分开装配，云端还需把 Web UI 接入账户认证。设备路径仍由本机配置加载，Workspace 注册要把这一来源演进为本机可管理的授权存储。 [Cloud API](../../../src/artorias_cloud_app/api.py) · [本地装配](../../../src/artorias_local_app/bootstrap.py) · [设备 Runner 绑定](../../../src/artorias_device/configured_runner.py) · [Gateway WebSocket](gateway_websocket.md)

## 验收与评审项

1. **本地产品验收。** Artorias 云端不可达时，用户能从本地启动页面进入、配置厂商 Key、选择模型和目录，并完成一轮真实任务。网络调用由模型请求产生。没有 Key 的 Provider 的模型在 UI 和直接 API 都不可用，用户无法改模型能力元数据。
2. **本期云端验收。** 在「Mac 本地应用 + 单台 Linux VM」中从本地发起云端注册或登录，注册 Device，再显式登记一个目录。用户可以在云端浏览器新建会话，选中此目录并通过 Gateway 实际读写 Mac 文件。部署方无需逐用户编辑路由或 Workspace JSON。验证缺少云端 Provider 凭证时可登记设备和目录，发送模型请求时会引导配置。两个账户使用同一 Provider 时各自使用自己的凭证。本地已有 Key 也要在云端单独登记。
3. **边界与恢复。** 创建两个独立账号，交叉测试双方资源 ID 和旧 SSE 游标。 验证另一账户无法读取设备、Workspace 或 SSE，撤销凭证后设备不能接收新命令，降为只读后写入被拒绝。设备重连后可继续使用原绑定。已有本地历史只出现在本地，已有云端历史只出现在云端。

### Mac 并行部署端口

云端环境统一使用原端口加 10000。API/SSE 为 `18765`，Search 为 `18766`，Runtime A/B 为 `18767/18768`，Gateway/WSS 为 `18769`，Runtime Router 为 `18770`。本地 All-in-One 和本地 Search 分别使用 `8765` 和 `8766`。在 Mac 与单台 VM 联调时，浏览器和 Device 可分别把 Mac 的 `18765`、`18769` 转发到 VM 的同名端口。 [Cloud 部署说明](../../../deploy/cloud/README.md)
