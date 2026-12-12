# Changelog

## 未发布

- `run_command` 改为 `bash -c` + macOS Seatbelt + 目录/命令/读写三层授权；默认关闭，通过 `ARTORIAS_COMMAND_SHELL=1` 启用。
- 删除 `isolated` / `workspace_copy` 兼容层，`run_python` 与 `run_command` 只保留就地 `workspace_ro` / `workspace_rw`。
- 新增 [run_command 与授权设计](docs/design/execution/run_command_authorization.md)。

## 0.8.0

- 本机 `run_python`：隔离/工作副本、声明式输入输出、产物发布与下载、覆盖冲突保留、启动核对未知执行。
- 新增执行记录与发布幂等表；不移动旧数据库、Blob 或用户文件。
- 详见 [v0.8 发布说明](docs/releases/release_v0.8.md)。

## 0.7.0

- 拆分为 `artorias_shared`、`artorias_device`、`artorias_server`、`artorias_web`、`artorias_local_app` 五个包。
- 组合根统一注入模型、workspace、工具、checkpoint、执行后端与 runner。
- 服务端不再导入设备实现；远端连接器需要显式注入。
- 详见 [v0.7 模块拆分说明](docs/design/deployment/module_split_v0.7.md)。

## 0.6.0

- Web 拆分为静态模块，Task 新增版本化需求和幂等交付。迁移和其他改动见 [v0.6 发布说明](docs/releases/release_v0.6.md)。
