# Workspace 产物与 Step 交付

[返回 CUA 设计](README.md) · 2026-12-17

## 设计判断

动作标识、环境观察和文件证据分别承担不同职责。执行 ID 可以解释一次运行的结果，单次执行可能没有文件，也可能产生多个文件。观察 ID 只能指向当时的页面状态。交付文件必须能重新取回对应字节并通过版本校验。用户授权的边界仍是会话、所属账号和 Workspace。

复用 Workspace 已提交变更作为文件索引。每个新文件版本使用同一个值作为 artifact_id 与 change_id，避免两套文件登记不一致。已有脚本回执中的异名 ID 按 published 映射回 change_id。SHA-256 表示内容版本，相同字节仍可有不同的来源 ID。

| 来源 | 产物与索引 | 验收 |
|---|---|---|
| 项目文件创建、修改 | change_id，Workspace 变更日志 | 校验提交后的版本 |
| 浏览器下载 | download_id 同时用作文件 ID，原用户指定路径 | 成功写入才能作为文件交付，失败的任务 ID 不可用 |
| 浏览器截图 | screenshot_ref 与文件 ID 一致，写入 .artorias/screenshots/ 下的 PNG | browser_captures 保存引用、来源观察和摘要 |
| Python、Shell | execution_id 指向执行，artifact_paths 中每个成功发布的文件取得独立 ID | 发布版本保存在 .artorias/outputs/ 下按 ID 隔离的子目录 |
| 页面观察、进程状态 | observation_id 或 execution_id | 可作为里程碑证据，不能用于文件交付 |

## 保存与读取

1. 产出工具使用执行单元已绑定的 WorkspaceService。只读空间拒绝保存。设备与托管云存储沿用原写入、不可变备份及变更记录。独立设备通过 Gateway 返回带 run、task_id、step_key 的 gateway_file_changes。Runtime 的文件索引保存引用和摘要。内容在 Workspace 所属端，传输中的字节与工具读回的预览仍可能出现在传输回执及对话记录中。
2. artifact_read 接受 artifact_id。默认返回文本预览、长度、摘要等，PNG 还可返回宽高。format 支持 metadata、text、base64 和 auto。offset 与 limit 按字节计，单页最多 12000 字节，按 next_offset 继续。工具核对会话和当前任务绑定。输入模型的文本一律按外部数据处理。此工具不提供视觉识别。
3. 读取时以原变更的 workspace_id 查找位置并重查当前授权，调用原端 change_content 获取提交版本，重新计算 SHA-256。切换会话默认空间不会改变历史交付。原设备离线、授权撤销、找不到版本或内容损坏时失败，不回落到同名路径。
4. 当前 Step 的可用证据按 session、run、task、step 过滤。finish_step 校验声明的 deliveries 和文件证据，保存 verified_deliveries。仅在最终回复合成之后附加已交付文件的 Markdown 引用，格式为 `[文件名](artifact:ID)`。前端把引用转换为下载按钮，通过带身份头的 GET /api/sessions/{sid}/artifacts/{ref} 取回文件。新旧截图入口、审阅和执行下载兼容已保存的引用。
5. 已有 browser_screenshots 表保留只读兼容。可确定原始 Run、Unit、Step 和 Workspace 的历史截图支持按 ID 读取。没有对用户存量项目做批量改写。老数据不会自动变成本次 Step 的证据。

## 使用示例

脚本需要声明要交付的文件。路径相对于工作空间根目录，最多 8 个。示例使用 run_python。

```json
{"code":"from pathlib import Path; Path('report.csv').write_text('id,name')","mode":"workspace_rw","artifact_paths":["report.csv"]}
```

执行成功后检查 published 和 publication_errors。脚本直接在工作区运行，未声明的临时文件不会自动归档。发布对声明路径在采集时的内容做快照，无法证明文件由该进程独占生成。当前单文件写入上限为 32,000,000 字节，浏览器截图上限为 4 MiB。

```json
{"artifact_id":"<published ID>","format":"text","limit":4096}
```

```json
{"step_outcome":"completed","final_text":"报告已生成。","deliveries":[{"artifact_id":"<published ID>","role":"report"}]}
```

## 部署和验证

更新 Runtime、API 与 Web 前端并重启。新表和网关 step_key 列按需建立。浏览器执行入口仍限原本启用浏览器的本地 Runtime。远程存取沿用已有的 Workspace 网关能力。无需启用实时批次即可使用产物工具。

重点测试位于 tests/test_workspace_artifacts.py 和 tests/test_workspace_runner_ports.py。覆盖本机、托管云空间、网关设备、权限撤销、跨会话拒绝、只读保护、源文件覆盖、备份篡改、历史截图、脚本部分发布以及浏览器专用工作单元的最终回复。
