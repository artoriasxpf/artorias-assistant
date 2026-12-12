# 分进程部署与验收

此清单适用于一台 Linux 虚拟机内的 Docker Compose 2.20+。API、Gateway、Memory、Runtime A 和 Runtime B 分别运行在各自的容器中。API 和 Gateway 监听虚拟机回环地址，Memory 通过宿主网络监听虚拟机回环地址。内部 Nginx 把 API 请求分配给两个 Runtime。多用户入口提供 JSON 与 SSE。

> macOS + Lima 的完整验证步骤（含代理、端口转发、device 注册）见 [local-vm-validation.md](local-vm-validation.md)。


Cloud 使用独立端口。本地 All-in-One 继续使用 `8765`，默认本地 Memory 使用 `8766`。同一台 Mac 上可将 VM 内的 Cloud API 和 Gateway 分别通过 SSH 转发到 Mac 的 `18765`、`18769`。

| 云端服务 | 端口 |
| --- | --- |
| API / SSE | 18765 |
| Memory | 18766 |
| Runtime A / B | 18767 / 18768 |
| Gateway / WebSocket | 18769 |
| Runtime Router | 18770 |

## 首次运行

在本目录运行以下命令。`init_config.py` 从本目录的 `.env.example` 生成 `.env`，首次生成 Runtime、Gateway、Memory 的服务间令牌、Memory 来源令牌和独立的 Provider 凭证加密密钥。重复执行会补充缺失项和空白令牌，并保留已有非空值。旧部署缺少独立加密密钥时，补入空值以继续用原 Runtime 令牌解密已有凭证。

```bash
python3 init_config.py
docker compose --env-file .env config --quiet
docker compose --env-file .env up --build -d
```

模板集中列出了服务地址、存储挂载、数据库连接、调度、上下文和 Provider 地址。Cloud Compose 固定启用自助注册和租约调度，并通过 HTTP 访问独立 Memory。切换 PostgreSQL 使用下文的 Compose 覆盖文件。

默认部署使用网页注册账户，用户在 Mac 上配对后发布工作空间。使用本机 SSH 转发或者在虚拟机配置 HTTPS 入口，浏览器才能从虚拟机外访问 API，设备才能连接 Gateway。首次配置个人模型凭证在服务启动之后进行。

## 数据和挂载

| 服务 | 容器内位置 | 持久化范围 |
| --- | --- | --- |
| API | `/state/app.sqlite` | 用户、模型目录、个人凭证密文、设备与工作空间登记，与 Runtime 和 Gateway 共用 `ARTORIAS_SERVER_DATA_MOUNT` |
| Runtime A / B | `/state/app.sqlite` 及同一数据目录下的文件 | 会话、任务、事件、租约及 SQLite 模式下的 LangGraph Checkpoint 共用 `app.sqlite`。设备工作空间的原始文件和版本 Blob 位于设备侧 |
| Gateway | `/state/app.sqlite` | 消息投递、回执和设备状态，与 Runtime 共库，WebSocket 连接状态在进程内 |
| Memory | `/data/search.sqlite`、`/data/memory.sqlite` | Task Search 索引与会话摘要库；默认使用 `ARTORIAS_MEMORY_DATA_MOUNT`，Memory 可用独立的 `ARTORIAS_MEMORY_DSN` 或 `ARTORIAS_MEMORY_DB` |
| PostgreSQL | PostgreSQL 实例的 `data_directory` | `ARTORIAS_POSTGRES_DSN` 指向业务库，保存运行状态和 Checkpoint。 `ARTORIAS_MEMORY_DSN` 指向同一实例的独立 Memory 库，保存摘要、偏好和项目记忆。任务和会话的关键词索引仍使用 Memory 卷中的 SQLite |

两个 `*_MOUNT` 参数指定虚拟机里的挂载来源，Compose 固定容器内的挂载目标。默认来源是 Docker 命名卷，卷名带 Compose 项目前缀，例如 `artorias-split_server-data`。用 `docker volume inspect` 查看实际位置。也可以在 `.env` 填写虚拟机上的绝对路径，提前创建目录并给容器 UID `10001` 写权限。切换来源时需停机迁移原数据。

升级旧配置时，把原任务检索配置中的地址、令牌、超时和挂载值分别迁到 `ARTORIAS_MEMORY_URL`、`ARTORIAS_MEMORY_TOKEN`、`ARTORIAS_MEMORY_TIMEOUT` 和 `ARTORIAS_MEMORY_DATA_MOUNT`。自定义索引路径或集合分别填入 `ARTORIAS_MEMORY_INDEX_DB` 和 `ARTORIAS_MEMORY_INDEX_COLLECTIONS`。默认保留既有卷名和索引文件路径。

## 工作空间登记与本机状态

