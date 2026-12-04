# run_command 架构与授权设计

状态：已确认，按本方案实施。首期只实现 macOS Seatbelt；Linux/Windows 保留同一接口，后续接入。

## 1. 目标与边界

`run_command` 从“白名单命令 + 单一 cwd”改为分层执行：

```
run_command 工具（facade）
  └─ CommandDispatcher（按 workspace 绑定与能力选择执行环境）
       ├─ LocalRunner（用户机器，经认证的 runner）
       │    └─ ShellExecutor.resolve/execute
       │         └─ Sandbox.confine（首期 Seatbelt）
       │              └─ Subprocess.spawn（bash -c）
       └─ RemoteRunner（预留；同一 ShellExecutor 协议）
```

- **授权层**回答“用户是否同意这次操作”，负责意图、可审计与撤销。
- **命令层**回答“运行的是哪个可执行文件/子命令”，防止同名替换并让用户知情。
- **沙箱层**回答“进程实际能读/写什么”，是真正的安全边界；命令授权不能替代沙箱。
- 首期不实现 Linux/Windows 沙箱、云端执行器和持久后台任务；接口保持可扩展。

## 2. 执行模式

当前工具只暴露：

| mode | 进程看到的项目 | 对真实文件的影响 |
|---|---|---|
| `workspace_ro` | 真实工作目录，只读 | 原文件受沙箱写保护 |
| `workspace_rw` | 真实工作目录，可写 | 创建、覆盖、移动、删除立即生效；超时/失败可能部分生效 |

`isolated` 与 `workspace_copy` 从工具契约和兼容层删除；`PythonRequest` 仅保留 `workspace_ro` / `workspace_rw`。`run_python` 与 `run_command` 都只做就地执行。

## 3. 授权模型

### 3.1 DirectoryGrant

```text
DirectoryGrant {
  root: absolute canonical path,
  identity: (dev, ino),
  access: "read" | "write",       // write 隐含 read
  workspace_id, location_id,
  duration: "once" | "run" | "session",
  expires_at
}
```

### 3.2 CommandGrant

```text
CommandGrant {
  capability: "rg" | "git-status" | "ruff-format" | "bash" | ...,
  executable: absolute path,
  executable_sha256: string,
  subcommand: string | null,
  access: "read" | "write",       // 该命令允许产生的最大效果
  root_scope: workspace | subtree | exact,
  duration: "once" | "run" | "session",
  expires_at
}
```

命令维度采用 **capability + exact invocation**：

- capability：可执行文件 + 子命令/允许选项 + 最大 access；用于后续 `rg`、`git status`、`ruff format` 等可模板化命令。
- exact：完整 argv/hash；用于无法模板化的命令，默认只允许 once/run。
- 首期 `bash -c` 作为唯一的 `shell` capability：部署默认关闭；开启后每次调用单独审批（once），审批卡展示完整 command 与 hash，不提供 session 级 shell 授权。
- `permissions` 已支持 `resource_kind='command'` 的会话级 grant；首期 shell 不使用持久命令 grant，后续 capability 命令再接入。

### 3.3 Call Authorization

```text
CommandAuthorizationRequest {
  call_id, session, run, task, step,
  location: { kind, location_id, workspace_id },
  command: { capability, executable, executable_sha256, argv, command_hash },
  cwd, read_roots[], write_roots[],
  access: { read, write, execute },
  sandbox: { backend, mode, enforcement, profile_hash },
  constraints: { timeout_ms, max_output_bytes, network },
  justification
}
```

请求由 dispatcher 从**实际执行计划**生成，不信任模型直接填写的路径/命令；审批绑定 `plan_hash`，任何字段变化都重新审批。

### 3.4 判定

```text
allow =
  deployment_policy.allows(command, roots, access, network)
  AND directory_grants.cover(read_roots, "read")
  AND directory_grants.cover(write_roots, "write")
  AND command_grants.cover(command, roots, access)
```

缺少的 grant 一次性列出并审批；用户可一次批准“读 B + 写 C + 命令写权限”。

### 3.5 默认策略

| 场景 | 默认 |
|---|---|
| 工作区内 `rg` / `git status` 只读 | 自动允许并记录审计 |
| 工作区内 `ruff format` 写入 | 每次审批，默认 run 级 |
| 外部目录读 | 审批；可 remember 到 session（只读） |
| 外部目录写 | 每次审批，默认 once/run，不默认 session |
| `bash -c` | 部署默认关闭；开启后 once-only，必须 full enforcement |
| network | 默认 `none`，独立字段，不由命令决定 |

## 4. 执行与沙箱

### 4.1 请求解析

```text
CommandRequest {
  command: str                 // 传入 bash -c
  mode: workspace_ro | workspace_rw
  working_directory: str | null
  read_roots: string[]         // 额外只读目录
  write_roots: string[]        // 仅 workspace_rw
  timeout_seconds: int         // 1..300
  justification: str
}
```

规则：

- `cwd` 必须落在某个读根内；`working_directory` 不能扩大权限。
- Runner 在准备计划时确定有效目录，审批卡和沙箱共用这份计划。默认目录是 `working_directory`，省略时为工作区根目录。
- `workspace_ro` 可读取工作目录和获准的额外只读根。
- `workspace_rw` 还可修改工作目录和获准的额外读写根。可写根也可读取。
- 根路径必须 canonical、拒绝符号链接、`..`、受保护路径（`.git`、`.env`、`.ssh`、数据目录），read/write 不得重叠。
- 审批后记录 `(dev, ino)`，执行前复核；目录被替换/挂载变化则重新审批。

