# Artorias Assistant

基于 Deep Agents 的本地个人助理：Web 对话、受管文件、代码分析、Python/命令执行、审批与事件回放。单用户、本机优先，数据保存在 `data/`。

## 快速启动

### 1. 安装

需要 Python 3.11+ 和 [uv](https://docs.astral.sh/uv/)：

```bash
uv sync --extra dev
```

`--extra dev` 同时安装测试依赖与本地 Search Service 包（`services/search`）。macOS 上 Python 执行默认使用原生 `uv + Seatbelt` 后端；其他平台默认使用 Docker，需要预先安装 Docker Desktop 并准备镜像：

```bash
docker pull python:3.12-slim
```

### 2. 配置

```bash
test -f .env || cp .env.example .env
openssl rand -hex 32    # 生成 Search Service 令牌
```

编辑 `.env`，至少填写模型与 Search 令牌：

```dotenv
ARTORIAS_MODEL_PROVIDER=deepseek
ARTORIAS_MODEL=deepseek-flash
DEEPSEEK_API_KEY=your-model-api-key

ARTORIAS_SEARCH_MODE=remote
ARTORIAS_SEARCH_URL=http://127.0.0.1:8766
ARTORIAS_SEARCH_TOKEN=your-random-search-token
```

模型必须支持工具调用。OpenAI / Anthropic 的密钥变量与地址变量见[模型配置](#模型)。

### 3. 启动 Search Service（终端一）

```bash
cd services/search
uv run --locked --env-file ../../.env artorias-search --host 127.0.0.1 --port 8766
```

服务监听 `127.0.0.1:8766`。可打开 [Admin 调试台](http://127.0.0.1:8766/admin)，输入 `ARTORIAS_SEARCH_TOKEN` 并发送「就绪检查」确认可读索引。

### 4. 启动 Assistant（终端二）

在仓库根目录：

```bash
uv run --locked --env-file .env artorias-assistant
```

默认自动打开浏览器到 <http://127.0.0.1:8765>；`--no-browser` 关闭自动打开，`--port` 覆盖端口。保持两个终端运行。Assistant 会自动启动索引同步 worker；HTTP 401 时检查两个服务的 `ARTORIAS_SEARCH_TOKEN` 是否一致。

### 嵌入式检索（可选，不启第二个服务）

```dotenv
ARTORIAS_SEARCH_MODE=embedded
```

使用进程内 SQLite 索引（保存在 `data/app.sqlite`），不需要 Search Service 与令牌；需要已安装 `--extra search`（`--extra dev` 已包含）。

## 核心能力

- **Agent 运行时**：真实 `create_deep_agent` 图循环；DeepSeek、OpenAI、Anthropic 原生适配；流式 `assistant.delta`、工具调用/结果、审批中断与恢复。
- **会话与时间线**：Session、Run、Task、TaskStep、WorkUnit；事件持久化到 SQLite，SSE 断线按 `after` 游标补读；网页按回合展示输入、过程事件与最终输出。
- **Task 与 WorkPlan**：业务任务路由与需求版本化；通用 WorkPlan 把步骤拆成有依赖的单元，按 `ARTORIAS_RUNTIME_WORKERS` 并发执行；单元失败/暂停可重试或补交；需要用户确认的交付进入评审（`accept` / `request_changes`）。
- **文件工具**：`project_*` 系列读写、移动、建目录、版本化变更计划、清点/搜索/批量读取；不可变 Blob 保存修改前后内容，支持冲突安全撤销。
- **代码分析**：文本检索与元数据清点（`project_inventory` / `project_search` / `project_read_many`）；目录树与单层列表；文件内容读取带版本与覆盖率。
- **代码执行**：`run_python` 隔离/工作副本与产物发布；macOS 原生 `uv + Seatbelt` 或 Docker；`run_command` 仅允许 `rg`、`git status`、`ruff format` 等受控命令。
- **审批与授权**：代码执行逐次审批；本机目录通过 `project_authorize` 获得 Run 级授权（可选择记住到 Session）；工作空间切换与持久授权可撤销。
- **检索**：独立 Search Service（默认远端）或嵌入式 SQLite 索引，按任务关键词召回；搜索同步 worker 保证索引一致。
- **安全边界**：本地单用户访问令牌、Host/Origin 校验、默认仅监听 loopback；脚本执行默认无网络（依赖安装阶段除外）；Docker 后端非 root、只读根文件系统并限制 CPU/内存/PID；macOS 原生后端用 Seatbelt 限制文件、网络与进程，并有超时和大小限制（暂无等效总磁盘/内存/CPU 配额）。

## 工具清单

| 工具 | 作用 |
|---|---|
| `project_tree` / `project_list` | 有界目录树（默认深度 2、最多 200 条）/ 完整单层列表（含隐藏项） |
| `project_read` / `project_read_many` | 按页读取单个文件 / 最多 8 个范围批量读取（带版本） |
| `project_inventory` / `project_search` | 元数据清点与分页 / 按名称、字面量或正则搜索 |
| `project_write` / `project_edit` / `project_delete` | 写入、唯一字面替换、删除（保留历史版本） |
| `project_move` / `project_mkdir` | 同设备移动/改名（源目标都需写权限）/ 创建目录 |
| `project_change_plan` / `project_change_apply` | 跨文件替换/补丁预览与版本化应用 |
| `project_authorize` | 申请本机绝对目录的读取/写入授权（可记住到 Session） |
| `run_python` | 隔离/工作副本执行 Python，产物按授权发布 |
| `run_command` | 受控命令：`rg`、`git status`、`ruff format` 等 |
| `task_result_read` | 任务模式下按引用分页读取已交付结果 |

## 目录结构

| 路径 | 职责 |
|---|---|
| `src/artorias_shared` | 领域协议、审批、工具、workspace |
| `src/artorias_device` | 本地文件/Blob/变更日志、Python 后端与沙箱 runner |
| `src/artorias_server` | API/SSE、Task/WorkPlan、调度器、runtime、模型适配、工具、workspace 路由、存储、搜索集成 |
| `src/artorias_web` | HTML、CSS、JavaScript 静态资源 |
| `src/artorias_local_app` | 本地一体化组装与启动 |
| `services/search` | 独立 Search Service（HTTP API、索引、Admin 调试台） |
| `data/` | 运行时数据库、Blob、执行产物、Python 环境等（不进 Git） |

服务端不导入设备实现；`artorias_local_app` 是组合根，负责注入本机连接器、执行后端与 runner。

## 配置

所有配置通过环境变量读取；`.env` 由启动器加载。下表覆盖当前代码读取的所有**用户可配**变量。

### 模型

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_MODEL_PROVIDER` | `openai` | 模型适配器：`deepseek` / `openai` / `anthropic` |
| `ARTORIAS_MODEL` | 无（必填） | 模型 ID，必须支持工具调用 |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | 无 | 对应厂商密钥，按 provider 读取 |
| `DEEPSEEK_BASE_URL` / `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` | 厂商官方地址 | 兼容端点地址 |
| `ARTORIAS_STRUCTURED_OUTPUT_MODE` | `auto` | 结构化输出协议：`tool` / `json_object` / `openai_schema` / `anthropic_schema`；`auto` 按厂商选择 |

内置 `model_metadata` 已登记 `deepseek-v4-pro`、`deepseek-flash`、`deepseek-v4-flash`（窗口与最大输出）。其他模型需在 `data/app.sqlite` 的 `model_metadata` 表登记，否则上下文预算返回 `model_metadata_missing`。登记方式见 [上下文预算](docs/design/context_compaction.md#10-当前代码接入与配置)。

### 数据与网络

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_DATA` | `./data` | 业务数据库、Blob、执行产物、Python 环境与 runner 数据的根目录 |
| `ARTORIAS_PORT` | `8765` | Web/API 端口，仅监听 `127.0.0.1` |
| `ARTORIAS_DEVICE_ID` | 首次初始化的随机 ID | 本机设备稳定标识；初始化后修改不会重命名已登记设备 |

### 工作空间与权限

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_WORKSPACE` | 无 | 新建 Session 的默认本机工作目录；已有 Session 保留原绑定 |
| `ARTORIAS_WORKSPACE_SANDBOX` | `auto` | 工作区命令沙箱：`auto`（macOS Seatbelt / bwrap / Docker）、`docker`、`seatbelt`、`bubblewrap` |

### 检索

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_SEARCH_MODE` | `remote` | `remote` 使用独立 Search Service；`embedded` 使用进程内 SQLite 索引 |
| `ARTORIAS_SEARCH_URL` | `http://127.0.0.1:8766` | Search Service 地址（remote） |
| `ARTORIAS_SEARCH_TOKEN` | 无 | Assistant 与 Search Service 共享的 Bearer 令牌；remote 必填 |
| `ARTORIAS_SEARCH_TIMEOUT` | `3` | 检索请求超时（秒） |
| `ARTORIAS_SEARCH_DB` | `search-data/search.sqlite` | Search Service 索引库路径（相对其工作目录） |
| `ARTORIAS_SEARCH_COLLECTIONS` | `tasks` | Search Service 允许的集合列表（逗号分隔） |

### Python 执行与沙箱

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_PYTHON_BACKEND` | `auto` | `auto`（macOS 原生，其他平台 Docker）、`macos-venv`、`docker` |
| `ARTORIAS_IMAGE` | `python:3.12-slim` | Docker 执行镜像；镜像必须预先存在，审批固定镜像内容 ID |
| `ARTORIAS_RUNNER_ROUTES` | 无 | 远程 runner 路由 JSON 文件；设置后 runtime 使用远程执行器 |
| `ARTORIAS_RUNNER_CONFIG` | 无 | runner 进程自身配置（由启动器注入，非用户配置） |

`run_python` 默认隔离执行：Docker 模式挂载只读 `/inputs`、代码 `/app`、临时 `/work` 与交付 `/outputs`；macOS 原生模式通过 `ARTORIAS_INPUT_DIR`/`ARTORIAS_OUTPUT_DIR`/`ARTORIAS_WORK_DIR` 和 argv 中的 `/inputs/…` 等前缀映射提供同等逻辑路径。`workspace_copy` 可提交副本变更，删除需显式授权。Docker 后端默认 120 秒（上限 300 秒），Docker CLI 自身的环境（如 `DOCKER_HOST`）沿用系统设置；macOS 原生后端用 `uv` 创建隔离环境并在 Seatbelt 下运行，可声明依赖但在审批后执行。


### 上下文与请求预算

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_REQUEST_MAX_BYTES` | `160000` | 单次模型请求的 UTF-8 字节上限；超限前压缩旧工具记录 |
| `ARTORIAS_CONTEXT_COMPACTION` | `deterministic` | 上下文压缩：`off` / `deterministic` / `hybrid`（hybrid 允许模型摘要） |
| `ARTORIAS_CONTEXT_HIGH_WATER` | `0.80` | 上下文高水位，达到后触发压缩 |
| `ARTORIAS_CONTEXT_TARGET` | `0.65` | 压缩目标水位，必须满足 `0 < target < high <= 1` |
| `ARTORIAS_CONTEXT_MAX_INPUT_TOKENS` | `0` | 输入 token 上限覆盖；`0` 使用模型元数据窗口 |
| `ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES` | `0` | 传输层字节上限覆盖；`0` 不限制 |

### WorkPlan 与调度

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_RUNTIME_WORKERS` | `4` | 工作单元并发 worker 数 |
| `ARTORIAS_ENABLE_SUBAGENTS` | `0` | `1` 启用 DeepAgents 内置子代理（`task` 工具） |
| `ARTORIAS_WORK_MODEL_CALLS` | `80` | 每个执行步骤的模型调用总预算 |
| `ARTORIAS_WORK_ATTEMPT_CALLS` | `24` | 单个工作单元单次尝试的模型调用预算 |

### 代码分析

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_PROJECT_ANALYSIS` | `1` | `0` 关闭 `project_inventory` / `project_search` / `project_read_many`，退回基础文件工具 |

### 远程 runtime（可选）

| 变量 | 默认 | 作用 |
|---|---|---|
| `ARTORIAS_RUNNER_ROUTES` | 无 | runner 路由 JSON：每项含 `kind`、`location_id`、`url`、`token_env`；用于 `artorias-server` 远程部署 |

### 脚本运行时环境（由程序注入，不是用户配置）

`ARTORIAS_INPUT_DIR`、`ARTORIAS_OUTPUT_DIR`、`ARTORIAS_WORK_DIR`、`ARTORIAS_IMPORT_DIR`、`ARTORIAS_MODE` 由 runner/沙箱注入给受控脚本，用于定位 `/inputs`、`/outputs`、`/work` 与导入路径。

### 测试专用

| 变量 | 作用 |
|---|---|
| `ARTORIAS_TEST_DOCKER` | `1` 时运行真实 Docker 集成测试 |
| `ARTORIAS_SEARCH_MODE=embedded` | 单元测试由 `tests/conftest.py` 自动设置，使用嵌入式索引 |

以上各节覆盖当前代码与 `services/search` 读取的全部用户可配环境变量；`ARTORIAS_RUNNER_CONFIG`、脚本注入变量（`ARTORIAS_INPUT_DIR` 等）与 `ARTORIAS_TEST_DOCKER` 属于内部/测试用途，未列入 `.env.example`。

## 数据与排障

| 路径 | 内容 |
|---|---|
| `data/app.sqlite` | 会话、消息、Run/Job、事件、Task/WorkPlan、审批、评审、执行记录 |
| `data/checkpoints.sqlite` | LangGraph 检查点 |
| `data/blobs/`、`data/cloud/blobs/` | 本机/托管云空间的文件内容备份 |
| `data/executions/` | `run_python` 产物与日志 |
| `data/python-envs/` | macOS 原生 Python 环境 |
| `data/workspace-runner/` | 工作区命令 runner 状态 |
| `data/workspaces/` | 未指定 `ARTORIAS_WORKSPACE` 时的默认工作目录 |

重置业务数据与 Blob（先停止 Assistant）：

```bash
uv run python scripts/reset_local_data.py          # 预览
uv run python scripts/reset_local_data.py --apply  # 确认清理
```

脚本删除 `app.sqlite`、`checkpoints.sqlite` 及本地/云端 Blob；工作空间文件与 `data/executions/` 保留。事件清单见 [events 参考](docs/reference/event_catalog.md)。

常见问题：

- `run.failed`：检查模型名、密钥、base URL 与工具调用支持；上下文超限时调大 `ARTORIAS_REQUEST_MAX_BYTES` 或缩小读取范围。
- Search 401：两个服务的 `ARTORIAS_SEARCH_TOKEN` 必须一致；连接失败检查 URL/端口与 `ARTORIAS_SEARCH_MODE`。
- Python 执行失败：macOS 检查 `uv` 与 Seatbelt；Docker 检查 Docker Desktop、镜像与 `ARTORIAS_IMAGE`。
- 工作区命令被拒：`run_command` 只允许受控命令；其他命令请改用 `run_python` 或项目工具。

## 测试

```bash
uv sync --extra dev
uv run pytest -q
```

可选的真实 Docker 集成：

```bash
ARTORIAS_TEST_DOCKER=1 uv run pytest tests/test_python_execution.py::test_local_docker_integration -q
```

Search Service 自身测试：

```bash
cd services/search
uv run --locked --extra dev pytest
```

测试使用模型替身、临时 SQLite 与临时目录；真实厂商 API、Docker 容器与 macOS 原生执行需在目标机器验收。

## 设计文档

- [本机 Deep Agents 架构](docs/architecture/local_deepagents_architecture.md)
- [云端 Runtime 架构](docs/architecture/cloud_runtime_architecture.md)
- [产品概览](docs/product/personal_assistant_product_overview.md)
- [Task 设计](docs/design/task_design.md) / [通用 WorkPlan](docs/design/general_task_work_plan.md)
- [Workspace 设计](docs/design/workspace_design.md) / [权限设计](docs/design/permissions.md)
- [项目分析工具](docs/design/project_tooling.md) / [分析运行时](docs/design/project_analysis_runtime.md)
- [Python 执行设计](docs/design/run_python_design.md) / [本地 Python 环境](docs/design/local_python_venv.md)
- [上下文压缩](docs/design/context_compaction.md) / [结构化输出](docs/design/structured_model_output.md)
- [Search 独立部署](docs/design/search_service_deployment.md) / [Search Service README](services/search/README.md)
- [事件清单](docs/reference/event_catalog.md)
- [版本记录](CHANGELOG.md) / [v0.8 发布说明](docs/releases/release_v0.8.md) / [v0.6 发布说明](docs/releases/release_v0.6.md)

## 已知边界

- 单用户本地模式，不是多租户；Web 令牌与 Host/Origin 校验面向本机。
- 云端工作空间是单机托管目录，不是对象存储；远程设备 RPC、共享数据库、多进程 Worker 与分布式调度未实现。
- 未接入邮件、购物、社交、Web 搜索、MCP、长期记忆；`explore_code` 只读研究子图未实现。
- 多文件提交不是原子事务；外部编辑器不遵循 Agent 锁时仍有极窄检查-替换窗口。
