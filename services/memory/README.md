# Artorias Memory Service

Memory Service 是独立 Python 项目。该目录包含 HTTP 服务、分词与索引引擎、
SQLite 数据库管理、容器构建配置和独立测试。它可以从本目录完成构建和安装。

## 本地启动（macOS / Linux）

需要 Python 3.11+ 和 uv。首次配置时，在仓库根目录执行以下命令：

```bash
test -f .env || cp .env.example .env
openssl rand -hex 32
```

将生成的随机值填入根目录 `.env` 中的 `ARTORIAS_MEMORY_TOKEN`。如果已经设置了令牌，继续使用原值。Assistant 与 Memory 使用相同的令牌。

从仓库根目录进入本目录，启动 Memory Service：

```bash
cd services/memory
uv run --locked --env-file ../../.env artorias-memory --host 127.0.0.1 --port 8766
```

首次运行时 uv 会安装本服务的依赖。只调试 Memory Service 时，可以在 `services/memory/` 目录设置 `export ARTORIAS_MEMORY_TOKEN='your-service-token'`，然后执行上面的启动命令，省略 `--env-file ../../.env`。Memory Service 不需要模型 API 密钥。

与 Assistant 联调时，保持 Memory 进程运行，再在另一个终端按[项目根目录 README](../../README.md)启动 Assistant。

## 使用 Docker Compose 启动

配置好仓库根目录的 `.env` 后，从 `services/memory/` 目录执行：

```bash
docker compose --env-file ../../.env up --build -d
docker compose --env-file ../../.env logs -f memory
```

Compose 将服务映射到 `127.0.0.1:8766`，索引库保存在 `search-data` 数据卷。使用 uv 启动时，索引库默认是 `services/memory/search-data/search.sqlite`，可用 `ARTORIAS_MEMORY_INDEX_DB` 修改。两种启动方式默认都使用 8766 端口，选一种运行。

API 提供 `/v1/search` 查询、`/v1/events` 应用索引变更、
`/v1/status` 查看版本和消费位置，以及 `/healthz` 和 `/readyz`。
服务数据库存储索引和消费游标。Task 原始数据及 outbox 由 Assistant 管理。

升级已有 Compose 部署时，使用原来的项目名和环境文件，并在启动命令加 `--remove-orphans`，以回收旧 `search` 容器。已有数据库路径和卷名沿用原配置。通过 uv 启动时，可用 `ARTORIAS_MEMORY_INDEX_DB` 和 `ARTORIAS_MEMORY_DB` 显式指向原文件。

## 回填历史会话

已有会话可从仓库根目录运行 `uv run --locked python scripts/backfill_session_memory.py --session <session-id>` 预览可回填轮数。停止使用同一 Runtime 数据库的 Runtime 后，加 `--apply` 写入并排入摘要队列，随后启动 Runtime 和 Memory。脚本保留现有摘要及其覆盖轮次的编号，只对未覆盖区间补录成功回合。失败、取消和没有最终回复的回合会跳过。

本地托管模式默认读取 Runtime 数据目录下的 `search/memory.sqlite`。自定义 SQLite 部署可指定 `--data` 和 `--memory-db`。云端运行时从部署环境读取 `ARTORIAS_POSTGRES_DSN` 和 `ARTORIAS_MEMORY_DSN`，并使用原有摘要阈值处理补录后的历史。

参数和写入前的操作见[历史回填脚本说明](../../scripts/backfill_session_memory.md)。

## Admin 调试台

