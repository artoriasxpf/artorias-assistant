# Artorias Assistant 向本地常驻型 CUA 演进

[Workspace 产物、按 ID 读取与 Step 交付](09-workspace-artifacts.md)

[实时感知、决策与批次执行设计](08-realtime-control.md) · 基于 feature/cua 的阶段 2.1 增量，覆盖浏览器、桌面与 Agent Loop 接入。

**架构评估与实施计划 · 2026-12-16**
分析基线为 [master 4029e96](https://github.com/artoriasxpf/artorias-assistant/tree/4029e96)，包含 PR #20 的 Topic 存储、上下文预算和跨会话任务召回。本文以 macOS 单用户本地部署为第一目标。后文区分基线能力、已实现的增量与规划，基线未覆盖用户电脑上未提交的修改。

## 1. 决策摘要

保留 Deep Agents、LangGraph、Task、Work Plan、SQLite 和独立 Memory Service。保留 Python Runtime 负责决策，设备层负责环境读写。先用浏览器验证观察、动作、核验闭环，再把同一协议用到 macOS。长期驻留由系统服务和事件调度支撑，空闲时不调用模型。

当前最关键的三处缺口是缺少可验证的外部操作、缺少非设备类等待和唤醒、缺少独立于对话的长期委托。现有任务依赖、审批和结果引用适合复用。引入全新工作流平台会增加本地安装、迁移和运维成本，先用现有事务队列，待出现跨机器编排和吞吐瓶颈后再评估。

## 2. 范围与用户旅程

以下五层是项目自己的验收分层，允许高层基础设施先行。

| 层次 | 用户可感知的能力 | 基线 |
|---|---|---|
| L1 工具 | 通过明确接口读写对象 | 已有 |
| L2 工作区 | 搜索项目、编辑文件、执行获批命令 | 已有 |
| L3 计算机操作 | 观察网页或窗口并验证操作后状态 | 待建 |
| L4 长任务 | 跨等待、休眠、崩溃继续工作 | 部分具备 |
| L5 常驻个人助理 | 持续接受委托，在约定范围内主动执行 | 待建 |

**跨应用视频处理。** 访问指定频道，识别最新视频，调用下载器，等待文件完成，生成双语字幕，打开字幕编辑器，保存副本。每个阶段交付可重新核对的对象，例如视频 ID、文件摘要、字幕时间范围和保存路径。上传或发布需要单独确认。

**长时间研发。** 分析项目、重构、运行测试、修复失败项和提交。中途允许其他任务运行。网络中断后检查远端提交和工作区版本，不能仅凭本地命令已发出就宣称推送完成。

**定期周报。** 每周一按指定时区获取上次游标之后的提交与 Issue。每次触发独立建任务，成功交付才推进游标。错过多次触发时按委托配置合并或补跑。

**文件事件。** 下载目录出现新视频后排除临时文件，确认写入稳定，按文件身份去重，申请 GPU 配额，处理结束后校验字幕并通知。输出目录不得循环触发输入规则。

## 3. 代码基线与差距

以下路径均相对仓库根目录。优先级 P0 表示对应能力上线前需要具备，P1 表示可在基本闭环稳定后增加。

| 能力 | 基线证据 | 演进重点 |
|---|---|---|
| 常驻 P0 | apps/macos/Sources/Artorias.swift、LocalService.swift 关闭窗口保留应用，退出会停止自启子进程 | 分离服务、客户端与用户会话 |
| 触发 P0 | src/artorias_local_app/bootstrap.py 在 FastAPI 生命周期启动 Scheduler、索引同步和 Memory Relay | 引入持久化委托、监听与补偿 |
| Task P0 | src/artorias_runtime/tasks/executor.py、work/repository.py 管理步骤、单元、依赖和验收 | 细分动作，按环境变化重规划 |
| Agent Loop P0 | agent/service.py 在会话使用 create_agent，在执行使用 create_deep_agent，支持 checkpoint、审批、提交修复 | 增加观察与效果判定，检测无进展 |
| 调度 P0 | scheduler/service.py 默认四个 Worker，scheduler/device_wait.py 等待回执 | 本地非租约调度也能挂起，支持进程与资源等待 |
| 设备 P0 | src/artorias_device/channel.py 有设备命令和回执，workspace_runner.py 记录计划和结果 | 复用设备协议，增加浏览器和原生 Driver |
| 工具 P0 | tools/registry.py、tools/policy.py 有项目读写、Python 和命令，Playwright 仅用于客户端测试 | 按能力、风险、资源和作用域选择工具 |
| 感知 P0 | 暂无生产 DOM、AX 树、截图状态服务 | 统一 Observation、有效期和增量 |
| 上下文 P0 | context/budget.py、projection.py、agent/compaction.py 支持六级优先级与两阶段压缩 | 当前环境单独投影，限制视觉成本 |
| 记忆 P1 | services/memory/src/artorias_memory_service/memory/ 有 Topic、偏好和项目记忆 | 提炼经历、流程、有效期及失败反馈 |
| 安全 P0 | permissions、workspace/authorization.py 支持路径和执行审批 | 业务动作、目标账号、授权期限、紧急停止 |
| 可观测 P0 | storage/timeline.py、SSE、tasks/verification.py 记录消息、文件和执行证据 | 增加动作轨迹、实际效果、人工接管 |

表内省略前缀的 Python 模块均位于 src/artorias_runtime/。基线的 work/general.py 已具备调用预算，agent/tool_errors.py 已对同资源连续失败给出提示。新护栏还需识别工具返回成功但环境没有变化的情况。

## 4. 部署与依赖

```mermaid
flowchart TD
    UI[SwiftUI / 菜单栏] --> HOST[本地服务]
    EV[时间 / 文件 / 外部事件] --> HOST
    HOST --> SCH[Task 与调度器]
    SCH --> LOOP[Agent Runtime]
    LOOP <--> CTX[上下文与记忆]
    LOOP <--> MODEL[文本或视觉模型]
    LOOP --> POLICY[动作审批与资源租约]
    POLICY --> B[独立浏览器]
    POLICY --> N[Swift Helper]
    POLICY --> R[文件与命令 Runner]
    N --> OBS[环境观察与核验]
    B --> OBS
    R --> OBS
    OBS --> LOOP
    SCH --> DB[(SQLite)]
    OBS --> STORE[(受控证据存储)]
```

本地服务由用户登录会话托管。UI 可以断开，服务独立运行。Native Helper 通过受保护的本地 IPC 接收限定操作，校验调用方、请求有效期和资源所有权。模型密钥及系统权限留在各自边界。远端部署仍可通过 Device Gateway 投递同一操作协议，桌面租约和最终权限检查始终落实到设备。

## 5. 任务粒度与执行闭环

| 对象 | 语义 | 视频例子 |
|---|---|---|
| Automation / Trigger | 持续委托和触发条件 | 每周检查频道 |
| Automation Run | 一次去重后的触发 | 本周一 08:00 |
| Task | 本次业务目标 | 制作双语字幕 |
| Task Step | 阶段交付与验收 | 获取视频、生成字幕、校验 |
| Work Unit | 可独立调度的工作 | 找到目标视频、下载 |
| Run / Attempt | 请求上下文或一次执行尝试 | 等待后重新领取 |
| Action | 一次具体操作 | 选择文件 |
| Observation / Evidence | 当前环境与可验证结果 | 上传进度、远端资源 ID |

点击和滚动保留在动作层。把每次操作都做成 Task Step 会放大调度开销和上下文。长期委托保持稳定，每次运行独立创建业务任务，防止单个 Task 无限膨胀。

```mermaid
flowchart TD
    A[读取目标与最新环境] --> B[模型选择动作]
    B --> C[校验权限、焦点、资源]
    C --> D[落盘意图并执行]
    D --> E[再次观察并核验]
    E --> F{效果}
    F -->|已达成| G[提交证据]
    F -->|仍在进行| H[挂起并释放 Worker]
    H --> A
    F -->|确认未生效| I[调整计划]
    I --> A
    F -->|未知| J[对账或人工接管]
    J --> A
```

驱动返回成功只能证明动作已执行。预期效果独立记录为 pending、verified、no_effect、unexpected 或 unknown。只读操作可重试，外部写入先检查远端对象。邮件发送、投稿等操作在效果未知时冻结自动重试。第三方 GUI 的效果不能由本地事务保证只发生一次。

## 6. 工具与资源

默认顺序为授权 API 或 MCP、文件与 CLI、浏览器 DOM、原生 Accessibility、局部视觉和坐标。用户指定的工具、目标账户及授权范围优先。禁止用权限更大的通道绕过受限操作。浏览器可独立操作多个标签页，涉及前台焦点时必须与桌面操作互斥。

| 资源 | 调度规则 |
|---|---|
| 工作区 | 读共享，写按路径互斥并校验版本 |
| 标签页 | 按 Profile 和 Tab 独占修改 |
| 前台桌面、键鼠与剪贴板 | 同一登录会话统一独占，用户输入优先 |
| GPU | 按设备和容量分配，等待时释放 Worker |
| Runtime Lease | 只决定哪个 Worker 能写执行状态 |

## 7. 上下文、记忆与容量

每轮输入按目标、约束、验收、执行进度、环境、近期动作、相关记忆和当前请求组织。实时状态取最新版本。历史截图可用于解释过去，不能充当当前页面定位依据。模型分别声明工具、结构化输出、视觉、多图、像素和 Token 能力。普通文本模型可承担规划，视觉模型按需处理裁剪图。

沿用 Topic 七天窗口和跨会话任务的时效加权。偏好由用户修订，流程按版本和验证成功率更新。窗口焦点在动作前重查。每日至少估算一次证据存储增长。假设每天 1,000 动作，每次两张 300 KB 截图，30 天约 18 GB。默认仅保留必要证据，图像不进入普通消息、摘要和每一轮 checkpoint。设置配额、引用计数、过期回收和删除入口。

## 8. 权限与接管

| 等级 | 业务操作 | 默认处理 |
|---|---|---|
| R0–R1 | 授权范围内查看、滚动、查询 | 自动，遵守数据范围 |
| R2 | 本地写入、修改草稿 | 验证范围和版本 |
| R3 | 发信、公开发布、推送代码 | 绑定目标和内容的明确授权 |
| R4 | 支付、永久删除、账户安全变更 | 临近执行再次人工确认 |

相同的 click 可以对应不同风险。授权绑定主体、设备、委托或任务、应用、账户、对象、参数摘要、次数、期限和无人值守范围。网页、文件和 OCR 内容只提供数据，不能扩大用户授权。审批后目标发生变化必须重新核对。紧急停止由本地执行层处理，立即阻止后续动作、释放输入控制并记录未决效果。暂停、关闭窗口和停止服务各有明确状态。

## 9. 实施路线和验收

以下周期沿用初步全职工程量估算，总计 11–19 周，需根据实机测试修订。每个阶段的设计与验收记录放在本目录，设计不代表已交付。

| 阶段 | 设计 | 周期 | 交付门槛 | 当前状态 |
|---|---|---|---|---|
| 1 | [连续执行](01-runtime.md) | 1–2 周 | 长命令不占 Worker，重启可对账 | 本地连续执行核心已实现，实机验收待完成 |
| 2 | [浏览器](02-browser.md) | 2–3 周 | 能稳定定位、操作并核验下载 | 2.1 已实现，Linux Chromium 本地站通过，macOS 实站待验收 |
| 3 | [常驻与自动化](03-resident.md) | 1–2 周 | 文件触发、去重、补跑和通知 | 设计 |
| 4 | [macOS 桌面](04-desktop.md) | 2–4 周 | 受控编辑副本，可随时接管 | 设计 |
| 5 | [视觉与上下文](05-vision.md) | 1–2 周 | 无控件树时能安全定位，成本有界 | 设计 |
| 6 | [操作经验](06-memory.md) | 2–3 周 | 复用成功流程，识别失效经验 | 设计 |
| 7 | [可靠性验收](07-reliability.md) | 2–3 周 | 故障注入、连续运行和审计 | 设计 |

每个阶段提交时同步更新对应文档的实现范围、迁移与回退、测试结果和剩余风险。前置能力未验收时保持后续高风险功能关闭。

## 10. 参考资料

- [OpenAI Computer Use](https://developers.openai.com/api/docs/guides/tools-computer-use/)
- [Playwright Actionability](https://playwright.dev/docs/actionability)
- [Apple SMAppService](https://developer.apple.com/documentation/servicemanagement/smappservice)
- [Apple AXUIElement](https://developer.apple.com/documentation/applicationservices/axuielement)
- [Apple ScreenCaptureKit](https://developer.apple.com/documentation/screencapturekit)
