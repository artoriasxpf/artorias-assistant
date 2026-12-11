# 在 macOS + Lima 虚拟机中验证 Cloud 分服务部署

本文用于在本机验证 `deploy/cloud` 的云端拓扑：

```text
macOS
├─ 浏览器 ──127.0.0.1:18765──┐
├─ 本地 Artorias ──127.0.0.1:8765
└─ artorias-device ──127.0.0.1:18769──┐
                                      │ Lima 端口转发
                                      ▼
Linux VM（Docker Compose）
├─ memory          18766
├─ runtime-a       18767
├─ runtime-b       18768
├─ runtime-router  18770
├─ api             18765
└─ gateway         18769
```

目标是验证：

- 两个 Runtime 共享一个 SQLite 主库；
- 浏览器通过 API/SSE 访问云端；
- Mac 上的 device 通过 Gateway WebSocket 连接；
- 用户自助注册、发布本机 workspace、执行任务；
- 数据卷、日志、停机恢复。

> 本文只针对 macOS + Lima。生产多宿主机部署请使用 PostgreSQL、独立 Memory 和真正的负载均衡。

## 1. 端口

| 服务 | 端口 |
|---|---|
| API / SSE | 18765 |
| Memory | 18766 |
| Runtime A / B | 18767 / 18768 |
| Gateway / WebSocket | 18769 |
| Runtime Router | 18770 |

Mac 只需要访问 `18765` 和 `18769`；`18766` 可选；Runtime 和 Router 只在 VM 内部使用。

## 2. 安装 Lima 并创建虚拟机

```bash
brew install lima
```

如果 Homebrew 下载失败，先看最后一节“常见问题”。

创建 Ubuntu VM：

```bash
limactl create --name artorias \
  --cpus 4 \
  --memory 8 \
  --disk 60 \
  template://ubuntu

limactl start artorias
limactl shell artorias
```

建议至少 4 CPU / 8 GB。需要同时构建两个 Python 镜像和 Memory 镜像。

## 3. 在 VM 中安装 Docker

```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2 git python3
sudo usermod -aG docker "$USER"
newgrp docker

docker version
docker compose version
```

如果 `docker-compose-v2` 不存在，按 Docker 官方文档安装 `docker-compose-plugin`。

## 4. 让 Docker 走 Mac 代理

如果 VM 直连 Docker Hub / ghcr.io 很慢或超时，先确认代理可用。

### 4.1 验证代理

在 VM 中执行，将 `8118` 换成你的 HTTP 代理端口：

```bash
curl -I --max-time 15 \
  --proxy http://host.lima.internal:8118 \
  https://registry-1.docker.io/v2/
```

返回 `401 Unauthorized` 表示代理链路正常；不是登录失败。

### 4.2 给 Docker daemon 配置代理

Docker daemon 不读取你 shell 的 `export`，需要写 systemd drop-in。

在 VM 中手动执行（最简单、立即生效）：

```bash
sudo install -d /etc/systemd/system/docker.service.d

sudo tee /etc/systemd/system/docker.service.d/lima-proxy.conf >/dev/null <<'EOF'
[Service]
Environment="HTTP_PROXY=http://host.lima.internal:8118"
Environment="HTTPS_PROXY=http://host.lima.internal:8118"
Environment="NO_PROXY=localhost,127.0.0.1,::1"
EOF

sudo systemctl daemon-reload
sudo systemctl restart docker
```

验证：

```bash
docker info | grep -i proxy
docker pull nginx:stable-alpine
```

`docker info` 应显示：

```text
HTTP Proxy: http://host.lima.internal:8118
HTTPS Proxy: http://host.lima.internal:8118
```

`NO_PROXY` 不要包含 `registry-1.docker.io`、`ghcr.io`，否则 Docker Hub 和构建基础镜像不会走代理。

### 4.3 构建阶段的代理（文档建议，不写入仓库 Dockerfile）

Docker daemon 的代理只负责拉基础镜像，**不会自动传给 `RUN uv sync` 所在的构建容器**。构建 `artorias` 镜像时如果出现：

```text
Failed to download `pycparser==...`
Failed to extract archive: ... I/O operation failed during extraction
network timeout. Try increasing UV_HTTP_TIMEOUT
```

