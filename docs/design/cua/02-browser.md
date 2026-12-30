# 阶段二 · 浏览器操作与效果核验

[返回总方案](README.md) · MVP 已实现，实机验收待完成。依赖阶段一的动作日志、租约、审批和恢复机制。

## 下一版归属（2026-12-18）

浏览器和桌面统一由设备侧 CUR 处理。CUR 内部复用 Playwright 驱动、站点授权、接管和 Workspace 发布；Main Agent 最终仅注册目标级委派。CUR Queue 独立于主任务队列。阶段 C 开发期间保留此前可选的本地 browser 注册以兼容原功能，阶段 D/E 完成委派闭环后移除直调入口。以下为现有实现记录。

## 阶段 2.1 · 浏览器访问策略（当前实现）

**用户只授权业务站点。** 以视频网站为例，Balanced 模式下用户预先配置主站，播放器、字幕、播放接口和视频分片可从其他公网 HTTPS 来源加载。资源成功加载不会产生该站点的导航授权。下方最初的 MVP 记录用于追溯历史，若有差异以本节为准。

### 配置与迁移

```dotenv
ARTORIAS_BROWSER_ENABLED=1
ARTORIAS_BROWSER_SECURITY_MODE=balanced
ARTORIAS_BROWSER_ORIGINS=https://www.bilibili.com
```

浏览器仍默认关闭。启用后本地应用缺省模式为 balanced。**原先依赖全请求白名单的部署升级前应显式设为 strict。** 修改后重启。直接构造 BrowserDriver 的旧调用者继续默认 strict。未知模式会阻止启动。允许来源按协议、主机、端口匹配，HTTPS 通配符不含根域。Balanced 允许空清单并在访问新来源时请求授权。Open 允许空清单。Strict 必须提供清单。

| 行为 | strict | balanced | open |
|---|---|---|---|
| 顶层页面、新标签页、弹窗 | 仅清单 | 清单或任务授权 | 任意公网 HTTPS |
| 公网 iframe 与子资源 | 仅清单 | 已授权主页面自动加载 | 已授权主页面自动加载 |
| 页面 JS 的 POST、XHR、Fetch | 保留同源动作窗口与接管规则 | 允许页面正常发起 | 同 balanced |
| 非公网地址 | 仅精确列出的 IP 或 localhost 作为专门授权 | 拒绝 | 拒绝 |
| Agent 点击、填写、选择、上传、下载 | 任务站点授权 | 任务站点授权 | 任务站点授权 |

### 判定与执行

1. Device 的 access_policy.py 依据 Playwright 的 is_navigation_request 与 main_frame 区分导航、嵌入文档和资源。早期导航缺少 frame 时按主导航处理。无法关联到已授权主页面的普通依赖默认拒绝。加载第三方 iframe 不增加 DOM 操作能力。
2. 上表网络模式限定可访问范围。Runtime 在范围内按会话、业务 Task 和精确 Origin（协议、主机、有效端口）首次打开站点时请求一次授权。弹窗仅展示 Origin。所有模式下均需任务授权，跨站顶层导航先阻断，再由 browser_open 申请。拒绝不会打开页面。新标签、工作单元及后续 Run 复用同一任务的站点授权。没有 Task 时仅允许本次操作。
   同站点击、填写、选择、滚动和文件传输均不再逐动作审批，包括可产生实际提交效果的点击。上传、下载仍检查 Workspace 权限。原始文档、元素、上传版本与敏感输入校验保留。用户可在会话权限中撤销，Task 进入 done 后清除授权。撤销不能撤回已发出的请求。
