# 阶段三 · 常驻服务和事件驱动

[返回总方案](README.md) · 设计阶段。依赖阶段一。先支持本地单用户。

## 生命周期

由用户明确启用登录启动。通过 SMAppService 管理用户会话内的服务，复用 sqlite_scheduler_owner 保证同库只有一个本地调度器。SwiftUI 仅连接服务，菜单栏显示运行任务、暂停、恢复和彻底退出。服务健康检查覆盖 Runtime、Memory、监听器和队列，连续启动失败采用有上限的退避并通知。注销或锁屏后停止前台控制，唤醒后刷新时钟、网络和权限。

## 持久化与去重

| 表 | 关键字段与约束 |
|---|---|
| automations | owner、goal、workspace、policy、enabled、version、cursor |
| automation_triggers | automation_id、type、rule、timezone、next_fire、missed_policy |
| trigger_events | trigger_id、source_key、observed_at、payload_ref，触发器内唯一 |
| automation_runs | automation_id、event_id、task_id、status、result_ref，事件只消费一次 |

以每周一 08:00 的 GitHub 周报为例。采用时区 Asia/Shanghai 和 cron 表达式 `0 8 * * 1`，按计划发生时刻生成唯一键。离线错过多次默认合并补跑一次，上一轮未结束时按配置跳过或排队。保存本次查询上界，交付成功后才按版本更新游标。时区或夏令时变化要测试重复和不存在的本地时刻。

首批 manual、once、cron、filesystem、process_exit。文件按稳定身份、修改版本和路径去重，过滤临时文件与自身输出。事件入库、消费记录、任务创建经事务或可靠发件箱衔接。监听器只做规则匹配，空闲时不发模型请求。后续再加入 webhook、设备上线和任务完成事件。

## 验收与回退

关闭窗口仍能运行，暂停时停止派发，彻底退出后不自动复活。模拟同一视频多轮写入、事件重复、休眠错过触发、并发触发、无权限目录和进程崩溃。每个有效事件至多建立一个运行记录。停用规则后不再领新工作，保留历史和游标，允许用户另行取消在途任务。回退时注销登录项并恢复手动启动。