当前仓库的 Dockerfile 只提高了超时，不包含代理配置。需要构建容器走代理时，**临时**在 `deploy/cloud/Dockerfile` 和 `services/memory/Dockerfile` 中分别增加：

```dockerfile
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY

RUN HTTP_PROXY="$HTTP_PROXY" HTTPS_PROXY="$HTTPS_PROXY" NO_PROXY="$NO_PROXY" \
    uv sync --locked --no-dev --no-editable ...
```

然后用 build args：

```bash
cd /home/artoriasx/work/artorias-assistant/deploy/cloud

docker compose --env-file .env build \
  --build-arg HTTP_PROXY=http://host.lima.internal:8118 \
  --build-arg HTTPS_PROXY=http://host.lima.internal:8118 \
  --build-arg NO_PROXY=localhost,127.0.0.1,::1 \
  --build-arg UV_HTTP_TIMEOUT=600

docker compose --env-file .env up -d
```

不要用 `up --build` 代替上面的 `build`，否则会丢掉 `--build-arg`。

验证构建成功后，删除临时加入的代理 `ARG`/`RUN` 前缀，不要提交代理地址或凭据。当前 Dockerfile 保留的是：

```dockerfile
ARG UV_HTTP_TIMEOUT=300
ARG UV_HTTP_RETRIES=5
ENV UV_HTTP_TIMEOUT=${UV_HTTP_TIMEOUT} UV_HTTP_RETRIES=${UV_HTTP_RETRIES}
```

如果构建容器解析不了 `host.lima.internal`，在 VM 中查默认网关：

```bash
ip route | awk '/default/ {print $3}'
```

然后把代理地址换成该网关 IP，例如 `http://192.168.5.2:8118`。

### 4.4 用 lima.yaml 管理代理（可选）

如果希望重建 VM 后自动配置，在 `~/.lima/artorias/lima.yaml` 的顶层 `provision:` 列表追加：

```yaml
provision:
  - mode: system
    script: |
      #!/bin/sh
      set -eu
      install -d /etc/systemd/system/docker.service.d
      cat > /etc/systemd/system/docker.service.d/lima-proxy.conf <<'EOF'
      [Service]
      Environment="HTTP_PROXY=http://host.lima.internal:8118"
      Environment="HTTPS_PROXY=http://host.lima.internal:8118"
      Environment="NO_PROXY=localhost,127.0.0.1,::1"
      EOF
      systemctl daemon-reload
      systemctl restart docker
```

用 `limactl edit artorias` 编辑，保存后：

```bash
limactl stop artorias
limactl start artorias
```

如果已有 VM 没有重新执行 provision，仍按 4.2 手动执行一次。

### 4.5 如果仍解析到错误 IP

如果报错类似：

```text
dial tcp 162.125.83.1:443: i/o timeout
```

`162.125.83.1` 不是 Docker Hub 的地址，优先检查 DNS：

```bash
getent hosts registry-1.docker.io
cat /etc/resolv.conf
grep docker /etc/hosts
dig +short @223.5.5.5 registry-1.docker.io
```

修复 DNS 可在 VM 中临时写入：

```bash
sudo sh -c 'printf "nameserver 223.5.5.5\nnameserver 1.1.1.1\n" > /etc/resolv.conf'
```

或在 `lima.yaml` 中配置：

```yaml
dns:
  - 223.5.5.5
  - 1.1.1.1
```

然后重启 VM。

如果 DNS 正常但仍拉不动，可配置 Docker 镜像加速；这会改变镜像来源，使用前确认可信：

```bash
sudo mkdir -p /etc/docker
sudo tee /etc/docker/daemon.json >/dev/null <<'EOF'
{
  "registry-mirrors": ["https://docker.m.daocloud.io"]
}
EOF
sudo systemctl restart docker
```

## 5. 获取代码

Lima 默认把 macOS home 只读挂载到 VM 的相同路径，直接在 `/Users/...` 下 `git clone` 会报：

```text
fatal: could not create work tree dir ...: Read-only file system
```

### 方案 A：clone 到 VM 自己的磁盘（推荐）

