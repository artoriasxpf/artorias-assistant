# Workspace 和 Runner 端口

All-in-One 把 Runtime 和设备实现装配在同一进程。Cloud 把同一个业务调用交给 GatewayRunnerClient 或 GatewayWorkspaceConnector，经 Gateway 的命令和回执流程到达 Device Agent。业务层以工作空间绑定的位置选择适配器。

## 接口与装配

| 端口 | 职责 | 实现 |
| --- | --- | --- |
| WorkspaceFilesPort | 描述、路径、文本和二进制读取、版本探测、写入、删除、撤回、文件列表、目录列表和树 | WorkspaceService 做授权和路由。DeviceWorkspaceFiles 操作磁盘并记录日志。GatewayWorkspaceFiles 显式实现每个方法，传递命令并解码回执 |
| Connector | 用绑定的工作空间和 WorkspaceContext 打开 WorkspaceFilesPort | DeviceWorkspaceConnector、GatewayWorkspaceConnector 及其他注入的存储适配器 |
| WorkspaceRunnerPort | capabilities、prepare、start、status、cancel | 本地 DeviceRunner、远程 GatewayRunnerClient。prepare 生成待审批计划，start 校验 plan_hash 并启动，status 和 cancel 均按 execution_id |
| WorkspaceRunnerUpdatesPort | 可选的执行进度等待接口 | GatewayRunnerClient 可经持久化邮箱等待回执，让调度器挂起当前尝试。其他 Runner 通过 status 轮询 |
| WorkspaceAuthorizationPort | Runtime 内部的路径权限、一次性授权和调用上下文 | WorkspaceService。设备文件端点只负责资源范围内的 IO |

WorkspaceFilesPort 与可选文件能力定义在 `artorias_shared.workspace`。WorkspaceRunnerPort 与可选的 WorkspaceRunnerUpdatesPort 定义在 `artorias_shared.ports.execution`。设备执行实现以 Device 开头，Gateway 代理以 Gateway 开头。GatewayRunnerClient 从 `artorias_runtime.workspace.connectors.runner` 导入。

## 可选能力

| 能力 | All-in-One | Gateway |
| --- | --- | --- |
| WorkspaceAnalysisPort | 有界文本、字节页、快照清单和快照搜索 | 同一设备实现通过显式 RPC 方法提供 |
| WorkspaceAnalysisEntriesPort | 进程内迭代目录条目，供普通清单和搜索使用 | 调用方收到 `unsupported_capability`。快照分页可经 Gateway 调用 |
| WorkspaceMovePort / WorkspaceMoveEndpoint | Runtime 校验两端授权，设备执行同一客户端的移动 | 当前文件 RPC 没有移动方法，调用方收到 `unsupported_capability` |
| WorkspaceGrantPort | 由 Runtime 在完成审批后持久化目录授权 | 远程设备使用预先配置的工作空间和目录范围。租户路径权限和授权政策继续由 Runtime 检查 |
| WorkspaceMkdirPort | 创建目录，业务工具既有的本机文件系统限制继续生效 | 设备 RPC 支持 mkdir，业务工具仍按既有文件系统限制检查 |
| WorkspaceChangeContentPort | 本地应用使用原工作空间的版本日志 | GatewayWorkspaceFiles 通过设备回执读取变更对应的版本正文 |

可选能力由子协议声明。工具对缺失能力返回带名称的 `UnsupportedCapability`，或在分页结果中附 `error_code=unsupported_capability`。普通目录迭代需要持续的进程内游标，Gateway 当前通过显式快照分页提供远程替代入口。

## 版本、错误与副作用

- 文本和二进制版本读取在 Python 端返回二元组。二进制传输继续使用现有 Base64 表示。版本冲突为 `VersionConflict`，兼容原有 ValueError 捕获。缺失文件为 FileNotFoundError。Gateway 从已有回执的 detail 恢复错误类型，旧设备没有发送可识别错误信息时仍可见 ValueError 原因。
- 文件操作由设备端检查真实路径、符号链接和写权限。GatewayWorkspaceFiles.path 只能检查逻辑相对路径，实际 IO 时设备再检查磁盘路径。
- Runtime 保存待审批计划，并在批准后使用 prepare 返回的 plan_hash 启动。拒绝时取消已准备执行。目录权限错误保留 path、access 和 error_code，设备拒绝保留权限错误，超时与取消使用执行结果状态。设备通信超时表示回执未确认，需要按 execution_id 核实。沙箱操作系统、设备能力与可访问目录依旧依赖部署配置。
- Gateway 应用依赖 MailboxStore 的事务接口。Cloud 的组合入口 `artorias_cloud_app.gateway:create_app` 注入 PostgreSQL Store，SQLite 沿用原路径。Compose 已切换至该入口。手工启动 PostgreSQL Gateway 的部署需同步更新 factory。命令、回执、HTTP 路由和数据库表沿用原有结构。

契约测试位于 [test_workspace_runner_ports.py](../../../tests/test_workspace_runner_ports.py)。它用同一套期望分别运行直连端点和 Gateway + Device，后者通过进程内 HTTP/ASGI 走实际命令与回执。执行测试注入可控的进程启动钩子，验证生命周期、审批绑定、超时和取消。真实进程、沙箱和 PostgreSQL 由独立部署用例验证。
