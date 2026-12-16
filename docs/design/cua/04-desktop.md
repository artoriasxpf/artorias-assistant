# 阶段四 · macOS 原生操作与人工接管

[返回总方案](README.md) · 设计阶段。复用阶段二观察和验证协议。

## 进程和操作边界

在 apps/macos/NativeHelper/ 建 Swift 用户会话进程。NSWorkspace 管理应用，AXUIElement 读取控件和执行语义动作，ScreenCaptureKit 按需捕获获批窗口，CGEvent 仅在目标可核实时兜底。Python 侧 artorias_device/desktop/ 通过鉴权 IPC 传递类型化请求。Helper 检查调用方身份、设备、登录会话、目标、序号和有效期，不开放任意代码执行。

| 操作 | 目标标识 | 执行前检查 |
|---|---|---|
| app_list / open / activate | Bundle ID 和应用实例 | 允许应用列表 |
| window_list / focus / observe | 实例、窗口 ID、观察版本 | 窗口未被替换 |
| ui_click / set_value / select | 控件引用和角色 | 可操作、范围正确、非安全输入 |
| keyboard_type / shortcut、鼠标操作 | 前台窗口和输入租约 | 用户未接管，焦点和显示器坐标一致 |
| window_screenshot / ui_wait | 获批区域或状态条件 | 屏幕权限和数据范围有效 |

## 抢占协议

同一登录会话内只允许一个前台操作持有者。Helper 每次输入前核验租约代次、前台应用、窗口和控件。检测用户操作、锁屏、权限撤销或紧急停止时停止队列、释放按键并作废旧代次。只有用户主动交还且重新观察后才允许继续。无障碍和屏幕录制权限按需申请，拒绝后退回可用能力。

## 验收与回退

在测试账户打开字幕编辑器、载入视频和字幕、改首行、另存副本，重新读取并确认原文件未变。测试跨显示器缩放、切换窗口、弹窗、用户抢占、撤权和 Helper 崩溃。故障时不向其他应用输入内容。停用原生工具并断开 Helper 后，文件与独立浏览器任务仍可运行。