```bash
cd /home/artoriasx
mkdir -p work && cd work
git clone git@github.com:artoriasxpf/artorias-assistant.git
cd artorias-assistant
```

如果 SSH key 不在 VM 中，使用 HTTPS：

```bash
git clone https://github.com/artoriasxpf/artorias-assistant.git
```

### 方案 B：让 Mac 项目目录可写

```bash
limactl edit artorias
```

加：

```yaml
mounts:
  - location: "/Users/artoriasx/Projects"
    writable: true
```

然后从 Mac 目录 clone，在 VM 内构建。注意 SQLite 数据不要放在这个共享目录里。

## 6. 初始化 `.env`

```bash
cd /home/artoriasx/work/artorias-assistant/deploy/cloud
python3 init_config.py
```

`init_config.py`：

- 读取 `.env.example`；
- 生成 `.env`；
- 缺失的 `ARTORIAS_RUNTIME_TOKEN`、`ARTORIAS_MEMORY_TOKEN`、`ARTORIAS_GATEWAY_RUNTIME_TOKEN` 自动生成；
- 保留已有的非空值；
- 不会生成 `identities.json`，当前使用自助注册。

确认：

```bash
cat .env
```

至少检查：

```dotenv
ARTORIAS_SERVER_DATA_MOUNT=server-data
ARTORIAS_MEMORY_DATA_MOUNT=search-data
ARTORIAS_RUNTIME_LEASED=1
ARTORIAS_MEMORY_MODE=remote
```

默认使用 Docker 命名卷，不需要在 `/home/artoriasx` 下建目录。

如果要用绑定目录：

```dotenv
ARTORIAS_SERVER_DATA_MOUNT=/home/artoriasx/artorias-data/server
ARTORIAS_MEMORY_DATA_MOUNT=/home/artoriasx/artorias-data/search
```

然后：

```bash
sudo mkdir -p /home/artoriasx/artorias-data/{server,search}
sudo chown -R 10001:10001 /home/artoriasx/artorias-data
```

不要把 SQLite 放到 `/Users/...` 的只读或 virtiofs 共享目录；默认命名卷最稳。

## 7. 启动 Compose

```bash
docker compose --env-file .env config --quiet
docker compose --env-file .env up --build -d
```

查看状态：

```bash
docker compose ps
docker compose logs -f memory
docker compose logs -f api gateway
```

`runtime-a` 有 healthcheck，API 会等它；`runtime-b` 不阻塞启动。

验证 Memory：

```bash
set -a
. ./.env
set +a

curl -fsS -H "Authorization: Bearer $ARTORIAS_MEMORY_TOKEN" \
  http://127.0.0.1:18766/readyz
```

## 8. 把 API / Gateway 暴露给 Mac

当前 Compose 使用 `network_mode: host`，服务绑定 VM 的 `127.0.0.1`。Mac 需要端口转发。

### 推荐：Lima portForwards

编辑 `~/.lima/artorias/lima.yaml`：

```yaml
portForwards:
  - guestIP: "127.0.0.1"
    guestPort: 18765
    hostIP: "127.0.0.1"
    hostPort: 18765
  - guestIP: "127.0.0.1"
    guestPort: 18769
    hostIP: "127.0.0.1"
    hostPort: 18769
  # 可选：Memory 调试
  - guestIP: "127.0.0.1"
    guestPort: 18766
    hostIP: "127.0.0.1"
    hostPort: 18766
```

重启：

```bash
limactl stop artorias
limactl start artorias
```

验证：

```bash
curl -I http://127.0.0.1:18765/
curl -I http://127.0.0.1:18769/
```

### 备选：SSH 隧道

```bash
limactl show-ssh artorias
```

按输出使用 SSH 配置转发：

```bash
ssh -F ~/.lima/artorias/ssh.config lima-artorias -N \
  -L 18765:127.0.0.1:18765 \
  -L 18769:127.0.0.1:18769
```

SSH 转发支持 HTTP、SSE 和 WebSocket；如果中间再加 Nginx，需要转发 `Upgrade` 并关闭 SSE 缓冲。

## 9. 在 Mac 上注册并连接本机

### 方式 A：通过本地 Artorias 网页

```bash
cd /path/to/artorias-assistant
uv run --locked artorias-assistant --no-browser
```

