# 回填会话历史摘要

`backfill_session_memory.py` 用于处理已有对话、但部分成功回合还没有登记到 `interaction_commits` 的会话。脚本一次处理一个会话，补录成功回合并通过 Runtime 的 outbox 通知 Memory。

## 本地使用

在仓库根目录运行，把 `SESSION_ID` 替换成会话 ID。

```bash
uv run --locked python scripts/backfill_session_memory.py --session SESSION_ID
```

默认只预览，可以在 Agent 运行时执行。输出会说明可回填多少轮，以及现有摘要覆盖到第几轮。显示「原摘要覆盖到第 0 轮」表示该会话还没有摘要。

确认后停止使用同一数据库的本地 Agent，确保配置了 `ARTORIAS_MEMORY_ENABLED=1`，再执行写入。

```bash
uv run --locked python scripts/backfill_session_memory.py --session SESSION_ID --apply
```

写入后按原方式启动 Agent。Runtime 会投递摘要任务，Memory 再根据历史长度和最近原文保留轮数决定是否生成摘要。重复执行时，已回填的回合会跳过。

## 重建已有摘要

`--rebuild-summary` 用于把旧摘要升级为按主题组织的摘要，或重新生成当前版本。在预览命令中加此选项仍只读。确认后停止所有共用该库的 Runtime，再执行写入。

```bash
uv run --locked python scripts/backfill_session_memory.py --session SESSION_ID --rebuild-summary --apply
```

若需重建该 Runtime 数据库中的所有会话，可把 `--session SESSION_ID` 替换为 `--all-sessions`。Runtime 重新启动并投递重建事件后，Memory 会在同一事务删除旧摘要、重置任务进度和租约，再从第 1 轮回放。已有交互编号、消息、偏好和项目记忆继续保留。

## 数据库选择

| 配置 | 作用 |
| --- | --- |
| `--data` | Runtime 数据目录，SQLite 文件为目录下的 `app.sqlite`。默认使用 `ARTORIAS_DATA` 或 `./data`。 |
| `--memory-db` | 显式指定已有的 Memory 摘要 SQLite 文件。未指定时优先使用 `ARTORIAS_MEMORY_DB`，其次使用 `ARTORIAS_MEMORY_INDEX_DB` 同目录下的 `memory.sqlite`。本地托管默认是 Runtime 数据目录下的 `search/memory.sqlite`。 |
| `ARTORIAS_POSTGRES_DSN` | 配置后从 Runtime PostgreSQL 数据库读取回合。 |
| `ARTORIAS_MEMORY_DSN` | 配置后从 Memory PostgreSQL 数据库读取摘要游标。显式传入 `--memory-db` 时使用指定的 SQLite 文件。 |

云端部署应在能访问实际 Runtime 和 Memory 数据库的环境里运行。写入前须停止共用该 Runtime 数据库的所有 Runtime 实例。若脚本提示摘要任务仍持有租约，等任务结束或租约到期后再执行。

## 回填范围

- 每轮按 `run_id` 关联第一条用户消息和最终助手回复。只处理成功完成且两类消息齐全的回合，跳过失败、取消和 Memory 管理命令。
- 普通回填保留已有摘要及其覆盖轮次。显式重建会替换摘要，两种模式都保留已覆盖轮次原来的编号，并只在未覆盖区间补录缺少的回合。
- 原始聊天消息继续保存在 Runtime 数据库。回填只新增缺少的轮次登记并排队，后台摘要任务完成后才会产生或更新摘要。
