# Artorias Assistant 会话记忆与三阶段上下文压缩

设计评估、实施计划和上线检查 · 2026-12-15
基线为 artoriasxpf/artorias-assistant 的 master，提交 `53c0bbd011323003eb7aff2b22022d15a775abd1`。

## 1. 决策摘要

建议采用两个方案，把数据保存、摘要模型输入、Runtime 实际请求分开控制。分表降低重复写入，时间窗约束新旧话题的聚合，字符上限约束每次摘要投影，最后用模型的 token 和传输字节预算检查真实请求。仅做其中一层，长会话仍可能影响另外两层。

| 原提案 | 评估与本次取舍 |
|---|---|
| 每个会话 1～4 个 Topic | 用作提示词引导。长期会话可能先后讨论多个项目，同一服务的实现、评审、字段定义应复用同一主题。禁止按数量强行归并不同业务。 |
| 7 天自动封存 | 使用连续 168 小时，刚好 7 天仍活跃。后台按正在处理的消息时钟判断，前台按当前 UTC 时间判断。封存状态随读取计算，无须每日更新数据库。 |
| 证据日期完全由程序生成 | 使用提交轮次的用户和最终助手消息。人工改文案不刷新活跃时间。旧摘要没有时间时显示未知，后台不自动续写。 |
| 所有证据都要能回溯 | 单次模型输出保留 8 个引用上限，合并后的持久化 Topic 可以超过 8 个。Runtime 骨架上提全部可见条目的引用，单个骨架超过剩余预算时整项跳过。 |
| 统一压缩行为 | 保留六级枚举，新增阶段排序，移除 Agent Loop 抢先丢任务历史的路径。阶段共享顺序和算子，按各自真实数据结构适配。 |
| 全部裁剪都提示调用工具 | 仅生成工具实际支持的参数。规划请求是结构化单次推理，不能直接执行工具。引用可供后续执行使用。无法重新授权读取的工具结果不伪造读取能力。 |

## 2. 从交互提交到摘要入库

```mermaid
flowchart TD
  A["Runtime 提交交互与 Outbox"] --> B["Memory 接收事件并合并任务"]
  B --> C["Worker 领取租约与摘要头"]
  C --> D["读取已完成轮次与配对时间"]
  D --> E["选取窗口内 Topic 并投影 prior"]
  E --> F["Runtime 代理模型提取增量"]
  F --> G["校验引用、合并、计算时间"]
  G --> H["检查租约与版本，事务写入"]
  H --> I["摘要头与 Topic 行"]
  I --> J["按查询生成 Runtime 投影"]
  I --> K["会话记忆管理"]
  K -->|编辑后递增版本| I
  K -->|重建请求| A
```

1. 保留现有 interaction.completed 和 MemoryRelay。默认最近 4 对消息留在原文窗口，待提取部分达到 12000 字符或来源页满时处理。单批最多 32 轮，重试逐级降低字符预算。跨越活跃窗口的批次拆开，避免把很久以前和最近一次提问一起聚类。
2. SummarySource.pairs 按 session、run 和角色连接 interaction_commits、messages、runs，要求已完成且 ordinal 连续。消息 ID 无论属于哪一方，都解析到该轮的两个时间。用本批末轮助手时间作为后台 reference_time。时间使用 UTC，助手字段是最终回复记录的 created_at，若未来改为预建占位消息，应使用完成事件时间。
3. 内置 Worker 先领摘要头，拿到批次时间后按复合索引查询活跃行。模型 prior 上限 9000 个 JSON 字符。单个热点 Topic 只向提取模型展示最近 8 个顶层引用及最多 12 个相关或最近的条目。保留旧行原文，未展示的详情不会因投影而被覆盖。
4. 只允许合并 prior 中真实存在的 ID，拒绝自合并、重复使用、跨作用域或封存 ID。增量修改标题、概览、条目时需要新批次证据。纯合并保留原有证据时间。主 Topic 继承来源的条目、引用和时间跨度，同事务删除来源行。
5. 新证据按 Topic 和条目的引用并集计算最早用户时间、最晚助手时间、最早和最晚 ordinal。增量更新与已验证的历史极值合并。时间跨度表示历次证据覆盖，手工删除条目不会让时间区间缩短。
6. settle 锁定任务，检查 lease、target、version 和 covered_ordinal。只写变化行，只删除本次加载且确实被合并的行。封存行不在差异集合里。人工编辑要求版本匹配并废弃旧租约，避免迟到写入覆盖用户修改。

### 存储与兼容

| 表 | 关键字段和约束 |
|---|---|
| memory_session_summaries | 主键 source、owner、session。保留 covered_ordinal、version 和兼容的 body 头，头中含 schema_version、游标、版本和 session_constraints。v2 不再内嵌 topics。 |
| memory_session_topics | 主键 source、owner、session、topic_id。title、overview、message_ids、items、started_at、updated_at、created_ordinal、updated_ordinal。按作用域和 updated_at 建索引。 |
| memory_summary_jobs | 复用 target、settled、lease、重试时间和尝试次数，管理操作与后台结算使用相同的任务锁。 |
| interaction_commits / messages | 保留在 Runtime，Memory 持有证据引用。浏览器无法指定 owner 或 source。 |

