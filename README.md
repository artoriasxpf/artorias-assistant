# Artorias Assistant

Artorias Assistant 是基于 Deep Agents 的单用户个人助理。它提供网页会话、Task 规划与 Work Plan 调度、工作区文件操作，以及经授权的 Python 和命令执行。运行时通过 FastAPI 和 SSE 返回消息、工具结果、工作进度和审批请求。

## 本机一键启动

在仓库根目录运行 `uv run --locked --extra memory artorias-assistant --memory managed`，打开 http://127.0.0.1:8765。启动器管理独立 Memory 子进程、端口及令牌，正常退出或收到 SIGTERM 后会回收该子进程。Search 索引默认保存在本机数据目录的 search/search.sqlite。已有独立 Memory 时可选择 `--memory external`。auto 模式在配置了 `ARTORIAS_MEMORY_URL` 时选择外部服务。

云端同机双 Runtime、设备连接方式与验收命令见[拆分部署手册](deploy/cloud/README.md)。

## 本地浏览器（CUA 阶段二，MVP）

默认关闭。安装 Chromium 并在 .env 中配置站点白名单：

```bash
uv run --locked --extra browser playwright install chromium
# .env: ARTORIAS_BROWSER_ENABLED=1
# .env: ARTORIAS_BROWSER_SECURITY_MODE=balanced
# .env: ARTORIAS_BROWSER_ORIGINS=https://example.com
uv run --locked --extra memory --extra browser --env-file .env artorias-assistant --memory managed
```

启用浏览器后默认使用 **balanced**。白名单管理主页面，新站点按工作单元审批，页面的公网 HTTPS 资源、iframe 和播放接口自动加载。**若需保持原来的全请求白名单，请显式设置 strict**。open 允许直接浏览公网 HTTPS，建议仅用于匿名浏览。三种模式均保留文件上传审批。详见阶段 2.1 设计。

仅在本地任务执行中提供 browser 工具组。每个工作单元使用临时独立 Profile，网页文本与元素观察供普通文本模型使用；截图只供用户查看。需要登录时设置 `ARTORIAS_BROWSER_HEADLESS=0`，通过接管审批在专用窗口手动操作。不要在 MVP 中使用敏感账户或执行高风险操作。详见[浏览器设计与验收](docs/design/cua/02-browser.md)。

使用 macOS App（`apps/macos/build.sh`）时，构建脚本会同步 `browser` extra 并安装 Playwright Chromium；在 `.env` 中设置 `ARTORIAS_BROWSER_ENABLED=1` 与 `ARTORIAS_BROWSER_ORIGINS` 后重启 App 即可启用。

在 macOS 上，新浏览器会话自动读取系统的安全网页代理（HTTPS）或 SOCKS 代理。系统未启用这两类代理时直连。PAC 和自动代理发现当前会返回明确错误。三种模式均保留检测到的固定系统代理和绕过列表，代理请求保留目标域名，由代理决定解析和分流。此时最终出口由代理控制。仅在未检测到系统代理的 Balanced/Open 模式下使用本地 CONNECT 检查。

`ARTORIAS_BROWSER_ORIGINS` 支持逗号分隔的精确来源和 HTTPS 子域通配规则。例如，`https://example.com,https://*.example.com` 允许主域和各级子域的默认 HTTPS 端口。其他主域和非默认端口需要单独授权。

## 使用外部 Memory 启动

本地开发需要 Python 3.11+ 和 uv。默认以两个进程运行 Assistant 和 Memory Service。

1. 在仓库根目录创建配置文件并生成 Memory 令牌。

   ```bash
   test -f .env || cp .env.example .env
   openssl rand -hex 32
   ```

   使用外部 Memory 或 Compose 时，在 `.env` 的 `ARTORIAS_MEMORY_TOKEN` 填入共享随机令牌。

2. 在终端一启动 Memory Service。

   ```bash
   cd services/memory
   uv run --locked --env-file ../../.env artorias-memory --host 127.0.0.1 --port 8766
   ```

