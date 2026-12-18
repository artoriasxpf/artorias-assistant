# Main Agent · Event Intake（公共事件接入层）

2026-12-18 · 在 shared resident 阶段之上的实现 · 基线 a0a3dac

## 1. 目标与部署边界

本地、云端共享事件校验、持久化、路由与 Run/Job 提交，不共享身份授权或事件来源集合。部署入口注册 EventProfile：事件类型、来源标识、允许的接入方式（内部可信调用 / 已认证外部提交）。Event Intake 只消费部署注册且符合入口类型的事件，默认拒绝。公共流程不根据部署位置分叉，新增来源只需要实现生产适配器并在部署 profile 注册；能力清单由 Runtime 返回，不由客户端决定。

```mermaid
flowchart TD
    subgraph L[本地部署]
      LP[Local Profile] --> LI[本地 Runtime 的 Event Intake]
      LA[本地消息 / 定时 / 文件 / Local Signal] --> LI
    end
    subgraph C[云端部署]
      CP[Cloud Profile] --> CI[云端 Runtime 的 Event Intake]
      CA[云消息 / 定时 / Workspace 连接器 / Webhook Adapter] --> CI
    end
    LI --> LL[本地 SQLite Inbox / Delivery]
    CI --> CL[云端 PG 或 SQLite Inbox / Delivery]
    LL --> LR[本地 Main Run / Job]
    CL --> CR[云端 Main Run / Job]
    LR --> LW[原 Main Runtime Loop]
    CR --> CW[原 Main Runtime Loop]
```

本地和云端是同一代码的不同实例，数据归各自权威 Runtime，不跨库复制。CUR 不是事件接入层，也不消费这两种 Main Queue。

## 2. 能力注册与身份边界

| 事件类型 | 入口 | 本地 | 云端 |
|---|---|---|---|
| message.received | 原消息命令 | conversation | conversation |
| automation.manual | 手动运行命令 | automation | automation |
| timer.fired | 内部定时观察器 | timer | timer |
| run.finished / execution.exited | 已确认终态观察器 | runtime / execution | 同左 |
| workspace.file.stable | 已授权快照 | local_workspace | workspace_connector（有连接器才注册；实际支持按工作区核验） |
| approval.decided | 原审批命令 | approval_command | 同左 |
| execution.resume_requested | 原预算恢复命令 | resume_command | 同左 |
| local.signal | 已认证外部事件 API | local_integration | 拒绝 |
| webhook.received | 已认证外部事件 API | 拒绝 | webhook_adapter |

`local.signal` 是本地应用或脚本主动提交的业务信号，而不是自动监听所有 OS 事件。
`webhook.received` 是受信任集成程序在校验供应商回调后，使用现有账户凭据提交的标准化事件；本轮没有公开匿名回调、供应商签名校验、每集成独立 token 或设备 push。云端 API 使用账户鉴权，经私有 Runtime API 传递身份。本地使用原 x-artorias-token 和 Host/Origin 校验。生产适配器必须自己验证其外部源，不能把来源字段交给任意用户决定。

通用外部事件 API 不接受 owner/source/session/run/permission 等字段；type 必须属于该部署的 authenticated 集合。内部事件即使类型存在，也不得从通用外部入口提交。消息、审批、恢复保留原专用命令、权限校验、request key / generation 和恢复逻辑。审批与恢复事件关联原 Run，不额外创建 Run。设备结果/回执尚未接通公共 inbox，继续通过现有安全回执路径。

## 3. 统一处理链

```mermaid
flowchart TD
    S[来源适配器] --> P[EventProfile 接入校验]
    P --> I[Event Intake 标准化及幂等]
    I --> B[(event_inbox)]
    B --> R{路由方式}
    R -->|消息| M[原 Store.enqueue]
    R -->|订阅触发| D[(event_deliveries)]
    D --> A[授权复核 / 去重 / 派发]
    A --> M
    R -->|专用审批或恢复命令| W[原恢复事务]
    M --> Q[原 Main Run / Job Queue]
    W --> Q
    Q --> X[Scheduler / Worker]
```

三类事件路径共享 envelope、能力校验、持久化及投递记录，但事务边界不同：

1. **用户消息**：原 session / request_key 语义不变；inbox 只存消息 SHA-256（文本留在原 messages/runs），事件与 Run、Job、delivery 同事务。原消息 API 同步返回原 Run 响应。历史 Store.submit 仍作为底层兼容方法；部署装配的 AssistantService 统一通过 intake。
2. **定时、手动、文件、完成触发**：已有规则匹配产生可信候选事件，scope 为规则 ID；在实际派发时写入 inbox、delivery、自动化历史、Run/Job 与触发游标同事务。尚未到达稳定或已被活动 Run 阻挡的观察候选不是已接收的事件；沿用原补跑/稳定策略。
3. **外部事件**：HTTP 202 仅确认持久接受，不表示 Run 已创建。接收+匹配当时已启用的同 owner/type/topic 规则+插入 pending delivery 同事务。后台每轮扫描最多 100 个可派发目标，每个目标独立事务重新校验规则归属、能力和 Workspace 权限，创建正常 Run/Job，并标记 dispatched。已有活动 Run 时保留 pending；本地全局暂停时仍可接收，恢复后派发。禁用规则即将其 pending 标为 skipped；重新启用不复活已跳过的记录。授权失效、订阅变化标为 blocked，保留错误，当前不自动重放。重复提交沿用旧匹配结果，不重复 fanout，也不追溯后来订阅。
4. **审批及显式预算恢复**：原命令确认和事务仍是权威，事件与原 Run/Work Unit 的状态更新同事务。已处理的旧命令重放不增加预算、审批或 Run。通用 API 不允许借事件直接修改 Run 状态。