打开：

```text
http://127.0.0.1:8765
```

1. 点击左下角头像，在本地弹窗登录云端账号。如需注册，注册成功后再登录。
2. 打开「设置 → 设备管理」，点击「绑定此设备」。
3. 点击「发布本机工作空间」，选择只读或读写并选定目录。

可以在启动本地 App 前指定云端服务和 Gateway 地址：

```bash
export ARTORIAS_LOCAL_CLOUD_URL=http://127.0.0.1:18765
export ARTORIAS_LOCAL_GATEWAY_URL=http://127.0.0.1:18769
```

### 方式 B：命令行注册

先通过云端 `/api/auth/login` 获取短期账户令牌，然后：

```bash
cd /path/to/artorias-assistant

uv run --locked artorias-device register \
  --api-url http://127.0.0.1:18765 \
  --gateway-url http://127.0.0.1:18769 \
  --name 'My Mac'

uv run --locked artorias-device workspace --access write
uv run --locked artorias-device run
```

`register` 会提示粘贴账户令牌。`workspace` 省略 `--folder` 时会打开 macOS 目录选择器；也可以指定：

```bash
uv run --locked artorias-device workspace \
  --access write \
  --folder /Users/you/Projects/demo
```

Device 注册后保存 token 和本机路径，不需要手工维护 `device.json`。

## 10. 验证清单

### 10.1 容器

```bash
cd /home/artoriasx/work/artorias-assistant/deploy/cloud
docker compose ps
docker compose logs --tail=50 api gateway runtime-a
```

期望：`memory`、`runtime-a`、`runtime-b`、`api`、`gateway`、`runtime-router` 都处于 running。

### 10.2 浏览器

打开：

```text
http://127.0.0.1:18765
```

注册/登录后应能看到：

- 云端会话；
- 「设置 → 模型设置」下的个人 Provider 凭证；
- 「设置 → 设备管理」下的已发布目录和设备在线状态。

### 10.3 设备在线

在本地 Artorias 的「云端账户」里应显示设备在线；或查 Gateway：

```bash
set -a
. /home/artoriasx/work/artorias-assistant/deploy/cloud/.env
set +a

# location 以实际注册结果为准
curl -sS \
  -H "Authorization: Bearer $ARTORIAS_GATEWAY_RUNTIME_TOKEN" \
  http://127.0.0.1:18769/routes/<location>/presence
```

### 10.4 执行任务

在云端浏览器：

1. 保存个人 Provider API Key；
2. 新建会话；
3. 选择已发布的本机 workspace；
4. 提交一个简单任务，例如“列出当前目录”；
5. 在 Mac 上处理审批；
6. 确认任务结果和时间线。

### 10.5 可选：启用 Shell 工具

默认 `ARTORIAS_COMMAND_SHELL=0`。如果要在设备上验证 `run_command`，在 `.env` 中改为：

```dotenv
ARTORIAS_COMMAND_SHELL=1
```

然后重建/重启两个 Runtime：

```bash
docker compose --env-file .env up -d runtime-a runtime-b
```

实际是否可用、是否需要审批，由 Device 的沙箱和执行后端决定。

### 10.6 可选：使用 PostgreSQL

默认是 SQLite。使用 PostgreSQL 时，**API、Runtime A/B、Gateway** 共用业务数据库 `artorias`。Memory 使用同一实例上的 `artorias_memory` 数据库。任务和会话检索索引及 Device 状态仍用 SQLite。

#### 方式 A：在 VM 内启动 PostgreSQL 容器

仓库已提供 [postgres-local.yaml](postgres-local.yaml)，它负责启动 PostgreSQL 并创建缺失的 Memory 数据库。[postgres.yaml](postgres.yaml) 分别注入业务和记忆 DSN。

1. 在 `.env` 设置密码和 DSN：

   ```dotenv
   ARTORIAS_POSTGRES_PASSWORD=change-me
   ARTORIAS_POSTGRES_DSN=postgresql://artorias:change-me@127.0.0.1:5432/artorias
   ARTORIAS_MEMORY_DSN=postgresql://artorias:change-me@127.0.0.1:5432/artorias_memory
   ```

   密码建议先用字母数字，避免 URL 特殊字符；有特殊字符时要做 URL 编码。

