# 阶段五 · 多模态感知与上下文预算

[返回总方案](README.md) · 设计阶段。依赖阶段二、四的可版本化环境。

## 输入协议

Observation 包含 observation_id、observed_at、device_id、应用、窗口、目标版本、state_hash、elements_ref、screenshot_ref 和 changes。优先获取结构化控件和变化摘要。目标缺失时使用 OCR、局部截图，最后考虑整窗。截图标记窗口边界、像素比例和坐标原点。动作前重查目标，过期引用只能用于回溯。

扩展 ModelCapabilities，声明 supports_tools、supports_structured_output、supports_vision、supports_multiple_images、supports_computer_use、max_image_pixels、max_context_tokens。文本模型负责规划和结构化动作。视觉请求先脱敏，再根据授权选本地或云端。缺少视觉能力时明确返回需要用户协助，禁止猜测坐标。

## 统一压缩顺序

| 优先级 | 内容 | 降级 |
|---|---|---|
| 5 OPTIONAL_GUIDANCE | 可选经验与示例 | 摘要后移除 |
| 4 PREVIEW | 旧 DOM、截图、日志 | 局部化、转引用、移除 |
| 3 RECENT | 近几轮动作及效果 | 折叠已确认连续动作，按时间淘汰 |
| 2 SUMMARY | 阶段进展与 Topic | 骨架化并保留证据引用 |
| 1 DEPENDENCY | 必要业务对象和前序回执 | 清空详情，保留可回读引用 |
| 0 REQUIRED | 当前目标、权限、有效目标、未核对副作用 | 永不裁剪，超限时缩小观察范围或暂停 |

先剔除失效环境，再按原六级调度执行两阶段压缩。LatestStateOnly 保留每个当前目标最新状态，ObservationDelta 只传变化，VisualProjection 选取局部或引用，ActionTraceFold 把已验证操作折叠为阶段结果。上传 20%、60%、100% 可折叠为完成状态、上传 ID 和轨迹引用，不能折叠未决提交。

## 验收与回退

图片二进制保留在设备证据存储。发送时才解析允许的引用，同时计算图片、Token 和请求字节预算。模拟 500 次观察，验证上下文上限、失效引用、按权限回读、图片删除和不同 Provider 降级。切换回纯文本模式时保留结构化元素，无法确认目标就暂停。
