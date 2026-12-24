> 本文档涉及的旧精确输入规则由后继变更退役。新引导的 Turn 与 execution 归属在实际采用时确定。 [后继规范](../separate-thread-steering-from-message-queue/specs/execution-steering/spec.md)

## Why

Thread 的 Turn 目前只接受用户消息作为根。Goal、委派和其它内部触发的对话任务虽然也在回答和调用工具，却走独立执行历史，导致运行计时、思考和工具过程、最终回复在实时与刷新后表现不一致。用户在一轮刚结束时点击 steer 也需要有明确、可继续发送的交互。

## What Changes

- 每项被 Thread 接受的独立对话任务默认创建一个 Turn，记录真实任务输入和触发来源。已结束的 Goal 轮之后发起的下一轮、自动化派发和有任务 seed 的 Thread 首次执行都使用同一准入合同。
- 保留 `turn_id` 与 `execution_id`。任务恢复保留原 Turn，执行控制定位实际执行。回执按明确的因果关系进入原任务、作为通知，或作为独立任务由接收 Thread 接受。
- Composer 显式 steer 固定绑定点击时的活动执行。目标失效时保留原输入，由用户一键选择发送为新一轮。已接收但未应用的 steer 使用原回执给出同一操作。
- 会话实时事件、启动快照、历史分页和三层过程展示统一绑定到真实 Turn 与 Item。自动触发的 Turn 从实际开始计时，显示思考、工具和权威结果，可按原阅读锚点定位。
- **BREAKING**：对话执行的准入、持久化和历史投影合同更新，原 Thread 对话任务的无 Turn 活动路径退出。仅通知与真正的派生执行仍按自己的归属表达。

## Capabilities

### New Capabilities

### Modified Capabilities

- `itemized-rollout-context` — 任务根、准入、执行归属和资源冻结。
- `rollout-checkpoint-storage` — 任务 acceptance 与队列绑定、执行和 Turn 终态。
- `context-injection-lifecycle` — 任务触发和上下文发布的边界。
- `context-history-markers` — 注入标记锚到第一个实际消费它的任务根。
- `checkpoint-context-branching` — 非用户消息根的锚点能力和可恢复执行。
- `checkpoint-history-loading` — 各类任务统一历史分页、无 Turn 记录的适用范围。
- `session-turn-history` — 来源、计时、执行和最终回复的投影。
- `session-fifo-message-delivery` — 用户消息优先、队列来源及输入交接。
- `workspace-persistent-tasks` — Goal 推进、定时动作和条件判断的任务归属。
- `execution-steering` — 活动执行资格和过期提交转发送的交互。
- `turn-message-stream` — Turn 连续性、execution 控制和实时归属。
- `conversation-process-presentation` — 同一过程模型、稳定的展示绑定和计时。

## Impact

影响工作区后端的 Thread 入队、Goal／自动化／协作派发、rollout 存储与恢复、历史和实时接口，以及共享会话前端的 Composer、过程投影与阅读位置。基于当前的 `add-execution-steering-boundaries`、`add-activity-group-live-item-summary` 改动编写，合并规范时先落实这两项的基线。现有发布记录为空，已登记旧迁移仍由原 owner 管理。
