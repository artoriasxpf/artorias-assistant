# CUR 上下文预算与离线升级

## 预算

所有决策和归纳请求使用同一个 ContextBudget。输入上限取模型允许的输入上限、窗口减去输出预留和安全余量、可选的 ARTORIAS_CUR_INPUT_TOKENS 三者最小值。输出预留为窗口的 15% 与最大输出中的较小值，安全余量为窗口的 2% 且至少 512 Token。

原生 Qwen3.8-Flash 使用 1,000,000 窗口、131,072 最大输出、983,616 保守最大输入，默认可用 848,928 Token。其他模型使用 128,000 窗口、8,192 最大输出、96,000 默认输入预算，可显式配置。文本使用项目估算器，包含工具定义、角色、参数、历史及最新观察。PNG 按 IHDR 和估计的服务端缩放计算视觉网格，不计算 Base64 字符。Qwen3.8-Flash 默认每格 32×32，像素上限 2,621,440。代理、自定义模型或缩放配置须按实际部署校准。没有固定的截图张数阈值，仍需遵守供应商的 HTTP 和多模态请求限制。

本地完整请求和服务端 Session 分别计量。续接估算为历史累计值加新增回执和观察，成功后使用 API 输入用量与累计估算的较大值再加本轮输出。命中缓存的 Token 仍占窗口。cur_model_calls.metrics 可查看 input_budget、local_tokens、session_tokens 和 session_reset_reason。

## 压缩及回溯

任一估算达到预算的 80% 后，优先保留最近 10 个已结束决策。对旧轮次按序分段，使用上一版摘要、原始脱敏工具记录、回执和后置观察做独立无工具归纳。视觉分段在预算允许时附最近可用主帧。目标为 65%，优先保护近期轮次。硬上限下可减少保留轮数，至少保留最后一组调用。单组仍放不下时报错。若没有更早的可归纳步骤，仅服务端历史图片导致超限，直接重建会话。

cur_summaries 保存累积摘要、start_seq、end_seq 和 detail_ref。get_step_detail(step_seq) 可查动作、批内回执、前后观察。get_observation(observation_id) 可按回执中的 ID 查中间帧。两者均使用当前任务范围，过期内容返回不可用标志。回溯图片超出预算时优先保留当前帧并标明省略。Prompt Cache 发送压缩后的全量请求。Session 压缩后不传 previous_response_id，下轮从新响应开始续接。

cur_observations.state 只存观察元数据、dom_ref、帧引用和宽高。DOM 是驱动已采集的 text/elements，未增加原始 HTML 采集。cur_media 下按任务隔离，内容哈希去重。终态后 24 小时清理 DOM 与图片，不删除结果、摘要、步骤、工作区产物或证据索引。已过期旧图无法补出分辨率。模型服务端数据保留由供应商控制。

## 升级

新库直接启动。已有库先停本地应用和 worker，在仓库根目录运行以下命令。非默认数据目录请替换路径，备份目录必须不存在。

```bash
uv run python scripts/migrate_cur_context.py --device data/cur.sqlite --main data/app.sqlite --backup data/cur-backup-v2
```

脚本先备份 SQLite，再校验并迁移主库旧委派和同步游标，核对成功才移除旧表。历史 DOM 写入设备 blob，工具查询记录改存引用，旧摘要补齐 detail_ref，保留原媒体目录。运行中断可换新的备份路径重跑。冲突或未完成的旧 delegate_computer_use 调用会中止迁移，应先在旧版完成处理。正常启动不再迁移主库或注册旧委派工具。备份含旧 DOM，按敏感数据保管。回滚需停服务、恢复两个 SQLite 备份及旧代码，保留 cur_media。已有媒体若需长期保留，应在升级前单独备份。

参考 [Qwen 视觉 Token](https://help.aliyun.com/zh/model-studio/vision) 和 [模型规格](https://help.aliyun.com/zh/model-studio/qwen3-8-flash)。
