# A/B/D/E 本地 CUR 首版实现与验证边界

## 运行及配置

默认不启用 CUR，旧 browser 路径保持兼容。启用后浏览器工作由本地 CUR 执行单元承接，通用文件、命令、调度、Event Intake 不变。
云端没有本地 CUR 设备端消费者，G 阶段再接入 Gateway。

```.env
ARTORIAS_CUR_ENABLED=1
ARTORIAS_CUR_STEPS=256
ARTORIAS_CUR_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
ARTORIAS_CUR_MODEL=<账号实际可用的支持图片输入且能返回JSON的模型ID>
ARTORIAS_CUR_API_KEY=<自己的密钥>
ARTORIAS_CUR_MEDIA_ENABLED=0
# 如需混合及两帧模式，显式改为 1；用户仍需审批
ARTORIAS_BROWSER_SECURITY_MODE=balanced
ARTORIAS_BROWSER_HEADLESS=1
# ARTORIAS_BROWSER_EXECUTABLE=/path/to/chromium
```

BASE_URL 使用 HTTPS API 前缀，不包含 /chat/completions。上述是可配置示例，不是已验证的模型或地域访问承诺。模型配置不修改 Main 模型。
安装项目 browser extra、Playwright Chromium；在本地启动原有 resident 服务。
当前媒体适配采用图像数据 URL，不依赖视频 API，未来 H 扩展短视频和更完整时序。
站点内容本身不可信；网页文本及开启时的屏幕帧会发送到已配置的模型提供方。
即使遮罩输入字段，页面仍可能显示敏感内容，用户应审查委派审批范围。

## 划分工作

Main Agent 负责业务目标、依赖关系、普通文件和脚本、结果分析与最终验收。需要实际操作浏览器时，把同一站点内连续的交互和核验合为一个 `computer_use` 单元。搜索、翻页、等待、弹窗处理、点击和结果核对都由 CUR 自己决定。用户指定的上传、下载和截图发布可随单元授权。链接本身不代表需要操作页面。

例如“到后台导出订单并统计销售额”，在 Step 的 `allowed_tool_groups` 中允许 computer_use 和所需的通用能力，提交以下 work_proposal。纯网页任务可以只保留第一个单元。

```json
{
  "units": [
    {"key":"export","executor_type":"computer_use","goal":"导出本月订单，核对月份和文件","output":"订单文件的产物 ID 和月份","computer_use":{"surface":{"kind":"browser","url":"https://example.com/orders"},"download_paths":["orders.csv"]}},
    {"key":"sum","executor_type":"main_agent","goal":"从订单文件计算销售额","output":"销售额与统计口径","depends_on":["export"],"tool_groups":["project_read","execution"]}
  ],
  "combine":"核对时间范围和统计口径，交付销售额及文件引用"
}
```

- 初始规划可直接声明执行单元。执行中才发现需求时，根单元使用 propose_work_plan，普通子单元可以追加一个 CUR 前置依赖。已有直接 CUR 依赖的子单元不能重复追加。追加时继承原有前置依赖，完成后恢复原单元。
- CUR 单元不调用 Main 模型。新任务不注册 delegate_computer_use，旧日志只允许恢复存量调用。工作单元 ID 决定稳定的委派标识。主库 cur_delegations 持久化待投递请求，设备 SQLite 队列独立消费。等待释放 Main Worker，普通进度只更新事件流，暂停或终态唤醒原单元。
- 用户审批固定站点、目标、操作、模型、媒体、文件范围和依赖摘要。直接依赖的结果每项最多取前 4000 字符发送给 CUR 模型。不要在依赖结果中放密钥或无关私密内容。上传检查内容哈希，下载和截图通过 Workspace 发布且禁止覆盖。每轮验证授权，已派发的操作无法撤回。
- candidate_done 只代表有观察依据的候选结果。根单元验收事实和产物，报告缺口。CUR 阻塞后跳过依赖它的执行分支，独立单元继续，根单元汇总。
- DOM 提供元素与文本。启用媒体后支持 hybrid 和 temporal 双帧，只有最新带截图的观察允许坐标点击。普通观察不创建文件。

## 决策、纠错与恢复

每次只派发一个动作。按 type 区分动作，复用页面、观察、元素目标等字段。模型仅看到当前可用的动作、观察模式和目标类型。scroll 不接受 target，wait 不接受 observation_id 或 target。驱动执行前仍核验授权和最新观察。