### 4.2 ShellExecutor

```text
resolve(request, policy) -> ShellExecSpec {
  argv: ["bash", "-c", request.command],
  cwd, timeout, stdout_max_bytes,
  env, sandbox_policy
}
execute(spec) -> ShellResult {
  exit_code, signal, timed_out, aborted,
  stdout, stderr, sandbox_facts
}
```

- 每次调用新起非登录 `bash -c`，不读 rc，不保留 shell 状态。
- 环境清理：移除凭据类变量，固定 PATH，注入 `ARTORIAS_WORK_DIR`；不向模型暴露 env/stdin。
- 输出有界收集，超限保留尾部并写 spill 文件。
- 超时/取消终止整个进程组（TERM→KILL）。

### 4.3 Sandbox.confine（首期 Seatbelt）

- `deny default`。
- 允许读：系统库/运行时、workspace、read roots、临时目录。
- 允许写：write roots、临时目录；`read-only` 只允许 `/dev/null` 等必要 sink。
- 允许执行：`/bin`、`/usr/bin`、`/usr/local/bin`、`/opt/homebrew/bin` 等受信任目录中的二进制；拒绝 workspace 内同名可执行文件。
- 网络：默认 deny；`network` 策略单独控制。
- 进程：按需允许 `process-fork`；限制 `process-exec`。
- 额外拒绝：`.git` 写入、`.env`/`.ssh`/`.aws` 读写、数据目录。
- 无法落实策略 → `SANDBOX_UNAVAILABLE`，绝不无沙箱执行。

### 4.4 Subprocess

- 使用 `asyncio.create_subprocess_exec`（不经 shell 二次解释）。
- stdout/stderr 有界收集；完整流写临时 spill 文件。
- 进程组终止；等待完全退出。
- 结果包含 `effects`：`workspace_rw` 为 `workspace_may_have_changed`。

## 5. 授权交互

- 复用 `interrupt()` 审批；新增 `approval.requested` 的 `kind=command_authorization`。
- 审批卡展示：命令路径 + sha256 + 完整 command、位置/workspace、cwd、读/写目录、sandbox 模式与 enforcement、network、timeout、effects、时长。
- 操作：allow once / allow for run / allow for session（仅策略允许时）/ deny。
- 拒绝后返回工具错误，不自动换命令重试。
- 目录 identity、可执行文件 hash、plan_hash 任一变化 → 重新审批。

## 6. 数据、事件与接口

- `directory_grants`：复用/扩展现有 permissions 存储。
- `command_grants`：后续 capability 命令使用；复用 `permissions` 的 `resource_kind='command'` 记录 capability、executable sha256、root_scope、access、expires。首期 shell 只做逐次审批。
- 事件：首期沿用 `approval.requested` / `approval.closed` 与 `tool.call` / `tool.result`；结果带 `execution_id`、`mode`、`effects`、`sandbox`。`command.started/finished` 作为后续细化事件。
- API：沿用会话审批/权限接口；新增授权列表与撤销（命令 grant 与目录 grant 统一）。
- 日志：结果只回传有界 stdout/stderr；完整日志通过受权限控制的接口读取。

## 7. 兼容层移除

删除：

- `PythonRequest` 的 `isolated` / `workspace_copy`、`CommandRequest` 的 `isolated`；
- `ExecutionService.prepare/execute/publish/recover` 的旧暂存路径、`execution_publications`；
- `workspace_runner` 的 `isolated` / `workspace_copy` 分支；
- `command_arguments` 白名单与 `run_command` 旧路径；
- `ARTORIAS_PYTHON_BACKEND`、`ARTORIAS_INPUT_DIR` / `ARTORIAS_OUTPUT_DIR` / `ARTORIAS_MODE` 等旧暂存 env；
- 覆盖旧模式的测试与文档段落。

保留：`run_python` 的就地 `workspace_ro` / `workspace_rw`。

## 8. 实施顺序

1. 删除兼容层，收敛 `PythonRequest`/`CommandRequest`。
2. 新增 shared 命令/授权模型，实现 `DirectoryGrant` / `CommandGrant` 存储与判定。
3. 实现 `ShellExecutor`、`SeatbeltSandbox`、`Subprocess`。
4. 实现 `LocalRunner`、`CommandDispatcher`，接入 `run_command`。
5. 接入审批、事件、权限撤销与 UI。
6. 测试：只读/读写、额外读 B/写 C、符号链接/越界、命令 hash、超时/取消、Seatbelt 拒绝、无沙箱失败关闭。

## 9. 验收

- `run_command` 只能通过 dispatcher → local runner → shell → seatbelt → subprocess 执行。
- 无沙箱后端时失败关闭，不静默无隔离运行。
- workspace_ro 写入被 Seatbelt 拒绝；workspace_rw 可写 cwd/write_roots，不能写其他目录。
- 读 B/写 C 的多根场景通过一次授权完成，审批卡显示全部根。
- 命令/目录/plan 变化后旧授权失效。
- 旧 `isolated` / `workspace_copy` 无工具入口、无运行时路径。
