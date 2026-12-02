# Changelog

## 0.8.0

- 本机 `run_python`：隔离/工作副本、声明式输入输出、产物发布与下载、覆盖冲突保留、启动核对未知执行。
- 新增执行记录与发布幂等表；不移动旧数据库、Blob 或用户文件。
- 详见 [v0.8 发布说明](docs/releases/release_v0.8.md)。

## 0.7.0

- 拆分为 `artorias_shared`、`artorias_device`、`artorias_server`、`artorias_web`、`artorias_local_app` 五个包。
- 组合根统一注入模型、workspace、工具、checkpoint、执行后端与 runner。
- 服务端不再导入设备实现；远端连接器需要显式注入。
- 详见 [v0.7 模块拆分说明](docs/design/module_split_v0.7.md)。

## 0.6.0

- Web 拆分为 HTML、CSS 与 ES Modules。
- 业务表与 checkpoint 表增加时间字段、兼容迁移与自动更新时间。
- Task 需求版本化 patch、来源快照、幂等交付与累积进展。
- 上下文采用 Step 成果与分页引用，增加规划与运行时请求大小保护。
- 详见 [v0.6 发布说明](docs/releases/release_v0.6.md)。
