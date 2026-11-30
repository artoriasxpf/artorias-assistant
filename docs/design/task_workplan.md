# TaskStep 与 WorkPlan

Task Planner 负责识别业务目标、任务关联、步骤约束和跨步骤依赖。能够提前列出独立产物和依赖时，可在步骤提供 `work_proposal`。遇到信息不足的复杂步骤，root 可先调用工具探索，再通过 `propose_work_plan` 提交通用执行计划。预算切片由调度器处理。

调度器以稳定的 WorkUnit 为领取对象。无依赖单元并行运行，后继在其所有前置单元完成后领取。子单元用 `finish_work_unit` 持久保存结论，root 使用 `finish_step` 完成业务交付。用户请求的最终答复可综合多个 TaskStep 的交付结果。

完整的数据模型、状态、预算和恢复规则见 [通用 Task WorkPlan](general_task_work_plan.md)。文件分析仍使用普通 workspace 工具，通过 WorkUnit 结果传递结论。
