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

从仓库根目录执行以下验收。测试覆盖真实进程、SQLite 租约接管、SSE 游标重放、设备文件版本下载与撤回、身份隔离、Search 生命周期与同步；模型接口使用测试替身。设置 ARTORIAS_TEST_POSTGRES_DSN 并安装 postgres extra 后可额外运行迁移测试。

```bash
uv run --locked --extra dev pytest -q tests/test_device_gateway.py tests/test_cloud_commands.py tests/test_cloud_isolation_leases.py tests/test_search_service.py
```

设备状态通过 presence 查询，已知请求 ID 可用 GET /routes/{location}/receipts/{id} 检查最终回执。网络超时表示结果仍待确认，重复提交相同操作应使用原请求 ID。设备在执行和持久化回执之间崩溃时标记为需核对。当前网关等待回执期间仍占用一次工具调用，尚无长期离线等待的 Job 挂起与唤醒。跨宿主机运行多个 Runtime 仍依赖业务仓储和 Checkpoint 的 PostgreSQL 适配，不能将此部署的 SQLite 卷改挂到多节点共享文件系统。