外部事件 payload 最大 4096 UTF-8 bytes（规范 JSON）；topic 长度 1–128，精确匹配；event_key 长度 1–160。payload 只作为非可信事件数据注入任务目标上下文，不扩张已有权限。当前无全局速率/容量配额和自动清理，生产前需部署流量限制与保留策略。

## 4. 数据模型

| 表 | 字段 / 约束 |
|---|---|
| event_inbox | id、owner、source、event_type、scope、event_key、payload、observed_at；UNIQUE(owner,source,event_type,scope,event_key) |
| event_deliveries | event_id、target_kind、target_id、status、session_id、run_id、error；PRIMARY KEY(event_id,target_kind,target_id) |
| automation_rules | 新增 event_type、event_topic；owner/type/topic 匹配索引；kind=event |
| automation_events | 新增 nullable event_id，保留旧历史和唯一键 |

状态：pending（已接收待派发）、dispatched（已产生或恢复 Run，不代表 Run 完成）、skipped（禁用）、blocked（授权等阻挡）。事件与 delivery 是业务接入/派发账本，不是独立 Main Agent 执行队列。数据库事务失败不遗留半个 Run；接收后 Runtime 崩溃并重启仍可消费 pending。SQLite 写锁 / PostgreSQL 既有事务 advisory lock 提供并发去重。事件重投是同一幂等键+相同内容；键相同内容不同返回 409。不保证外部不可逆操作 exactly-once。

迁移采用增表/增列，旧规则历史不强制回填 inbox；旧 API 兼容。升级时停止旧 Runtime 并备份数据库；保留新表供排障，旧版本无法消费新 kind=event 规则，不应并行运行新旧版本。回退前停用新订阅并核对 pending 与在途 Run。

## 5. 接口与用法

| 接口 | 语义 |
|---|---|
| GET /api/event-intake/capabilities | 当前部署允许的事件类型和入口 |
| POST /api/automations | 创建订阅，kind=event |
| POST /api/event-intake/events | 已认证外部事件接收，202 durable receipt |
| GET /api/event-intake/events/{id} | 查询自身事件及各目标派发状态 |
| GET /api/automations/{id}/events | 已派发的运行历史（含 event_id） |

本地沿用旧 /api/local 自动化路由兼容，统一接口使用 /api 前缀。云端单机和注册多租户均通过现有 RuntimeCommandClient 转发。Web 自动化页面读取 capabilities，只展示部署允许的外部事件类型与文件触发选项。

创建云端订阅（已有 session / workspace / provider 配置）：

```json
{"session_id":"<source-session>","goal":"分析仓库提交并生成变更报告","kind":"event","event_type":"webhook.received","topic":"repo.push"}
```

提交外部事件（用账户鉴权，不可提交内部事件类型）：

```json
{"event_type":"webhook.received","topic":"repo.push","event_key":"provider-delivery-123","payload":{"repository":"demo","ref":"main"}}
```

本地只需将事件类型替换为 local.signal，并使用本地服务凭据。事件类型不支持返回 403；重复键内容冲突 409；他人 receipt 不可访问。

## 6. 验收及交付边界

- 同一公共链路，对同一种外部事件按部署 profile 分别接受或拒绝；内部事件无法通过外部 API 伪造。
- 本地、云端原消息命令写入 inbox 并产生原 Run；定时、文件、终态及手动规则兼容；审批或恢复操作不创造额外 Run。
- 单事件多规则 fanout，同一用户的同类同 topic 匹配；跨用户不可匹配或读取 receipt；重复提交、竞争派发、重启不产生重复 Run。
- 事务失败回滚并恢复 pending；规则禁用/撤权、已有活动 Run、本地暂停按上文处理。
- 实际本地 HTTP 服务和拆分云端 API/Runtime 进程应独立处理外部事件，客户端无需维持连接。
- 当前事件类型注册由代码装配完成，不在用户侧动态注册真实来源。尚无任意设备推送、平台专用 webhook 签名适配、邮件/日历自动接入、事件 DLQ 运维重放、TTL、配额及集群大规模分片。PostgreSQL 实库竞争测试有可选用例但需要 DSN；真实 PG 故障转移、macOS、浏览器 UI 尚需环境验收。