2. 启动：

   ```bash
   docker compose --env-file .env \
     -f compose.yaml \
     -f postgres.yaml \
     -f postgres-local.yaml \
     up --build -d
   ```

   `postgres-local.yaml` 使用 `postgres:16`、host 网络和命名卷 `postgres-data`，监听 VM 的 `127.0.0.1:5432`。

3. 验证：

   ```bash
   docker compose --env-file .env \
     -f compose.yaml -f postgres.yaml -f postgres-local.yaml ps

   docker compose --env-file .env \
     -f compose.yaml -f postgres.yaml -f postgres-local.yaml \
     exec postgres psql -U artorias -d artorias -c '\dn'
   ```

   Runtime 首次启动会创建 `artorias_runtime` schema 和业务表。

4. 备份：

   ```bash
   docker compose --env-file .env \
     -f compose.yaml -f postgres.yaml -f postgres-local.yaml \
     exec -T postgres pg_dump -U artorias -d artorias > artorias.sql
   ```

5. 停止时也要带同样的文件组合：

   ```bash
   docker compose --env-file .env \
     -f compose.yaml -f postgres.yaml -f postgres-local.yaml down
   ```

   `postgres-data` 卷默认保留；`down -v` 会删除数据库。

#### 本地 PostgreSQL + 代理的完整启动命令

如果 Docker Hub、ghcr.io 和 PyPI 都需要走 Mac 代理，完整顺序如下。

`deploy/cloud/.env` 至少包含：

```dotenv
ARTORIAS_POSTGRES_PASSWORD=change-me
ARTORIAS_POSTGRES_DSN=postgresql://artorias:change-me@127.0.0.1:5432/artorias
ARTORIAS_MEMORY_DSN=postgresql://artorias:change-me@127.0.0.1:5432/artorias_memory
```

先在本地 Dockerfile 临时加入 4.3 节的 `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` ARG 和 RUN 前缀，然后：

```bash
cd /home/artoriasx/work/artorias-assistant/deploy/cloud

# 1. 构建应用镜像（uv 下载通过代理，超时 600 秒）
docker compose --env-file .env \
  -f compose.yaml -f postgres.yaml -f postgres-local.yaml \
  build \
  --build-arg HTTP_PROXY=http://host.lima.internal:8118 \
  --build-arg HTTPS_PROXY=http://host.lima.internal:8118 \
  --build-arg NO_PROXY=localhost,127.0.0.1,::1 \
  --build-arg UV_HTTP_TIMEOUT=600

# 2. 启动 PostgreSQL + 所有服务
docker compose --env-file .env \
  -f compose.yaml -f postgres.yaml -f postgres-local.yaml \
  up -d

# 3. 检查
docker compose --env-file .env \
  -f compose.yaml -f postgres.yaml -f postgres-local.yaml ps

docker compose --env-file .env \
  -f compose.yaml -f postgres.yaml -f postgres-local.yaml \
  exec postgres psql -U artorias -d artorias -c '\dn'
```

说明：

- **基础镜像拉取**（`python:3.12-slim`、`postgres:16`、`ghcr.io/astral-sh/uv`）走 Docker daemon 代理，见 4.2。
- **`uv sync` 下载依赖**走构建参数代理，见 4.3；`up --build` 不会带上这些参数。
- 构建成功后可以删除 Dockerfile 里临时加入的代理配置，再执行 `up -d`，不影响已构建镜像。

#### 方式 B：使用外部 PostgreSQL

如果 VM 外已有 PostgreSQL：

```dotenv
ARTORIAS_POSTGRES_DSN=postgresql://user:pass@host:5432/artorias
ARTORIAS_MEMORY_DSN=postgresql://memory_user:pass@host:5432/artorias_memory
```

然后只加 `postgres.yaml`：

```bash
docker compose --env-file .env \
  -f compose.yaml -f postgres.yaml up --build -d
```

`postgres.yaml` 使用已运行的 PostgreSQL 和预先创建好的两个数据库，分别给 API/Runtime/Gateway 和 Memory 注入 DSN。

#### 注意