启动时对旧 v2 内嵌 topics 事务拆行，重复启动不会重复导入。没有原始时间的旧行不使用迁移时间冒充交互时间。旧 entries 格式仍可读，需要执行重建才能转为可增量更新的话题格式。

## 3. 前台召回和实时裁剪

Memory 的 Runtime 投影上限 4600 个 JSON 字符。优先选取会话约束，排除已被替代的条目。7 天内和命中查询的旧话题优先保留，在同组内按时间和 ordinal 从新到旧安排。先给骨架分配空间，再恢复可容纳的完整详情。未命中的封存话题只给骨架。模型可能看到旧话题，但后续提取不能用它作为更新目标。

例如，12 月 1 日讨论数据库 API，12 月 4 日补充字段，12 月 13 日再次询问该 API。旧话题的最后证据落在 4 日。13 日提取模型不能把新内容并回旧话题，前台仍可因关键词命中读取之前的结论。不会因为提问或查询就改变旧话题时间。

Runtime 再验证引用属于当前会话、已提交且早于本轮。会话和规划沿用摘要与未覆盖的历史原文，受限任务执行只使用授权的任务快照和依赖。请求投影不回写 messages、任务结果或图 checkpoint。持久化快照仍执行独立的 64 KiB 存储保护，尽量保存完整轮次。

### 优先级与操作

按优先级降序、同级按阶段升序稳定排序，每次有实际变化就重新检测预算。高水位默认 80%，压缩目标默认 65%。传输字节硬上限独立检查。达不到目标但仍满足硬上限时允许发送。必保内容单独超限时抛出预算错误。没有模型元数据的注入式规划器使用渲染后字节上限。

| 优先级 | Phase 1，保留可用内容 | Phase 2，移除或保留引用 |
|---|---|---|
| 5 OPTIONAL_GUIDANCE | 可选说明无明细可压缩 | 移除偏好、可选文件提示 |
| 4 PREVIEW | 任务进展、上次尝试及旧工具批次骨架化，历史交付和 source_results 头尾裁剪 | 淘汰旧工具摘录和候选预览，保留任务 ID、版本、目标、结果引用 |
| 3 RECENT | 历史消息头尾裁剪 | 从最早的完整轮次开始移除，保留本次请求 |
| 2 SUMMARY | 从旧到新清空 Topic items，记录 items_omitted，上提去重引用 | 从旧到新逐个删除 Topic，最后才移除整块摘要和说明 |
| 1 DEPENDENCY | 交接消息、依赖预览及最新批次中可回读的成功文件结果按需缩短 | 对交接与依赖保留引用壳，最新工具调用配对继续保留 |
| 0 REQUIRED | 跳过所有裁剪 | 当前请求、执行范围、正式要求、授权、受保护或不完整的工具批次不可删除 |

长文本超过 1200 字符时保留头 500 和尾 300。裁掉字符数按当前预览计算，已有原文总长度继续保留。字段记录 truncated、total_chars、next_offset。清空正文时保留 has_more 和起始偏移 0。工作单元依赖沿用按 key 查找的旧协议。候选任务只保留已有身份与关联引用，不虚构 result_ref。

| 材料 | 读取方式 |
|---|---|
| 对话和授权的交接消息 | read_interaction(message_ref, offset=500, limit=4000) |
| 任务交付 | task_result_read(run_id, step_key, offset=500, limit=4000) |
| 工作单元 | read_work_unit_result(key, offset=500) |
| 可回读的文件结果 | context_history_read(ref, offset=500)，读取前重新检查文件权限 |

## 4. 管理接口与操作风险

设置侧栏和会话顶部均可进入「会话记忆」。本地沿用 Token 与 Origin 检查，多用户部署通过 RuntimeCommandClient 转发当前用户凭据，在 Runtime 重新解析所属会话。

| 方法 | 路径 | 语义 |
|---|---|---|
| GET | /api/sessions/{sid}/memory | 完整摘要、条目、版本与引用 |
| GET | /api/sessions/{sid}/memory/messages/{mid} | 仅允许本会话已提交的用户或最终助手原文 |
| POST | /api/sessions/{sid}/memory/edit | version、topic_id 和 action 必填。支持 edit_topic、merge_topic、delete_topic、edit_item、delete_item |
| POST | /api/sessions/{sid}/memory/rebuild | 202 表示已进入 Outbox，完成情况通过刷新查看 |