| 情况 | 同一 CUR 任务内的处理 |
|---|---|
| JSON 或参数不合法、遗漏上一步评估 | 给出错误路径、允许字段和修正提示，保留待评估动作，不派发错误动作 |
| 限流、服务端临时故障、网络超时 | 退避后重新决策，期间检查取消和授权 |
| 遮挡、引用过期、观察失败且确认未执行 | 丢弃失效观察，重新观察、等待或换策略 |
| 可能已提交，回执不明 | 尝试只读观察，暂停请用户核对，恢复后仅允许只读检查。禁止自动重复输入 |
| 需要人工介入 | 暂停等待用户。可见窗口模式可接管，设置 ARTORIAS_BROWSER_HEADLESS=0。拒绝后终止 |
| 重启 | 从 cur_checkpoints 恢复进度、证据和产物引用，重新观察。未确认输入先核对，旧 epoch 不得写入 |
| 决策额度用完 | 默认 256 次模型请求，包含纠错和重试。用户同意后同一委派追加同等额度，重启不重置 |

新任务只设总决策次数。动作和媒体字节数用于统计。单次请求大小、文件大小以及授权约束仍有效。老委派沿用已审批上限。检查点保存最近 32 条动作摘要，不保存原始截图、网页正文或输入动作参数。进程重启后无法保证恢复原标签页或登录态。

## 可复现测试

```bash
python -m pytest -q -rs tests/test_cur*.py
python -m pytest -q -rs tests/test_browser*.py tests/test_general_execution.py
# 有 Chromium 时
ARTORIAS_BROWSER_TEST_EXECUTABLE=/path/to/chromium python -m pytest -q tests/test_cur_browser.py
```

验收包含严格 schema、模拟 API、去重与设备恢复、撤权时模型迟到、真实 Main Agent
审批/挂起/恢复及模拟浏览器。Chromium 测试采用本地测试站且同样走完整 Main 流程。
运行条件不满足时，pytest 会明确跳过真实浏览器分支。

## 尚未达到发布门槛

未运行真实千问 API，未完成 B 的 100+30 目标标注集、费用及准确率评测。
未完成 E 10 个任务各三次真实浏览器验证；通用桌面、全视频输入暂未开放。
效果不确定时通过原有审批通道核对，尚无独立对账 UI。
取消/撤权阻止后续派发，但不能撤销已经进入浏览器/网站的动作。
生产安全与 72 小时测试、云端配对均留到后续阶段。

B 评测入口（不执行任何动作）：`python -m artorias_shared.cur.evaluate corpus.jsonl`，
默认使用样本的 scripted_decision；加 `--live` 才真实调用配置好的模型。
每条 JSONL 的 schema 见模块文档字符串；按 mode 汇总合法率、目标首次命中率、
拒绝集误派发次数、P50/P95、可用 token 统计。提供账号实际费率后才能估算费用。
此工具及其小型单测验证评分逻辑，不替代真实 130 条脱敏数据集。

## 视觉 Action 与串行 Agent Loop

设置 ARTORIAS_CUR_ENABLED=1、ARTORIAS_CUR_MEDIA_ENABLED=1 和 ARTORIAS_CUR_VISUAL_ONLY=1，重启本地服务并创建新任务。默认保留原模式。切换后审批范围变化，需重新授权。

每轮返回一个 Decision，Worker 分配 action_id，检查 scope、surface_id、observation_id，执行后返回 Receipt 与新画面。下一轮通过 assessment 评价实际效果。done、blocked、handoff 沿用 Decision.kind，取消沿用任务生命周期。

| 动作 | 参数与语义 |
| --- | --- |
| move | target，可选 via 路径点 |
| click | target、button、count |
| mouse_down / mouse_up | 当前光标按下或释放 button |
| drag | start、target、可选 via |
| scroll | delta_x、delta_y（CSS 像素，右和下为正），可选 target |
| type | text，输入到已聚焦的可编辑控件 |
| keypress | keys，如 ["Control","a"] |
| key_down / key_up | key，支持四种修饰键，跨轮保持 |
| screenshot / wait | surface_id，wait 可带 duration_ms |
| zoom | top_left、bottom_right，返回完整画面和局部截图 |

坐标引用完整视口的 0–1000 范围。zoom 后以第一张全图定位。等待及截图可延后评估。观察携带 cursor、pressed_keys、pressed_buttons，切换标签前先释放，接管或退出时执行器清理。

当前视觉模式仅支持受管浏览器。DOM 内容不发送给模型，驱动仍用页面元数据做授权、敏感字段和观察校验。输入框截图遮罩保持不变。上传、下载及元素引用操作继续使用默认模式；capture 发布截图须显式授权。