云端数据库保存账号、设备归属、设备凭证摘要、Workspace ID、名称及访问级别。网页登录后从数据库列出该账号已发布的工作空间，Runtime 按设备和 Workspace ID 向 Gateway 派发。

`devices.owner_user_id` 是设备归属的来源。`workspace_locations.device_id` 将设备位置与注册记录关联，`workspaces.location_id` 指向位置，`device_workspace_access` 保存目录发布时的访问级别。Runtime 本地和云端共用绑定、权限检查与工具派发。会话及 Run 记录绑定范围，设备发布权限在每次操作时检查。云端通过 Gateway 调用设备，Mac 端同时检查本机发布权限。

Mac 上的 `cloud-device` 保存设备凭证、Workspace ID 到本机绝对路径的映射、连接设置和 Runner 状态。连接设置目前保存在本地应用自动生成的配置中，执行回执属于设备自己的 SQLite。Mac 重启后用这些数据恢复连接，原始工作文件留在用户选中的目录。

## 模型目录与凭证

- 首次初始化数据库会创建 `model_provider` 和 `model_metadata`，并预置 DeepSeek 的官方 Base URL 和模型元数据。API、Runtime 和 Gateway 使用同一个数据库。厂商地址和个人 API Key 均从数据库读取。
- 用户在服务启动后注册或登录，在云端网页的「设置 → 模型设置」保存个人 Provider API Key。凭证密文存入 `user_model_credentials`。云端模型调用只读取会话所属账户的个人凭证。
- 要启用云端目录管理，先注册并登录，从 `GET /api/auth/me` 取得账户的 `id`，填入部署 `.env` 的 `ARTORIAS_CLOUD_MODEL_ADMIN_IDS`，多个 ID 用逗号分隔。重建 API 容器后，名单内的账户可通过「设置 → 模型设置」增删改共享 Provider 和模型。
- 个人 API Key 仍通过「配置 Key」保存。更改 Provider 的 Base URL 会清除该 Provider 下所有已保存的个人 Key，需要用户重新配置。删除 Provider 会移除其模型及个人凭证。


## 验证自助注册

Cloud Compose 固定启用自助注册。公开接口 `POST /api/auth/register` 接收 `username`、`email`、`password`。已有账户通过 `POST /api/auth/login` 提交用户名或邮箱及密码。服务签发短期 `access_token`，前端用它访问当前账户的资源。部署生成的令牌供内部服务调用和签发使用。

## 升级、故障与验收

升级前停止写入进程，按实际部署备份数据卷或绑定目录、外部 PostgreSQL 和 `.env`。启动时 Memory 就绪后启动 Runtime，Runtime A 就绪后启动 API。停机使用与启动时相同的 `-f` 文件组合执行 `docker compose down`，保留卷。回退有数据结构变更的版本时同时还原对应版本的数据快照。

本次设备表名迁移需要一起升级 API、Runtime 和 Gateway。启动时自动迁移已有自助注册数据、配对票据、设备在线记录与能力缓存，并保留设备 ID、Workspace ID 和本机凭证。旧 `ARTORIAS_USER_WORKSPACES` 静态导入入口已下线。仅通过旧静态配置登记的目录需从本机重新发布，目录文件仍保存在原位置。

从仓库根目录执行以下验收。测试覆盖真实进程、SQLite 租约接管、SSE 游标重放、设备文件版本下载与撤回、身份隔离、Search 生命周期与同步；模型接口使用测试替身。设置 ARTORIAS_TEST_POSTGRES_DSN 并安装 postgres extra 后可额外运行 PostgreSQL 迁移、跨 Runtime 续跑、租约写入限制和 SSE 测试。

```bash
uv run --locked --extra dev pytest -q tests/test_device_gateway.py tests/test_device_resume.py tests/test_cloud_commands.py tests/test_cloud_isolation_leases.py tests/test_search_service.py
```

设备状态通过 presence 查询，已知请求 ID 可用 GET /routes/{location}/receipts/{id} 检查最终回执。网络超时表示结果仍待确认，重复提交相同操作应使用原请求 ID。设备在执行和持久化回执之间崩溃时标记为需核对。独立租约 Runtime 中，等待设备回执的 Run 或 Work Unit 挂起并释放 Worker，默认最长等待 24 小时。回执落库后，由可用的 Runtime 恢复同一 Checkpoint。取消会阻止尚未投递的请求，已投递请求仍需核对实际结果。

## 跨宿主机运行 Runtime

在同一个 PostgreSQL 实例建两个数据库。API、Runtime 和 Gateway 从 `ARTORIAS_POSTGRES_DSN` 连接业务库，Memory 从 `ARTORIAS_MEMORY_DSN` 连接独立数据库。使用 PostgreSQL 连接 URL 时，`init_config.py` 可以用原连接的地址和凭证补齐空白的 Memory DSN，将数据库名替换为 `artorias_memory`。外部实例如使用独立角色，请显式填写该角色的 Memory DSN，并预先创建数据库。