- PostgreSQL 模式要求 `ARTORIAS_RUNTIME_LEASED=1`、多用户/自助注册、独立 Memory；Compose 默认已满足。
- 旧 SQLite 数据不会自动迁移到 PostgreSQL；切换前备份，切换后使用新库。
- `postgres-local.yaml` 的 5432 只适合 VM 内访问，不要把端口暴露到公网。
- 如果 5432 被占用，改 PostgreSQL 服务端口和 DSN，或改用外部 PostgreSQL。

### 10.7 数据

```bash
docker volume ls | grep artorias-split
docker volume inspect artorias-split_server-data --format '{{.Mountpoint}}'
docker volume inspect artorias-split_search-data --format '{{.Mountpoint}}'
```

默认数据在 VM 的 Docker 卷里，不在 Mac 上。

## 11. 停机与数据

```bash
cd /home/artoriasx/work/artorias-assistant/deploy/cloud
docker compose --env-file .env down
```

如果启动时用了 `postgres.yaml` / `postgres-local.yaml`，停机也必须带同样的 `-f` 组合：

```bash
docker compose --env-file .env \
  -f compose.yaml -f postgres.yaml -f postgres-local.yaml down
```

保留卷；下次 `up` 继续使用。

删除数据（不可恢复）：

```bash
docker compose --env-file .env down -v
```

停止 VM：

```bash
limactl stop artorias
```

备份命名卷：

```bash
limactl shell artorias

docker run --rm \
  -v artorias-split_server-data:/data \
  -v /home/artoriasx:/backup \
  alpine tar czf /backup/server-data.tgz -C /data .

exit
limactl copy artorias:/home/artoriasx/server-data.tgz .
```

## 12. 常见问题

### `brew install lima` 下载失败

如果日志出现 `Bottle missing, falling back to the default domain` 或 `HTTP/2 ... PROTOCOL_ERROR`，说明镜像缺少 Lima bottle 后回退到 `ghcr.io`：

```bash
rm -rf "$(brew --cache)/downloads/"*lima*

env -u HOMEBREW_BOTTLE_DOMAIN -u HOMEBREW_API_DOMAIN \
  HOMEBREW_CURL_RETRIES=5 \
  HOMEBREW_NO_AUTO_UPDATE=1 \
  brew install lima
```

仍然失败时可直接下载官方二进制：

```bash
mkdir -p ~/opt/lima && cd ~/opt/lima
curl -4 -fL --http1.1 -o lima.tar.gz \
  https://github.com/lima-vm/lima/releases/download/v2.2.1/lima-2.2.1-Darwin-arm64.tar.gz
tar xzf lima.tar.gz
./bin/limactl --version
export PATH="$HOME/opt/lima/bin:$PATH"
```


### `Read-only file system`

- 不要直接 clone 到 `/Users/...`；
- clone 到 `/home/artoriasx/work`；
- 或把 `~/Projects` 挂成 `writable: true`；
- `init_config.py` 也必须在可写目录执行。

### Docker pull 超时 / `162.125.83.1`

- 先查 DNS；
- 在 VM 里用 `curl --proxy http://host.lima.internal:8118 ...` 验证代理；
- 给 Docker daemon 配置 systemd 代理；
- 检查 `docker info | grep -i proxy`；
- 仍不行再考虑可信镜像加速。

### API 打不开

```bash
# VM 内
ss -ltnp | grep 18765

# Mac
curl -v http://127.0.0.1:18765/
```

检查 Lima `portForwards` 或 SSH 隧道。

### Device 不在线

- `gateway` 是否 running；
- Gateway 地址是否为 `http://127.0.0.1:18769`（Mac 转发后的地址）；
- Device token 是否有效；
- 查看 `docker compose logs gateway`；
- 浏览器和 device 必须能访问同一个 Gateway。

### SSE 不流式

- SSH/Lima 转发不会缓冲；
- 如果中间有 Nginx，关闭 `proxy_buffering`；
- 确认没有企业代理截断长连接。

### WebSocket 连接失败

- Gateway 默认使用 `/devices/{location}/ws` 和 `/routes/{location}/ws`；
- 代理必须转发 `Upgrade` / `Connection`；
- Lima/SSH 端口转发是 TCP 级，通常不需要额外配置。
