# 结构化输出与工具参数修复

`task_plan` 直接向 `model_provider.prepare_structured` 请求 `Plan`。响应通过严格 Pydantic 校验后，Planner 根据本轮候选绑定任务版本，业务仓库再检查引用、依赖和并发版本。如果响应格式不合法，Planner 携带原请求、前一次输出和字段错误，重新请求一次。

## 工具契约与调度

| 工具 | 对外参数模型 | 执行前验证 |
| --- | --- | --- |
| `propose_work_plan` | `WorkProposal` | `units` 和 `combine` 必填。子单元标识唯一，依赖只能指向本计划中的子单元，依赖图必须无环 |
| `finish_step` | `FinishStep` | `step_outcome` 和非空 `final_text` 必填。只读校验按当前 step 要求核对自评、交付和证据引用 |
| `finish_work_unit` | `FinishWorkUnit` | `result` 唯一必填，`outcome` 默认 `completed`。部分完成与受阻的交接沿用调度语义 |

工具通过 `args_schema` 向 DeepAgents 发布 Pydantic 契约。运行时把选定工具注册到 `tools.argument_repair.RepairRegistry`。新工具可沿用此方式，可选的 `preflight` 回调仅检查上下文约束，发现模型可纠正的问题时抛出 `InvalidToolArguments`。

```mermaid
flowchart TD
    A["DeepAgents 生成工具调用"] --> B["执行前校验"]
    B -->|通过| E["使用原调用 ID 执行工具"]
    B -->|参数错误| C["携带原上下文请求一次结构化参数"]
    C --> D["校验修复结果"]
    D -->|通过| E
    D -->|失败| F["返回错误结果"]
```

中间件在请求预算裁剪后，保存产生该工具调用的有效模型上下文。工作单元因模型调用预算让出时，恢复后的工具节点从检查点取得同一份上下文。修复请求保留原系统指令、用户消息、任务范围、已配对的工具历史和运行时提示。原参数、错误和本轮尚未完成的工具调用以普通数据追加。独立请求只允许返回指定参数，不绑定业务工具。

参数合法时不产生额外模型请求。参数错误时每次原工具调用最多自动修复一次，并计入现有工作单元和步骤的模型调用额度。修复请求超出字节预算时返回 `repair_context_too_large`，保留原请求中可见的信息。工作单元提交与回执在同一个事务内持久化，可以通过原调用 ID 识别重放。显式 `finish_step` 提交失败时不会进入缺失交付补交，criteria 自评和任务摘要不会被推进。模型从未发起 `finish_step` 时，仍可用检查点历史调用缺失交付恢复路径。

## Provider 选择

会话选定的模型决定接口协议、推理档位、正文格式和工具参数约束。设置保存在模型目录中，每次启动 agent loop 时读取一次。规划与参数修复都使用独立的正文结构化请求。模型选择 JSON Object 时，调用端将目标 schema 放入系统消息。选择 JSON Schema 时，OpenAI 使用原生格式，Anthropic 使用 `output_config.format`。关闭正文结构化的模型会在需要结构化输出时报告能力不足。

支持 strict 的模型在普通循环中只给三个提交工具启用 strict。所有提交仍执行 Pydantic 和业务校验。`local_reviews` 在线路上使用包含 key 的规则数组，执行验证时按 key 索引规则，已有步骤中的字典格式也可读取。
