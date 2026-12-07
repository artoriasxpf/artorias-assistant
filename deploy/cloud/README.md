# 分进程部署与验收

此清单适用于支持 host 网络的单台 Linux Docker 宿主机，要求 Docker Compose 2.20+。API、Gateway、Search 各一个服务，两个 Runtime 共享本机 server-data 卷。内部 Nginx 把 API 请求分配给两个 Runtime。所有监听端口绑定回环。多用户入口使用 Bearer，提供 JSON 与 SSE。

## 首次运行

在本目录运行以下命令。初始化脚本生成独立随机令牌与 demo 身份摘要，仅需执行一次。随后可在本目录的 .env 加入模型服务商及其密钥供 Runtime 使用。

```bash
python3 init_config.py
docker compose --env-file .env --profile demo-device config --quiet
docker compose --env-file .env --profile demo-device up --build -d
set -a
. ./.env
set +a
curl -fsS -H "Authorization: Bearer $ARTORIAS_GATEWAY_RUNTIME_TOKEN" http://127.0.0.1:8769/routes/demo-vm/presence
curl -fsS -H "Authorization: Bearer $ARTORIAS_DEMO_USER_TOKEN" http://127.0.0.1:8765/api/workspaces
```

创建会话后选择已配置设备上的工作区，再提交任务。默认 personal 空间需要单独配置执行位置。Shell 能力取决于设备沙箱和 Runtime 的 ARTORIAS_COMMAND_SHELL 配置，示例设备容器可直接验证文件读写。

```bash
api=http://127.0.0.1:8765/api
auth="Authorization: Bearer $ARTORIAS_DEMO_USER_TOKEN"
sid=$(curl -fsS -X POST -H "$auth" "$api/sessions" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -fsS -H "$auth" -H 'Content-Type: application/json' -d '{"workspace_id":"demo-project"}' "$api/sessions/$sid/workspace"
```

## 连接独立设备

实际部署时在设备或 VM 安装 Assistant 包，运行以下命令。设备主动轮询，无需开放设备入站端口。Gateway 前设置 HTTPS 反向代理，设备侧只暴露 /devices/ 路由。API 独立配置 HTTPS 入口；/routes/ 仅供 Runtime 调用。多台设备各自使用独立的位置、设备凭证及 Runtime 路由凭证。

```bash
ARTORIAS_RUNNER_CONFIG=/path/to/device.json artorias-device
```

device.json 中设置 gateway_url、位置标识、授权目录、访问级别与状态目录，并在设备环境中提供 token_env 对应的令牌。设备文件与状态目录必须互相独立。用户电脑用 device_fs，云端挂卷 VM 用 cloud_storage。管理员在 gateway.json、runners.json、workspaces.json 和 ARTORIAS_GATEWAY_LOCATIONS 中配置一致的位置；更新后重启相关服务。demo-device 是同机测试设备，连接实际 VM 时停用该 profile 中的设备。回收 VM 前先停止接收新工作、核对未确认回执、停止 Runner，保留 workspace 与 device-state 两个卷。替代 VM 使用原卷和同一位置身份启动，一次只启用一台设备持有该身份。

## 升级、故障与验收

升级前停止写入进程，备份 server-data、search-data、device-data 和 workspace，保留 .env 及身份和路由配置。启动时 Search 的 readyz 检查通过后启动 Runtime。正常停机用 docker compose --profile demo-device down，保留卷。回退有数据结构变更的版本时同时还原对应版本的数据快照。

从仓库根目录执行以下验收。测试覆盖真实进程、SQLite 租约接管、SSE 游标重放、设备文件版本下载与撤回、身份隔离、Search 生命周期与同步；模型接口使用测试替身。设置 ARTORIAS_TEST_POSTGRES_DSN 并安装 postgres extra 后可额外运行 PostgreSQL 迁移、跨 Runtime 续跑、租约写入限制和 SSE 测试。

```bash
uv run --locked --extra dev pytest -q tests/test_device_gateway.py tests/test_device_resume.py tests/test_cloud_commands.py tests/test_cloud_isolation_leases.py tests/test_search_service.py
```

设备状态通过 presence 查询，已知请求 ID 可用 GET /routes/{location}/receipts/{id} 检查最终回执。网络超时表示结果仍待确认，重复提交相同操作应使用原请求 ID。设备在执行和持久化回执之间崩溃时标记为需核对。独立租约 Runtime 中，等待设备回执的 Run 或 Work Unit 挂起并释放 Worker，默认最长等待 24 小时。回执落库后，由可用的 Runtime 恢复同一 Checkpoint。取消会阻止尚未投递的请求，已投递请求仍需核对实际结果。

## 跨宿主机运行 Runtime

使用生产 PostgreSQL 或预建的测试库。所有 Runtime 和 Gateway 注入同一个 `ARTORIAS_POSTGRES_DSN`，安装 `postgres` extra。Runtime 还需启用 `ARTORIAS_RUNTIME_LEASED=1`、配置共享的用户身份和 Workspace 映射，并连接同一个独立 Search。各 Runtime 可使用各自的数据目录。API 通过内部负载均衡调用 Runtime，用户设备通过 HTTPS 连接 Gateway。Runtime 和设备卷分别管理。

同机可先用以下命令验证 PostgreSQL 部署。Compose 的默认拓扑仍是同机，跨节点时由部署平台启动对应进程，配置服务地址和 TLS。

```bash
docker compose --env-file .env -f compose.yaml -f postgres.yaml --profile demo-device up --build -d
```

数据库角色应能在专用数据库中创建 `artorias_runtime` schema 和对象。Runtime 启动时自动初始化业务仓储，LangGraph 首次执行时初始化 Checkpoint 表。旧版 `artorias-migrate-postgres` 命令生成的是早期独立迁移结构，实际 Runtime 使用自己的 schema。已有 SQLite 会话和待续跑 Checkpoint 不会自动导入。升级已有部署前先在旧后端完成待运行任务并备份。

当前 PostgreSQL 事务通过事务级 advisory lock 串行化短业务写入，以维持调度、幂等和 SSE 事件顺序。多个 Runtime 可同时运行模型和工具。持久化文件与 Blob 继续保存在已配置的设备卷，使用相同位置身份的设备重连后提供访问。

### Gateway WebSocket

设备和 Runtime 的 Gateway 路由默认使用 WebSocket。代理需保留 Authorization 头并转发 `/devices/{location}/ws` 与 `/routes/{location}/ws` 的协议升级。先升级 Gateway，再升级设备与 Runtime。需要回滚传输时，在设备配置和相应 Runner 路由条目中分别设置 `"transport": "http"`。详见 [Gateway WebSocket 传输](../../docs/design/gateway_websocket.md)。