3. 在另一个终端回到仓库根目录，启动 Assistant。

   ```bash
   uv run --locked --env-file .env artorias-assistant --memory external
   ```

打开 [Assistant](http://127.0.0.1:8765)。Memory 提供 [Admin 调试台](http://127.0.0.1:8766/admin)，输入相同的令牌可运行就绪检查。两个启动命令都使用锁文件，首次运行时 uv 会安装对应项目的依赖。默认监听回环地址，本地令牌和 Host/Origin 校验面向本机访问。

如需单进程开发，在 `.env` 设置 `ARTORIAS_MEMORY_MODE=embedded`，再从根目录运行 `uv run --locked --extra memory --env-file .env artorias-assistant`。使用仓库的 Compose 启动时，从根目录运行 `docker compose --env-file .env up --build -d`。Compose 使用独立 Memory 容器和数据卷，默认通过 `http://memory:8766` 连通两个服务。只有 Compose 文件显式传入的变量才会进入容器，调优项或 Runner 设置需要添加到对应服务的 `environment`。 [Memory Service 说明](services/memory/README.md) · [部署设计](docs/design/memory-search/search_service_deployment.md)

## 当前能力

- **会话和事件**。网页左侧选择会话，右侧查看最新回合的回复和完整过程，向上滚动可加载早期回合。Enter 发送，Shift+Enter 换行，输入法组词期间由输入法处理 Enter。切换工作区会影响新任务，已有任务保留原绑定。
- **Task 和 Work Plan**。Task Plan 建立步骤依赖。普通依赖等待前置步骤完成，用户确认依赖等待指定交付版本验收通过。较大的步骤可拆为多个工作单元，按依赖调度，汇总后交付。关键词召回由 Search 索引提供。[Task 设计](docs/design/task/task_design.md) · [通用 Work Plan](docs/design/task/general_task_work_plan.md)
- **工作区文件**。支持工作区相对路径、授权的本机绝对路径和 `workspace://ID/path`。可通过 `project_tree` 浏览、`project_list` 完整列出直属条目及文件大小，也可清点、搜索、分页读取、编辑、移动和保存变更。已绑定工作区内可直接读写。当前步骤从用户交互确定的外部本机位置可直接读取，写入与删除需要已有授权或审批。macOS 可用系统窗口选择本机目录。默认云端逻辑空间由当前服务的数据目录托管。[工作区设计](docs/design/workspace/workspace_design.md) · [文件工具](docs/design/workspace/project_tooling.md)
- **脚本与命令**。Python 接受脚本路径或内联代码；`run_python` 与 `run_command` 均使用就地执行，默认 `workspace_ro`，需要修改时显式用 `workspace_rw`。`run_command` 在 macOS Seatbelt 下执行 `bash -c`，默认关闭（`ARTORIAS_COMMAND_SHELL=0`）；开启后每次调用需授权，审批卡展示命令、可执行文件、读写目录和超时。就地执行在授权允许的范围内操作原目录。[run_command 与授权设计](docs/design/execution/run_command_authorization.md) · [本地执行与远程 Runner](docs/design/execution/local_agent_execution.md)

Main Agent 本地与云端共享独立常驻及持久化事件触发能力，通过本地或云端 Web 的设置或 macOS 助理菜单打开「常驻与自动化」。详见[常驻服务](docs/design/cua/03-resident.md)及[公共事件接入层](docs/design/cua/08-event-intake.md)。

本地常驻与计算机操作的架构评估、阶段设计和验收进度见 [CUA 改造计划](docs/design/cua/README.md)。

## 项目结构

| 路径 | 职责 |
|---|---|
| `src/artorias_local_app/` | 本地应用入口与依赖组装，以及独立 Runner 的 HTTP 工厂 |
| `src/artorias_api/` | HTTP API、模型配置路由、Web 和 SSE |
| `src/artorias_runtime/` | 任务规划、调度、模型适配、工具路由和服务端存储 |
| `src/artorias_cloud_app/` | 服务端应用装配与 ASGI 启动入口 |
| `src/artorias_device_gateway/` | 设备身份、在线状态、持久命令投递与回执 |
| `src/artorias_device/` | 工作区文件、变更日志、Blob 和沙箱执行 |
| `src/artorias_shared/` | 工作区和执行协议、共享类型 |
| `src/artorias_web/` | 网页静态资源 |
| `services/memory/` | 独立分词、关键词检索、索引同步 API 和测试 |
| `docs/` | 产品、架构、设计、事件参考和发布说明 |

## 配置参考

[.env.example](.env.example) 按运行场景分组。下表的默认值以源码为准。

### 模型与结构化输出

首次发送消息前，打开侧栏齿轮的「模型设置」，填写 Provider 的 Base URL 和 API Key，并确认其模型配置。本地密钥保存在 SQLite，管理 API 只返回掩码。未指定模型的本地会话按 Provider 名称和模型名称使用第一个可用模型。可在输入框下方选择本会话的模型和推理档位，设置从下一次 agent loop 开始生效。模型的正文结构化能力用于规划和参数修复，工具 strict 能力用于三个提交工具。

模型的上下文窗口和输出上限从 `app.sqlite` 的 `model_metadata` 读取。DeepSeek Flash、V4 Pro 和旧 Flash 别名已内置。选择其他模型前，按实际 API 模型 ID 登记 `context_window_tokens` 和 `max_output_tokens`。[模型元数据与上下文预算](docs/design/agent/context_compaction.md) · [结构化输出](docs/design/agent/structured_model_output.md)

### 数据、工作区和搜索

| 配置 | 作用与默认值 |
|---|---|
| `ARTORIAS_DATA` | Assistant 数据目录，默认 `./data`。本地 CLI 可用 `--data` 覆盖 |
| `ARTORIAS_PORT` | 本地 Assistant CLI 端口，默认 `8765`，可用 `--port` 覆盖。Memory 和 `artorias-server` 各自使用启动参数 |
| `ARTORIAS_WORKSPACE` | 可选。默认本地工作区的现有绝对路径。未配置时使用数据目录下的 `workspaces/default`，已保存的绑定继续生效 |
| `ARTORIAS_DEVICE_ID` | 可选。首次初始化时设定设备标识。已有数据库使用已保存的标识 |
| `ARTORIAS_MEMORY_MODE` | 默认 `remote`，也支持需要 `memory` extra 的 `embedded` |
| `ARTORIAS_MEMORY_URL` | Assistant 的独立 Memory 地址，默认 `http://127.0.0.1:8766` |
| `ARTORIAS_MEMORY_TOKEN` | 独立 Memory 的共享令牌。Runtime、Memory 服务及 Admin 请求使用同一值 |
| `ARTORIAS_MEMORY_TIMEOUT` | Assistant 请求 Memory 的超时秒数，默认 `3` |
| `ARTORIAS_MEMORY_INDEX_DB` | Memory Service 独立索引库，默认 `search-data/search.sqlite`，相对于 Memory 的启动目录 |
| `ARTORIAS_MEMORY_INDEX_COLLECTIONS` | Memory Service 允许的索引集合，默认 `tasks`，多个集合用逗号分隔 |

### 调度与模型上下文

| 配置 | 作用与默认值 |
|---|---|
| `ARTORIAS_RUNTIME_WORKERS` | 单个运行时进程的调度并发数，默认 `4` |
| `ARTORIAS_WORK_ATTEMPT_CALLS` | 一个工作单元的单次执行尝试可消耗的模型调用数，默认 `24` |
| `ARTORIAS_WORK_MODEL_CALLS` | 新步骤的模型调用总预算，默认 `80`，由该步骤的工作单元共享 |
| `ARTORIAS_ENABLE_SUBAGENTS` | 默认 `0`。设为 `1` 启用 Deep Agents 自带子代理；项目的 Work Plan 调度独立运行 |
| `ARTORIAS_CONTEXT_COMPACTION` | 默认 `deterministic`，也支持 `off` 和 `hybrid`。控制发送给模型的历史上下文压缩方式 |
| `ARTORIAS_CONTEXT_MAX_INPUT_TOKENS` | 可选。额外收紧输入 token 上限，默认 `0`，由模型元数据计算预算 |
| `ARTORIAS_CONTEXT_HIGH_WATER`、`ARTORIAS_CONTEXT_TARGET` | 压缩触发水位和目标水位，默认 `0.80`、`0.65`，需满足 `0 < target < high <= 1` |
| `ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES` | 可选。请求传输字节数上限，默认 `0`，适用于有额外报文大小限制的网关 |
| `ARTORIAS_REQUEST_MAX_BYTES` | 默认 `160000`。用于 Work Plan 文件规模判断和注入式规划器的旧字节预算检查。当前常规模型请求的预算见上述上下文配置 |

### 执行后端与 Runner

| 配置 | 作用与默认值 |
|---|---|
| `ARTORIAS_WORKSPACE_SANDBOX` | 就地执行的沙箱，默认 `auto`，macOS 选 `seatbelt`，Linux 优先使用可用的 `bubblewrap`，否则使用 `docker` |
| `ARTORIAS_COMMAND_SHELL` | 默认 `0`。设为 `1` 启用 `run_command` 的 `bash -c`；启用后每次仍需要命令授权与目录授权 |
| `ARTORIAS_IMAGE` | Docker 执行镜像，默认 `python:3.12-slim`。在容器中运行的额外命令需要在镜像内提供 |
| `DOCKER_HOST` | 可选。就地 Docker 使用的本机 Unix socket，默认读取当前 Docker context |
| `ARTORIAS_RUNNER_ROUTES` | 远程 Runtime 读取的 Runner 路由 JSON 文件，按工作区类型、位置 ID 和 URL 匹配执行端 |
| `ARTORIAS_RUNNER_CONFIG` | 独立 Runner 读取的 JSON 文件，定义实际工作区映射、数据目录和可委托的额外目录 |
| 路由及 Runner 配置中的 `token_env` | 指向保存共享密钥的环境变量名。每组 Runtime/Runner 的实际密钥值须一致 |

本地 Assistant 已注册进程内 Runner。使用 Docker 后端时，需要本地 Docker 和已准备的执行镜像，可执行 `docker pull python:3.12-slim` 获取默认镜像。macOS 就地执行使用 Seatbelt，并支持经授权的额外本机目录。就地执行会向脚本注入 `ARTORIAS_WORK_DIR`；Python 入口额外注入 `ARTORIAS_IMPORT_DIR`。[Runner 启动与配置格式](docs/design/execution/local_agent_execution.md#已实现的启动与部署方式)

## 数据、排障和测试

- Assistant 的 `app.sqlite` 保存业务数据和事件，`checkpoints.sqlite` 保存引擎状态，`blobs/` 和 `cloud/blobs/` 保存文件版本，`workspace-runner/` 保存就地执行的 job 与日志，`executions/` 由历史暂存执行服务使用。独立 Memory 的 SQLite 是索引库。[事件清单](docs/reference/event_catalog.md)
- Memory 连接失败时核对监听端口和 `ARTORIAS_MEMORY_URL`，HTTP 401 时核对双方令牌。模型请求失败时核对供应商、模型 ID、密钥、地址及模型元数据。脚本失败时先查看执行阶段、退出码、日志和审批状态。
- `project_read` 续页时把上一页的 `next_offset` 和 `version` 分别传给 `offset` 和 `expected_version`。内容版本变化后从首页重新读取。
- 本地数据库及 Blob 清理前，先停止服务并按需备份。运行 `uv run --locked python scripts/reset_local_data.py` 预览，再加 `--apply` 执行清理。清理范围包括业务库、检查点和两组 Blob。真实工作区文件、执行目录以及独立 Memory 数据库需分别管理。

在仓库根目录运行 Assistant 测试。

```bash
uv run --locked --extra dev pytest -q
```

在 `services/memory/` 运行同一命令可测试独立 Memory。可选真实 macOS Seatbelt 测试使用 `uv run --locked --extra dev pytest tests/test_workspace_runner.py::test_seatbelt_runner_executes_when_available -q`，需要当前环境允许应用 `sandbox-exec`。

进一步阅读可参考 [本机架构](docs/architecture/local_deepagents_architecture.md)、[云端架构](docs/architecture/cloud_runtime_architecture.md) 和 [权限设计](docs/design/execution/permissions.md)。历史变更见 [Changelog](CHANGELOG.md)，版本说明见 [docs/releases](docs/releases/)。

### 在一台机器上分别启动 API 和 Runtime

此配置用于服务拆分联调。两个进程使用相同的本机数据目录，启动一个 Runtime。先按现有说明启动 Memory 并配置 Runner 路由，再在两个终端加载同一份配置。将随机服务凭证写入本机 .env 的 ARTORIAS_RUNTIME_TOKEN，长度至少 32 位。它仅用于两个服务之间的调用。

```bash
# 终端 1
uv run artorias-server --factory artorias_cloud_app.remote_app:create_runtime_app --port 18767
# 终端 2
uv run artorias-server --factory artorias_cloud_app.api:create_app --port 18765
```

浏览器打开 http://127.0.0.1:18765 。API 默认通过 http://127.0.0.1:18767 调用 Runtime，可以用 ARTORIAS_RUNTIME_URL 修改。启动器默认监听回环地址。此配置使用本机浏览器认证与 SQLite，适用于同机联调。All-in-One 继续使用 `uv run artorias-assistant`。

### 同机多 Runtime 与多用户 API

在独立 Runtime 入口开启 `ARTORIAS_RUNTIME_LEASED=1` 后，可在同一台机器上分别用 18767、18768 两个端口启动 Runtime。两者指向同一个本地磁盘上的 `ARTORIAS_DATA`。API 的 `ARTORIAS_RUNTIME_URL` 指向其中一个实例或内部负载均衡器。检查点与队列共用 app.sqlite，便于在写入时校验租约。切换模式请先排空旧队列，备份数据。旧模式的 checkpoints.sqlite 含有待恢复执行时应先在原模式完成这些执行。

启用多用户 JSON/SSE 接口时，API 和每个 Runtime 均设置 `ARTORIAS_USER_IDENTITIES`，指向管理员管理的 JSON 文件。格式为 `{"<随机用户令牌的 SHA-256 十六进制摘要>":"<稳定用户 ID>"}`。每个用户使用独立高熵随机令牌，服务凭证 `ARTORIAS_RUNTIME_TOKEN` 另行配置。身份文件由进程启动时加载，轮换后需重启所有副本。为此形态指定全新的数据目录；一经初始化，启动器会检查目录的身份模式。

客户端在创建或列出会话、发消息、查询工作空间和时间线、取消、审批、恢复、订阅 SSE 时发送 `Authorization: Bearer <用户令牌>`。支持带 Header 的流式 HTTP 客户端。此入口面向 API 客户端，本地 Web 设置页使用原本机入口。跨主机传输令牌需在受控网络配置 TLS。SQLite 多副本适用于同机。跨宿主机部署通过 PostgreSQL 共享运行状态和 Checkpoint。

每个用户默认使用专属 cloud_storage 位置。管理员可通过该用户的会话 Workspace 接口取得 location_id，再为其绑定独立 Runner 和受限卷。尚未配置的设备操作会报执行器不可用。多用户入口不提供全局 Provider、任意目录授权和设备注册 API。

多用户 API 只需要 Runtime 地址、服务凭证和身份配置。它通过内部 HTTP 读取会话历史和 SSE，无需访问 Runtime 数据目录。SSE 重连支持 Last-Event-ID 或 after 游标。

### 跨宿主机 Runtime

安装 PostgreSQL 依赖，并为所有 Runtime 和 Gateway 配置同一个 `ARTORIAS_POSTGRES_DSN`。首次启动会在 PostgreSQL 的 `artorias_runtime` schema 中初始化业务表，Checkpoint 表随首次执行创建。使用独立 Memory，设置 `ARTORIAS_RUNTIME_LEASED=1` 和多用户身份配置。详细说明见[部署手册](deploy/cloud/README.md)。