Admin 随 Memory Service 一起启动。服务监听后，打开 [Admin 调试台](http://127.0.0.1:8766/admin)，输入 `ARTORIAS_MEMORY_TOKEN`，选择「就绪检查」并发送请求。收到 HTTP 200 和 `{"status":"ready"}`，表示服务可读取索引。收到 HTTP 401 时，检查输入的令牌是否与服务启动时读取的值一致。

页面提供 JSON 请求编辑器、示例和完整 HTTP 状态及响应。所有请求沿用服务的 Bearer 认证，令牌只保留在当前页面的输入框中。

默认允许 `tasks`、`owner_tasks` 和 `interactions` 集合。要运行页面的写入示例，在根目录 `.env` 中设置 `ARTORIAS_MEMORY_INDEX_COLLECTIONS=tasks,owner_tasks,interactions,tasks_sandbox`，然后重新运行对应的启动命令。若直接用环境变量启动，在终端导出同一设置后重启。
在「索引事件」接口载入并发送「初始化快照」「新增文档」「更新文档」，然后切到「搜索」
发送示例请求。首次初始化使用序号 1，后续使用集合状态接口返回的 `last_seq + 1`。
调试现有 Task 搜索时，将查询 JSON 的集合、分区及投影版本改为实际值。

在线 Assistant 管理 `tasks` 集合的事件序号。手工变更这个集合会影响 outbox 同步，
而且只更新搜索投影。测试写入请使用测试集合或单独的索引数据库。

## 测试

在本目录运行：

```bash
uv run --locked --extra dev pytest
```

## 会话记忆（P0/P1）

当前服务同时提供原有 Task Search 和内部 `/v2/memory` API。Task 搜索使用 SQLite 索引，Memory 默认在同目录创建独立的 `memory.sqlite`。可用 `ARTORIAS_MEMORY_DB` 更改 Memory 的 SQLite 路径。

- **本地托管**。在 Assistant 的 `.env` 设置 `ARTORIAS_MEMORY_ENABLED=1`，用 `uv sync --extra memory` 安装后按原方式启动。托管子进程同时提供任务检索和会话记忆 API，Memory Worker 在托管子进程内领取摘要任务，通过 Runtime 内部接口调用当前会话所选模型。
- **云端**。在 Runtime 开启 `ARTORIAS_MEMORY_ENABLED=1`。在服务端设置专用的 `ARTORIAS_MEMORY_DSN` 以使用 PostgreSQL，角色应能创建 `artorias_memory` schema 和表。Docker 镜像包含 PostgreSQL 依赖。单独运行服务源码时使用 `uv sync --locked --extra postgres`。Cloud Compose 在 Memory 进程内启动摘要 Worker。为云端独立配置 Memory database 与角色。
- **服务间通信**。Runtime 通过 `ARTORIAS_MEMORY_URL` 连接 Memory。任务检索、会话记忆和就绪检查共用 `ARTORIAS_MEMORY_TOKEN`。Runtime 和 Memory 服务应配置同一个值。仅向受信 Runtime 暴露内部接口。
- **来源回访**。本地托管启动器自动配置。外部部署在两端启用 `ARTORIAS_MEMORY_ENABLED=1`，两端设置相同的 `ARTORIAS_MEMORY_SOURCE_TOKEN`（至少 32 位可打印 ASCII）。在 Memory 端设置 `ARTORIAS_MEMORY_SOURCE_URL` 为 Runtime 内部地址。两个 Compose 联合部署提供默认回访地址。Runtime 仅在启用功能时注册来源接口。
- **摘要触发**。默认保留最近 4 个已完成交互，较早的未摘要来源达到约 12,000 字符时开始提炼。可在 Memory 进程修改 `ARTORIAS_MEMORY_RECENT_PAIRS` 和 `ARTORIAS_MEMORY_SUMMARY_CHARS`。摘要来自功能开启后提交的完整交互。它进入 Planner 和普通 Chat，不进入 Step 或 Unit 模型上下文。
- **恢复与积压**。业务库 `memory_outbox` 持久化待投递来源引用，已确认投递从 Outbox 移除。暂时失败会退避，达到 8 次时保留记录以供排查。Memory 摘要待办使用有期限的租约，未发布的摘要可接管。恢复故障后，运营人员可在业务库中为已核对的失败事件重置 `failed`、`attempts` 和 `retry_at`。摘要待办达到重试上限后，可由同一会话下一次完成交互重新激活。

## 查询和搜索记忆

- `POST /v2/memory/sessions/read` 读取单个会话的当前摘要。
- `POST /v2/memory/preferences/read` 读取用户偏好及版本。
- `POST /v2/memory/search` 用关键词匹配当前会话摘要与该用户生效的偏好，接受 `source`、`owner`、`session`、`query`，可选 `kinds`（`summary`、`preference`）与 `limit`。摘要命中返回消息引用、摘要版本及覆盖游标。使用 Memory 的 Bearer 令牌，由受信调用方提供已验证的作用域。Admin 调试台可调用该接口。

## 用户级显式偏好（P2 A）

开启 `ARTORIAS_MEMORY_ENABLED=1` 后，可以发送以下独立消息。命令在 Planner 之前执行，保存结果由服务确认。

| 操作 | 示例 |
| --- | --- |
| 设置默认语言 | `以后用中文` |
| 记住偏好 | `记住：语气=直接` 或 `/memory remember tone=direct` |
| 纠正已有偏好 | `纠正：语言=英文` |
| 忘记偏好 | `忘记：语言` 或 `/memory forget language` |

支持语言、语气、详略和格式。识别使用上表中的格式和少量明确的预设句式。Planner 和普通 Chat 读取同一用户的确认值，本轮明确要求优先。运行时按已认证用户和来源库确定作用域。本地单用户使用部署身份。一次指令只处理一个偏好。

变更按原始用户消息做幂等与版本校验。忘记会清除存储值并保留版本和来源序号以拒绝延迟的旧写入。偏好在模型请求组装时读取，命令及其确认消息不参与会话摘要和自动历史注入。原始会话记录由会话系统管理。

### 新会话真实模型验证（F）

配置 `ARTORIAS_MODEL_PROVIDER`、`ARTORIAS_MODEL` 和对应供应商的 API key。项目现有模型目录需要能识别该模型。使用项目已安装的测试环境运行：

```bash
ARTORIAS_TEST_REAL_MEMORY=1 uv run --extra dev pytest -q -s \
  tests/test_session_memory.py -k 'real_model and sqlite'
```

测试用临时数据库和新建会话，将合成的交互文本发给配置的供应商。它检查摘要中的关键事实和来源引用、最近一轮的保留边界，并报告压缩前后的估算 token。测试范围为本次创建的样本。

## 项目记忆与执行召回（P2 B/C）

开启 `ARTORIAS_MEMORY_ENABLED=1` 后，在会话中用独立消息登记项目并管理已确认的项目约定。

| 命令 | 用途 |
| --- | --- |
| `/project register reports` | 把已授权的工作区目录登记为项目，重复登记会返回原项目 ID |
| `/project remember reports :: 输出报告使用 Markdown` | 保存一条由当前用户明确确认的项目事实 |
| `/project list reports` | 查看项目事实以及撤销所需的 ID |
| `/project forget reports :: <记忆 ID>` | 撤销该项目事实 |

Runtime 先验证工作区访问，再按设备或存储位置及最深项目根匹配。显式执行位置必须指向同一个已登记项目。没有显式位置时使用当前 Task 的工作区根。项目注册和来源关联保存在业务库，事实正文、版本与撤销状态保存在 Memory 库。

Step 和 Unit 独立按目标和约束选择项目事实。普通执行的首轮请求最多注入四条，根单元结合交付合成时可以主动检索。运行中的 `search_memory` 只返回当前项目的 ID 与版本，`read_memory` 选择下一次模型请求可加载的片段。每个线程最多四次不同查询、四条主动读取引用、八次有效读取请求。每次模型请求重新校验来源与版本，统一受模型输入预算限制。Checkpoint 记录工具回执中的引用，项目事实正文只在模型请求组装时注入。