3. 校验浏览器请求中的目标站点。系统代理本身可以位于回环或内网，代理地址不作为目标站点参与授权。三种模式均复用 system_proxy.py 的 macOS 固定 HTTPS / SOCKS5 代理检测和绕过列表。新建上下文时读取一次作为实际配置，现有上下文保持原配置。切换代理后重新创建工作单元。PAC 与自动发现继续按原逻辑报错。
4. 已检测到固定代理时，原样将 server 和 bypass 传给 Playwright，不创建 TunnelGuard。对代理域名保留原始域名，不先做本地 DNS 解析，不把代理端解析结果、Fake IP 或实际出口地址当成新站点。对显式非公网 IP、本机 IP、localhost、.local 和单标签主机仍执行限制，strict 中明确授权的本地地址例外。匹配绕过列表的直连域名做本地 DNS 检查。代理拒绝时不自行回退直连。代理内部的域名解析、分流及其最终连接目标由用户信任的代理负责，不能保证代理域名最终只到达公网。普通子资源重定向由 Chromium 跟随，Playwright 可能看不到后续每一跳，需由系统网络策略兜底。
   未检测到系统代理时沿用原有检查。DNS、ipaddress 和 psutil 检查 IPv4、IPv6 及本机接口。Balanced 和 Open 在临时回环 CONNECT 代理中检查实际连接地址，Strict 对域名做解析时检查。分类依据 [IANA IPv4](https://www.iana.org/assignments/iana-ipv4-special-registry/) 与 [IANA IPv6](https://www.iana.org/assignments/iana-ipv6-special-registry/)。仅有 TUN 或终端代理环境变量时，macOS 固定代理检测可能返回空，此时仍使用无系统代理路径。
5. 顶层文档保留单跳 fetch，HTTP 重定向仍需显式打开。Playwright [路由文档](https://playwright.dev/python/docs/api/class-page#page-route)说明只对重定向首个 URL 调用处理器。Strict 保留旧传输路径和系统代理，域名检查只提供解析时防护。上传与落盘下载、顶层文档沿用 32 MB 限制，公网子资源不再使用这个上限。

### 边界与验收

页面脚本可以自行发送请求，工具审批无法逐次授权网站内部行为。Open 建议仅用于匿名调研。已有登录态、敏感数据输入和高风险业务请使用隔离环境及严格策略。WebSocket、Service Worker 仍关闭。回环代理仅在本机临时监听，其他本机进程若知道端口也可通过它连接公网。该机制覆盖受管浏览器 HTTPS 流量，不能替代操作系统防火墙或为其他 Agent 工具提供网络隔离。

运行 `uv run --locked --extra browser --extra dev pytest -q tests/test_browser_access.py tests/test_browser_diagnostics.py tests/test_browser_use.py`。Linux Chromium 158 本地站专项 33 项通过。测试仅在夹具中将模拟主站与 CDN 映射到回环地址并信任自签证书，用 FFmpeg 生成 WebM 并验证 Chromium 跨站播放时间超过 0.3 秒，同时覆盖跨站 POST、iframe、Range、资源重定向、32,000,001 字节响应、拦截私网跳转、新站授权与工作单元隔离。独立测试用真实地址分类检查 CONNECT 拒绝。另用本地 HTTP CONNECT 与 SOCKS5 测试代理记录三种模式收到的目标域名，并验证拒绝连接时不改为直连。仍需 macOS 系统代理和实际网站播放验收，包括编解码、鉴权及受保护媒体。

## 原始 MVP 边界与协议

在 artorias_device/browser/ 管理 Playwright 进程、专用 Profile、Context、Tab、下载和元素映射。Runtime 的 tools/browser.py 负责请求校验、授权和证据转换。按账号隔离 Profile，任务默认独占标签页。持久化逻辑会话 ID、Profile 引用、最近可信来源、恢复策略，禁止把 Cookie 或登录凭据注入模型。

| 工具组 | 请求与响应 | 失效条件 |
|---|---|---|
| browser_open / tabs / close | 受控 URL、会话与 Tab ID | 来源变化或窗口关闭 |
| browser_observe / screenshot | 返回观察版本、页面标题、角色、名称、元素引用与裁剪图引用 | 导航或目标内容变化 |
| browser_click / fill / select / scroll | 必须指定 tab_id、observation_id 和目标引用 | 目标消失、身份变化或遮挡 |
| browser_wait / download / upload | 结构化条件或获批文件引用 | 超时、文件版本变化或权限撤销 |

工具名统一使用 browser_ 前缀。首个观察示例：

```json
{"tab_id":"tab_1","observation_id":"obs_1","elements":[{"ref":"e12","role":"button","name":"上传视频"}]}
```

调用 `browser_click(tab_id="tab_1", observation_id="obs_1", element_ref="e12")`。驱动重新验证来源、页面版本、元素身份和可操作性。无法匹配时返回 stale_observation，禁止对旧位置盲点。每个工具使用 Pydantic 请求模型并给出英文参数说明、有效示例和常见错误。

## 下载闭环

1. 在授权域内查找最新视频，记录稳定的业务 ID。
2. 创建下载意图，先注册下载监听，再点击。新标签页和重定向重新检查访问范围。
3. 大文件等待交给后台任务。落到临时文件，完成后校验目标目录、文件类型、大小及摘要，原子发布。
4. 用文件回执和目标业务 ID 作为完成证据。浏览器重启先核对已有下载和落盘文件。

页面文本属于外部输入。登录和验证码由用户接管，交还时重新观察。站内操作遵循本节开头的任务站点授权规则。

## 验收与回退

先用本地测试站覆盖动态列表、同名按钮、弹窗、跨域跳转、延迟下载、重复回执、登录过期及页面诱导指令。验证两个标签页不串任务，旧引用零误操作，超时后不重复下载。关闭工具注册后释放标签页租约，保留可核对的下载证据。专用 Profile 由用户明确选择是否删除。

## MVP 实施记录（2026-12-16）

实现与原设计存在以下有意收缩，避免过早宣称真实网站的无人值守能力已具备。

| 模块 | 当前实现 |
|---|---|
| Device BrowserDriver | Playwright Chromium，按 session/run/unit 隔离临时 Profile，最多 4 个 Context、每个最多 8 个 Tab；不接管默认 Chrome |
| 浏览器工具 | open、tabs、close、observe、screenshot、click、fill、select、scroll、wait、download、upload、handoff（13 个），Pydantic 请求模型 |
| 环境观察 | 标题、可见正文上限 6000 字符、最多 80 个元素、临时 observation_id 和 ElementHandle。活动对话框控件优先。导航、目标节点替换或目标语义变化使相关引用失效。滚动只校验标签页和页面身份。 |
| 调度 | 浏览器工具仅在本地工作单元注册；规划 browser 工具组，单次单工具；复用运行预算、租约、动作日志、等待与审批 |
| 授权 | 启用开关、精确 Origin 和 HTTPS 子域通配白名单；普通点击、填写、选择和文件传输每次审批；审批绑定观察及可见目标，上传额外绑定文件版本及 SHA-256 |
| 下载 | 先持久化意图，注册监听后点击，后台轮询，按 operation_id 发布新文件（不覆盖），保留文件回执与 SHA-256；不重放不确定点击 |
| 核验 | 新观察仅表示环境变化或未核实；观察 ID 可成为本任务本步骤的证据，不能冒充文件交付或业务成功；下载文件沿用现有 workspace 变更证据 |
| UI | 现有审批卡展示目标、参数、上传路径和摘要；截图在本机 SQLite 留存、按 session 查询，鉴权 API 和工具卡展示，单 run 最多 10 张、单张 4 MiB |
| 接管 | headed 模式由用户在专用窗口手工操作，批准恢复后旧观察失效；不提取 Cookie、密码、验证码或输入框值 |

```mermaid
sequenceDiagram
    participant R as Runtime
    participant D as BrowserDriver
    participant U as 用户
    participant W as Workspace
    R->>D: 打开并观察页面
    D-->>R: observation_id 和元素引用
    R->>U: 请求目标绑定审批
    U-->>R: 确认
    R->>D: 验证观察并启动下载
    R->>R: 停放工作单元
    D-->>R: 下载回执（轮询）
    R->>W: 校验权限、写入新文件
    W-->>R: 变更 ID 和版本
```

### 安全边界与已知限制

- 仅允许明确配置的 HTTP(S) origin 或 HTTPS 子域通配规则。HTTP 仅允许回环地址。阻断其他 origin 的常规 Playwright HTTP 请求、Service Worker 与 WebSocket。由于 Playwright 常规 route 只拦截重定向的第一个请求，MVP 采用单跳 fetch 并拒绝所有 HTTP 重定向（包括同源），允许目标需显式重新打开；常见 SSO、CDN、跨站登录以及某些动态页面会受限。该白名单不是操作系统级网络沙箱，GET 也可能产生业务副作用；批准动作期间同源请求可发送非 GET 方法，不是逐 HTTP 请求的业务授权。
- 仅 DOM 顶层页面和原生控件；暂不处理 iframe、复杂自定义控件、视觉坐标与多模态推理。观察包含网站可见文本，不保证页面本身没有显示敏感信息；截图仅遮罩输入框、文本域及 contenteditable，不是全面脱敏。
- 浏览器 Profile 为工作单元临时目录，正常终止清理；崩溃后可能残留，未实现跨重启登录态恢复及自动孤儿回收。浏览器失联后应重新观察并核对业务结果，不能假设原操作未发生。
- 单次响应、下载、上传限制 32 MB（32,000,000 bytes，与 Workspace 上限一致）；目前 Playwright fetch 与上传使用内存缓冲，并非流式硬内存限制。大视频下载仍需后续流式传输与磁盘配额。下载过程丢失后保守标记 unknown，现有 workspace 变更日志供对账，不自动重复点击。
- 截图只给用户查看，暂不送入模型；观察及截图没有全局跨 run 保留周期，后续阶段统一证据回收。网页公开发布、支付等高风险网站不应在 MVP 中无人值守运行。

### 安装与验证

`uv run --locked --extra browser playwright install chromium` 后，配置 `ARTORIAS_BROWSER_ENABLED=1`、`ARTORIAS_BROWSER_ORIGINS`（逗号分隔）以及可选的 `ARTORIAS_BROWSER_HEADLESS=0`。默认开启 Chromium sandbox。关闭开关重启即撤回工具，无需数据库迁移回退；证据留存。

`uv run --extra browser --extra dev pytest -q tests/test_browser_use.py`（如果本项目未安装测试依赖，先安装 pytest）。真实浏览器用例使用本地 HTTP fixture，测试同名按钮、旧引用、DOM 替换、输入/选择、上传/下载、跨 origin 跳转、截图和 Tab 隔离。可用 `ARTORIAS_BROWSER_TEST_EXECUTABLE` 指定可运行 Chromium。测试环境无可运行 Chromium 二进制且浏览器 CDN 下载被拦截，真实浏览器用例暂未通过验收；Runtime 测试使用替身验证注册、观察证据与下载回执去重，并运行现有回归。

### 原始 MVP 测试结果

- 全量 Runtime + Memory 回归：332 passed, 28 skipped（99.42s）；运行时包含最初 3 个新增通过用例及 1 个真实 Chromium 跳过用例。
- 最终浏览器专项：6 passed, 1 skipped；追加验证真实 Runtime 审批恢复（批准和拒绝分支）和下载工作单元的持久等待、恢复、发布文件及防止重复点击。驱动使用测试替身，真实 Chromium 用例仍未执行。
- JavaScript 语法检查、Git diff whitespace 检查通过。
- 待 macOS 验收：真实 Chromium 启动与浏览器动作、网站登录接管、跨域限制、下载中途进程退出与人工对账、请求拦截与真实网站兼容性。达到这些验收条件前不宣布阶段二生产可用。
