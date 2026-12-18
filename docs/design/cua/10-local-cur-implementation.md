# A/B/D/E 本地 CUR 首版实现与验证边界

## 运行及配置

默认不启用 CUR，旧 browser 路径保持兼容。启用后本地 Main Agent 只注册
`delegate_computer_use`，通用文件、命令、调度、Event Intake 不变。
云端没有本地 CUR 设备端消费者，G 阶段再接入 Gateway。

```.env
ARTORIAS_CUR_ENABLED=1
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

## 代码与职责

- A: shared/cur/contracts.py，所有输入为有版本的严格 schema，身份及授权信息由运行时注入。
- B: shared/cur/model.py，独立模型配置、JSON 输出与 PNG 数据、ScriptedModel 测试替身。
- D: runtime/cur/service.py，Main DB 的 cur_delegations 是持久化 outbox；设备 cur.sqlite 是独立
  队列和动作日志。主工具 ConditionPending 释放 Worker；bridge 按委派 ID 去重投递，
  结果写回 Main DB 并加速 wait_conditions 唤醒。定时复查兜底，避免结果先于等待登记。
  设备侧在调用浏览器之前持久化动作执行状态，在重启后将 active 标为 needs_reconciliation；
  当前不自动重放任何 active 委派。Main Agent 的任务完成判定独立于 candidate_done。
- E: local_app/cur_browser.py，复用现存 BrowserDriver；本地 composition root 组装，
  运行时本身不导入本机驱动。每次委派审批固定 site、目标、动作、路径、模型及媒体配置；
  协议绑定固定工作空间，上传校验审批时的内容哈希，下载与显式 capture 采用 Workspace
  publish 的无覆盖语义。每次决策与动作前检查授权/有效期；撤权后不继续新动作。
  当前只以语义元素引用输入，坐标/Canvas 未开放。
- DOM：文本、元素引用、CSS 边界；hybrid：同步遮罩截图和 DOM；
  temporal：两帧按顺序带时间戳进入同一次模型调用，只有最后一次观察可用于输入。
  普通观察不生成 Workspace 正式文件；capture 仅允许已审批的精确路径。
- 本地启动阶段受既有 SQLite scheduler owner 保护，主调度、CUR bridge 和 device worker
  是三个独立协程；健康检查监视它们。尚无跨本地/云端共享的物理设备仲裁（G）。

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
未完成 E 10 个任务各三次真实浏览器验证；裸坐标、Canvas、全视频输入暂未开放。
CUR 人工接管当前为 blocked 结果，原有浏览器手动接管能力未迁入 CUR；
执行中崩溃后也需人工核对状态，尚无独立对账 UI。
取消/撤权阻止后续派发，但不能撤销已经进入浏览器/网站的动作。
生产安全与 72 小时测试、云端配对均留到后续阶段。

B 评测入口（不执行任何动作）：`python -m artorias_shared.cur.evaluate corpus.jsonl`，
默认使用样本的 scripted_decision；加 `--live` 才真实调用配置好的模型。
每条 JSONL 的 schema 见模块文档字符串；按 mode 汇总合法率、目标首次命中率、
拒绝集误派发次数、P50/P95、可用 token 统计。提供账号实际费率后才能估算费用。
此工具及其小型单测验证评分逻辑，不替代真实 130 条脱敏数据集。
