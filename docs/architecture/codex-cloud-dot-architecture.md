# Codex Cloud 与 Dot 架构分析

2026-12-03 · 基于 OpenAI 公开资料与参考架构分析

**Codex Cloud 以任务为单位提供隔离工作区，Dot 以长期助理为单位提供可跨时段保留状态的云电脑。** 这是两者最明确的产品架构差异。OpenAI 的 Agents API 进一步披露了 Codex harness 与远端执行器的部署方式。Dot 的主 Agent Loop 部署位置仍未公开确认。[1][2][4][5]

## 1. Codex Cloud 与托管 Codex harness

Codex Cloud 的环境配置可供多个任务复用。每个新任务从已发布的配置启动，获得各自隔离的工作区。对同一任务发起后续 turn，可以继续使用可恢复的任务状态。[1]

下图上半部分展示公开的 Agents API 托管 harness，下半部分展示自托管沙箱的执行链路。Codex Cloud 每任务隔离与恢复行为见 [1]，其内部是否使用图中的同一 WebSocket 链路未公开确认。[2][3]

```mermaid
flowchart TB
    Client["应用服务"]
    subgraph Platform["OpenAI Agents API"]
        Loop["托管 Codex harness<br/>Agent Loop 与会话状态"]
        Model["模型服务"]
        Loop <-->|模型请求与响应| Model
    end
    subgraph Sandbox["自托管执行环境"]
        Exec["codex exec-server"]
        Workspace["工作区与 Shell"]
        Exec <-->|执行和读写| Workspace
    end
    Client <-->|任务与进度事件| Loop
    Exec -->|主动建立出站 WebSocket| Loop
    Loop -->|通过已建立的连接下发命令| Exec
    Exec -->|返回工具结果| Loop
```

1. **循环与状态。** Harness 维护会话，组装上下文、请求模型、调用工具，再根据工具结果推进下一步。模型服务负责推理，执行器负责操作文件和运行命令。
2. **执行与通信。** 在 Agents API 自托管模式中，执行端注册后主动建立出站 WebSocket。平台通过该连接发送命令，执行器将结果发回 harness。[2][3]
3. **恢复与交付。** Codex Cloud 保存的 VM 状态默认最多可恢复 7 天，从最近一次开始 turn 或恢复任务起算。新任务有独立工作区，旧任务未提交的改动需要回到原任务继续。远端 Git 可作为代码的长期交付位置。7 天对应 VM 状态的恢复窗口，会话历史属于另一套保留规则。[1]

## 2. Dot 与长期助理工作环境

Dot 有长期助理身份、自有云电脑和浏览器，能在对话间继续工作，也能使用授权应用、操作已连接的用户电脑，或将任务委派给 Work 和 Codex。云电脑可以跨使用时段保留状态。[4][5]

下图展示公开可见的能力关系。中间的“Dot 助理”代表逻辑角色，方框的位置不表示进程部署位置。[4][5]

```mermaid
flowchart TB
    Channel["用户消息与后台任务"]
    Dot["Dot 助理<br/>持续目标、上下文与工作进度"]
    Cloud["Dot 云电脑<br/>浏览器与工作环境"]
    Apps["已授权应用"]
    Device["可选的用户电脑"]
    Delegate["Work 或 Codex"]
    Channel -->|交互或触发| Dot
    Dot <-->|工作与结果| Cloud
    Dot <-->|应用操作| Apps
    Dot <-->|设备操作| Device
    Dot <-->|任务委派与结果| Delegate
```

**主循环与推理的位置。** 公开资料没有说明 Dot 的 Agent Loop 在个人云电脑内运行，还是由平台 worker 驱动。企业文档另外披露了 Dot 的推理调用和推理地域设置。即使采用 VM 内 Runtime，也可以由 VM 发请求，交给远端模型服务完成推理。[4][5]

**跨时段状态。** 对设计者而言，助理身份与记忆、任务进度与等待条件、浏览器与文件状态是不同的恢复对象。Dot 已公开跨时段保留云电脑状态的能力。其磁盘快照机制、VM 复用方式和具体文件恢复期限，在本文所引资料中未披露。[4][5]

## 3. 架构取舍

| 维度 | 任务级隔离工作区 | 助理级持久工作环境 |
| --- | --- | --- |
| 状态归属 | 工作区随任务建立，同一任务续做 | 工作环境随助理保留，可服务多个任务 |
| 典型流程 | 从统一配置启动，修改、测试、审阅并交付 | 反复唤醒同一助理，跨对话接续浏览、文档和应用工作 |
| 并发 | 不同任务可用独立工作区；合并涉及同一仓库的改动时要解决冲突 | 多任务可能操作同一文件或浏览器会话，需要按共享资源协调 |
| 恢复 | 恢复任务会话与工作区，分别定义恢复边界 | 恢复助理状态、等待任务和工作环境，分别定义保留与重建策略 |
| Runtime 部署 | 托管 Codex harness 演示了循环与执行器分离 | 可以用共享 worker 驱动专属环境，也可以让 Runtime 在环境内运行 |
| 资源开销 | 可按任务启停执行环境，恢复依赖状态保存 | 可按活跃度调度计算，仍需承担持久环境的存储和维护成本 |

表中的并发、恢复与成本为设计分析。Codex Cloud 和 Dot 的产品事实见 [1][4][5]。

## 4. 对 artorias-assistant 的参考

沿用现有的 **共享 Runtime Worker 池 + Workspace Service + Connector**，可以在一套 Runtime 上同时支持两种工作区生命周期。

- **一次性编码工作。** 为 Task 分配隔离工作区，记录仓库基线与工作区 ID。同一 Task 后续续做时，恢复该工作区。代码经测试后可以通过远端分支或 PR 交付。
- **长期个人助理工作。** 给助理配置可长期使用的工作区。用户消息、定时事件或外部回调触发新 Run。任一可用 worker 加载 Task 状态和 checkpoint，通过 Connector 操作 Task 绑定的工作区。等待审批或外部结果时，保存等待条件并释放 worker。
- **分别保存执行进度和工作产物。** Checkpoint 记录循环继续执行需要的状态，Workspace Service 保存文件或引用。恢复时同时校验 checkpoint 与 workspace 版本。对同一共享资源的写入，可按资源串行或用版本检查避免覆盖。

## 公开参考资料

1. OpenAI Help Center · [Using Codex Cloud](https://help.openai.com/en/articles/20001545-using-codex-cloud)
2. OpenAI Developers · [Agents API Architecture](https://developers.openai.com/api/docs/guides/agents-api/architecture)
3. OpenAI Developers · [Self-hosted sandboxes](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted)
4. ChatGPT Learn · [Connect computers and apps to your dot](https://learn.chatgpt.com/docs/dots/computers-and-apps)
5. ChatGPT Learn · [Safety and security in dots](https://learn.chatgpt.com/docs/enterprise/dots-security)