同机可先用以下命令验证 PostgreSQL 部署。Compose 的默认拓扑仍是同机，跨节点时由部署平台启动对应进程，配置服务地址和 TLS。

如果使用 `postgres-local.yaml`，同一个 PostgreSQL 容器保存 `artorias` 和 `artorias_memory` 两个库，开发环境共用 `artorias` 角色。一次性服务 `postgres-memory-init` 会在 Memory 启动前创建缺失的 Memory 库，已有 PostgreSQL 数据卷也适用。完整的启动和验证步骤见 [local-vm-validation.md 的 PostgreSQL 一节](local-vm-validation.md#106-可选使用-postgresql)。

```bash
docker compose --env-file .env -f compose.yaml -f postgres.yaml up --build -d
```

业务库角色需能创建 `artorias_runtime` schema 和对象，Memory 库角色需能创建 `artorias_memory` schema 和对象。Runtime 和 Memory 启动时初始化自己的表，LangGraph 首次执行时初始化 Checkpoint 表。旧版 `artorias-migrate-postgres` 命令生成的是早期独立迁移结构。已有 SQLite 会话、Checkpoint、摘要、用户偏好和项目记忆不会自动迁入 PostgreSQL。升级已有部署前先在旧后端完成待运行任务并备份。

当前 PostgreSQL 事务通过事务级 advisory lock 串行化短业务写入，以维持调度、幂等和 SSE 事件顺序。多个 Runtime 可同时运行模型和工具。持久化文件与 Blob 继续保存在已配置的设备卷，使用相同位置身份的设备重连后提供访问。

### Gateway WebSocket

设备和 Runtime 的 Gateway 路由默认使用 WebSocket。代理需保留 Authorization 头并转发 `/devices/{location}/ws` 与 `/routes/{location}/ws` 的协议升级。先升级 Gateway，再升级设备与 Runtime。需要回滚传输时，在设备配置和相应 Runner 路由条目中分别设置 `"transport": "http"`。详见 [Gateway WebSocket 传输](../../docs/design/deployment/gateway_websocket.md)。

## 使用自助账号执行本机 Workspace 任务

1. 在 Mac 启动本地 Artorias 前，在项目根目录的 `.env` 设置 `ARTORIAS_LOCAL_CLOUD_URL`。同机联调默认使用 `http://127.0.0.1:18765`，Gateway 默认使用 `http://127.0.0.1:18769`。HTTPS 同域部署可沿用云端服务地址，独立入口通过 `ARTORIAS_LOCAL_GATEWAY_URL` 设置。
2. 打开本地 Artorias 网页（默认 `http://127.0.0.1:8765`），点击左下角头像登录。新用户可以先在弹窗注册，注册成功后再登录。
3. 打开「设置 → 设备管理」，点击「绑定此设备」，再点「发布本机工作空间」。选择已有目录或点击「浏览…」，也可以输入本机绝对路径。设置只读或读写后，点击「发布目录」确认。设备连接随本地 Artorias 进程运行。退出网页账户后，已绑定设备仍可提供工作空间，用户可在退出前从设备管理停止连接。
4. 从任意浏览器打开云端网页，登录同一账户，在「设置 → 模型设置」保存个人 Provider API Key。云端「设备管理」可查看已绑定设备、在线状态、Workspace 和访问范围。新建会话后，可从输入框下方选择已发布目录、模型和推理档位。

本地和云端共用会话页面、历史回合、事件详情、Markdown 渲染及审批界面。云端的项目文件和变更通过对应的在线设备访问，设备目录的读写权限以本机发布时的授权为准。

独立运行 API 和 Runtime 时，两端使用同一个 `ARTORIAS_RUNTIME_TOKEN` 和同一个 `ARTORIAS_PROVIDER_VAULT_SECRET`。Runtime 到 Gateway 的内部地址通过 `ARTORIAS_GATEWAY_URL` 配置。需要验证 Shell 时可启用 `ARTORIAS_COMMAND_SHELL=1`，实际可用能力和审批由 Device 的执行后端决定。

### 命令行备选入口

命令行登记接受 `/api/auth/login` 签发的短期账户令牌。以下地址适用于前文的 SSH 隧道，HTTPS 部署填写设备能访问的地址。

```bash
uv run --locked artorias-device register \
  --api-url http://127.0.0.1:18765 \
  --gateway-url http://127.0.0.1:18769 \
  --name 'My Mac'
uv run --locked artorias-device workspace --access write
uv run --locked artorias-device run
```

省略 `--folder` 时在 macOS 打开系统选择器。也可以用 `--folder /absolute/path` 明确指定目录。访问级别默认为只读 `read`。Device token 与真实路径保存在本机配置，云端登记只接收 Workspace 名称、ID 和访问级别。修改工作空间时先停止 Device，按同一目录再次发布可沿用原 Workspace ID。
