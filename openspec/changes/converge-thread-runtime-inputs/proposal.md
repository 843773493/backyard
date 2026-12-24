> 本变更引用的旧输入语义由后继变更退役。资源、封存和恢复继续由原 owner 提供。 [后继规范](../separate-thread-steering-from-message-queue/specs/execution-steering/spec.md)

## Why

内部触发的对话任务大多已统一为任务 Turn，但无 Turn 通知执行仍会在下一个对话 Turn 领取时重新读取旧通知和输出，并可能仅为删除它们而重编模型前缀。结果是用户看得见的答复可能不在模型续接上下文里，原本没变的 `system` 和其它前缀内容也可能失去复用；两类输入在会话中还没有统一的来源展示。另有一个顺序偏差：打断提醒在界面上位于续发消息之前，模型选集却把提醒拼到普通消息之后，组装器又按通知类型统一移到末尾。

## What Changes

- 同一 Thread 内要继续对话、调用工具或给出会话结果的独立任务，统一以现有 `task_input` 开启任务 Turn，复用普通用户 Turn 的队列、模型／工具循环、追加历史和恢复。任务结束及下一次领取不回删已生效的输入和结果。
- 只提供背景信息的事件或状态复用原上下文发布，不创建 Turn，不唤醒模型。自动化仅发布与打断提醒共用现有 ContextStore 来源写入；打断、执行恢复、重试等控制提示仍各归原业务 owner，不冒充新任务或用户消息。
- 在现有 `rollout_context` 内统一新请求选集的定序：旧执行有效收尾 → 打断提醒 → 本次接续输入。模型封存、发送和虚线投影消费同一生效边界；移除查询末尾拼接和组装器按通知类型移尾的规则，不重排已封存前缀。
- 在同一个模块内收敛 Replay 的前缀解析：读取正文、工具闭合校验、建回退分支和 CSM 截断共用一次解析所得的有序范围，不再各用落库编号换算前缀。队列仍在受理时持久化输入、首次领取时发布有效位置。未派发的请求内重试提示不得串到下一轮；压缩、Fork 和派生保留各自的范围与授权，不因重投影、历史依赖或缓存复用而丢掉有效来源或扩大输入。
- 只给调度器返回判定的持久任务模型检查，使用已有派生执行；判断 Thread 仍提供冻结来源和模型方案，空会话也能作为来源。任务 Run 沿派生身份对账，只有该次执行的成功终态结果可驱动实际动作。检查不进入主对话的输入队列、历史或前缀。
- **BREAKING**：退役新执行的通知消费选集和 `runtime_notice_consumed` 重建协议；不再因新 Turn 开始删除已发送的历史。既有历史和封存请求不改写，持久化支持范围按仓库发布基线确认。
- 实际发送给模型的非用户任务输入和可展示的来源复用现有 Transcript 虚线、锚点和按需查看。用户消息、思考、工具、最终回复保持原有展示；受保护内容只显示既有安全信息，不开放原始正文。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `itemized-rollout-context`：统一对话任务准入与追加前缀，退出按通知消费重建。
- `rollout-checkpoint-storage`：不再写入消费集合及专用 transition；保留历史封存事实。
- `checkpoint-context-branching`：Replay 读写共用精确切点；压缩、Fork 和历史读保留各自的选集与来源边界。
- `checkpoint-history-loading`：同 Thread 任务记录进入 Turn 历史；独立派生判断不进入主时间线。
- `context-injection-lifecycle`：保留队列因果边界，划清发布、对话、控制提示和派生判定。
- `session-fifo-message-delivery`：保持用户优先与领取顺序，不冻结旧通知排除集。
- `workspace-persistent-tasks`：条件判断复用派生执行，实际动作沿任务 Turn 交付。
- `context-history-markers`：在稳定锚点统一显示已派发的任务输入与上下文来源。

## Impact

影响工作区后端的 runtime wakeup、持久任务检查、队列、rollout 上下文选择／封存及历史投影，并复用 Web Transcript 的来源虚线和既有实时连接。不新增公开执行入口、独立队列、生命周期服务或正文存储；不改变工作区／Thread 授权、附件与工具副作用归属、压缩阈值和模型方案优先级。以已实施的 `unify-thread-task-turns` 和执行控制、历史标记、派生执行为基线，合并规范时按 `add-execution-steering-boundaries`／`add-activity-group-live-item-summary` → `unify-thread-task-turns` → 本变更的依赖顺序应用，不回滚任务 Turn。