合并使用 source_id 指定要并入的来源，主话题标题与概述保留。条目编辑传 item_id 和 text。收到 409 后先刷新。删除摘要条目不删除原消息，重建可能重新提取已删除的内容。重建事件消费时会清空旧摘要和手工修改，后台按原阈值重放，短会话可能继续只使用原文。生产环境先备份。

## 5. 实施及发布计划

| 顺序 | 工作与验收 | 状态 |
|---|---|---|
| 1 | 核对 master、识别重复压缩路径和原有作用域边界 | 已实施 |
| 2 | 增加表、迁移、条件读取与按差异结算。验证迁移幂等及合并后行数 | 已实施 |
| 3 | 接入配对时间、合并协议、窗口、字符投影。验证 7 天边界和 500 Topic 长会话 | 已实施 |
| 4 | 接入统一优先级、三类算子、三阶段适配器与工具回溯。验证必保项、原文不变和跨阶段结果 | 已实施 |
| 5 | 接入管理界面与 API，验证版本冲突、跨会话访问、重建清理和 UI 交互 | 已实施 |
| 6 | 在目标环境备份并停旧实例，升级 Runtime 和 Memory，先灰度一个长会话 | 待部署 |
| 7 | 对照真实模型的提取质量和调用成本，检查封存误并、引用可读率、重试次数与压缩前后 token | 待线上验证 |

配置在 Memory 侧设置 `ARTORIAS_MEMORY_TOPIC_ACTIVE_DAYS=7`。沿用现有 Memory 开关、URL、双向凭据和最近轮次配置。模型预算使用 Runtime 的 `ARTORIAS_CONTEXT_HIGH_WATER`、`ARTORIAS_CONTEXT_TARGET`、`ARTORIAS_CONTEXT_MAX_INPUT_TOKENS`、`ARTORIAS_CONTEXT_TRANSPORT_MAX_BYTES`。默认模式 deterministic，hybrid 可补充带证据的旧工具摘要，off 关闭主动压缩。

**升级与回滚。** 先暂停写入并备份 Runtime 与 Memory 的一致快照。SQLite 使用数据库备份接口或停机备份完整数据库，PostgreSQL 使用一致性备份。避免旧版和新版同时写同一 Memory 库。新实例首次启动后核对头表版本、游标、Topic 数和抽样引用，再恢复消费。若要回到旧版，先停新实例，保存增量，再恢复配套数据库快照和旧代码。直接切换旧二进制无法读取分表后的 v2 头。

**尚存边界。** 时间窗限制聚合，不清理磁盘。前台关键词匹配和完整管理查询仍可能读取该会话全部历史行。极长会话建议后续为 Topic 建倒排索引，并为管理列表分页。当前保留所有证据的骨架可能单独超过预算，此时跳过整条，仍可在管理界面查看。上线后优先观测实际序列化大小和延时，再决定是否引入分页证据句柄。重建尚未采用影子版本切换。

## 6. 验证记录与复现

在独立环境使用 Python 3.12 和仓库锁定依赖。测试 PostgreSQL 需提供可丢弃的空数据库。云端双副本用例使用默认业务 schema，并假定测试用户没有先前的会话。使用已有测试库重复运行可能读到上一次创建的会话。不要使用生产数据库。

```bash
uv sync --frozen --extra dev --extra postgres
uv run --no-sync python -m pytest -q -rs tests services/memory/tests
```

如果测试环境设置了 SOCKS 代理，需额外在测试虚拟环境安装 socksio。设置 ARTORIAS_TEST_POSTGRES_DSN 可启用 PostgreSQL 分支。测试夹具在 PostgreSQL 下切换到远程索引写入路径，避免执行仅适用于 SQLite 的 FTS5 建表语句。云端上下文测试按具名的 artorias_workspace 消息验证运行位置、执行位置、工作区 ID，保留原来的三项语义要求。

### 长会话投影实验

固定参考时间为 2026-01-01 UTC。所有话题最后证据均在 2025-01-01，各有 1 条含 500 个 ASCII 字符的决策和 2 个不同证据 ID。前台查询不命中，后台查询命中标题。统计序列化后的 JSON 字符数。

| 历史话题 | 原始字符 | 前台字符 | 前台骨架 | 后台 prior 话题 |
|---:|---:|---:|---:|---:|
| 500 | 426,842 | 4,586 | 17 | 0 |
| 5,000 | 4,302,350 | 4,403 | 16 | 0 |

结果只说明本组样本下输入受预算控制。实际可容纳数量取决于标题、概述、条目和 ID 长度。这里没有计入模型、数据库和网络延迟，也没有使用真实用户消息。

### 管理界面验证

使用 Chromium、临时 SQLite、本地 Web、Runtime 和 Memory HTTP 服务，预置已提交的交互和可编辑的 Topic。从顶部打开话题，展开用户原文，修改标题，再从设置侧栏进入验证修改持久化，最后验证重建返回 202。浏览器检查到入队为止。Worker 回放与清理由自动化测试覆盖，未发起付费模型调用。
