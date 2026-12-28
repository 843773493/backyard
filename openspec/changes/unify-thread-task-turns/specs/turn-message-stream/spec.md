## MODIFIED Requirements

### Requirement: [Protocol] Message stream events have stable ordering and scope

系统 MUST 为任务 Turn 的每次实际 execution 建立有明确归属的消息流。每个业务事件包含 `session_id`、`thread_id`、`turn_id`、`execution_id`、可选的 `job_id`、`turn_stream_id`、`event_id` 和单调递增的 `event_seq`。事件类型至少覆盖 `stream.opened`、`stream.snapshot`、`model.*`、`block.*`、`tool_call.*`、`tool.*`、`activity.*`、`interrupt.requested`、`interrupt.rejected`、`stream.completed`、`stream.interrupted` 和 `stream.failed`。`stream.snapshot` 的 `event_seq` 表示该流的投影高水位，可以重复发送同一个序号。`turn_stream_id` 是 execution 对应消息流的重连身份，客户端只在同一流的同一展示代内比较 `event_seq`。

#### Scenario: A stream starts with a stable identity

- **WHEN** 一个 Turn 开始产生响应
- **THEN** 系统先创建可重连的 `turn_stream_id`，并发布带 `event_seq` 的 `stream.opened`，后续事件都引用同一消息流标识

#### Scenario: Duplicate events do not change the projection

- **WHEN** 客户端在同一展示代内因重连再次收到已经处理过的 `event_id` 或不大于已确认游标的 `event_seq`
- **THEN** 客户端忽略重复事件，不重复追加 block、工具调用或文本

#### Scenario: Events from another stream cannot be applied

- **WHEN** 客户端收到 `turn_stream_id` 不属于当前消息流的事件
- **THEN** 客户端拒绝应用该事件，并显式记录协议关联错误

#### Scenario: Job retry keeps the TurnStream

- **WHEN** 同一 execution 内发生模型校验重试、路由回退、steer 或按原 execution 继续恢复
- **THEN** 继续使用同一个 `turn_stream_id`；实际重新调用模型时使用新的 `model_call_id`，同代连续时从原游标续接，展示代失效时沿该流重新取得基线

每个实际开始的对话 execution SHALL 沿既有实时入口发布活动身份、可信开始时间、过程事件与权威终态，并在快照保留同一绑定。查询和事件使用精确工作区目标及 SessionThread scope。前端始终以 `turn_id` 聚合任务并沿 canonical Item 保留此前已提交的过程。仅在原 execution 已结算且原 Turn 合法恢复为新 execution 后，新 execution 才取得自己的流与游标；迟到旧终态仅归旧 execution。计时从 Turn 的首次权威开始边界起算。所有触发类型共用既有 WebSocket。

#### Scenario: 已结算的执行不关闭同一 Turn 的恢复执行

- **WHEN** 可恢复 Turn 已为原执行发布终态，用户随后恢复为新 execution
- **THEN** 当前订阅跟随新 execution 并从其游标开始，原流保持可核验的终态；两个执行的已提交 Item 仍属于同一 Turn，前端保留阅读锚点及原开始时间

#### Scenario: Goal 首次实际开始
- **WHEN** 同一 Thread 上的独立 Goal Turn 领取并开始，首个模型 Item 尚未出现
- **THEN** 已有订阅交付实际开始及精确身份，快照与随后的思考、工具、终态继续归入同一 Turn

### Requirement: [Runtime] Execution control is scoped and composable

系统 MUST 为每个 execution 建立独立的运行时执行 scope，并在同一 execution 的多个 ModelCall、Provider stream、ToolCall 和其它长耗时操作之间传播其取消信号。执行 scope MUST 绑定 `execution_id`，对话执行关联原 `turn_stream_id`；内存控制 scope 本身不进入 `message.v1` payload；取消信号 MUST 至少表达取消原因并支持取消 hook，ModelCall 和 ToolCall MUST 可以派生独立的 child scope。执行 scope 只拥有临时操作和持久资源 lease，不拥有 terminal、browser、MCP 连接或开发服务等持久资源的生命周期。

#### Scenario: A Turn owns one execution scope

- **WHEN** 一个 Turn 开始执行并先后产生多个 ModelCall 或 ToolCall
- **THEN** 这些操作共享当前 execution 的父 scope；同一 Turn 恢复后的 execution 使用新 scope，原执行的取消信号不影响它

#### Scenario: Cancellation is passed only to long-running boundaries

- **WHEN** 系统调用 Provider、工具或其它可能阻塞的外部操作
- **THEN** 调用边界可以接收当前 execution 的 scope 或取消信号；纯数据转换、事件序列化和普通查询不因该机制被强制携带运行时 token

#### Scenario: Parent cancellation reaches child operations

- **WHEN** 用户请求中断一个仍在运行的 Turn
- **THEN** 该 Turn 当前被请求停止的 execution 的取消信号级联到当前 ModelCall、Provider stream 和运行中的 ToolCall，子操作收到明确的用户中断原因并进入各自的清理路径

#### Scenario: A child timeout does not imply a Turn interrupt

- **WHEN** 单个 ModelCall 或 ToolCall 达到其局部 deadline，而父 Turn 没有收到中断请求
- **THEN** 系统结束该 child scope 并向 AgentLoop 提供超时事实，由 AgentLoop 决定重试、失败或继续；不得伪造用户 `interrupt.requested` 或直接把整个 Turn 标记为 `stream.interrupted`

#### Scenario: Cancellation releases upstream and tool resources

- **WHEN** Turn 或 child scope 被取消且 Provider/工具已经持有网络、stream、子进程或浏览器资源
- **THEN** 取消 hook 触发对应的 abort/close 清理并释放当前操作 lease；Provider 不再继续向消息流提交新的 delta，工具结果无法确认时保留 `outcome_unknown`，持久资源本身不因 Turn 取消而默认销毁

#### Scenario: Runtime cancellation is not the recovery authority

- **WHEN** 前端断开连接或后端进程在 Turn 执行期间崩溃
- **THEN** 前端断开不得自动取消仍在运行的 Turn；后端重启后不得依赖已经消失的内存取消信号，而必须根据原业务及控制 owner 已提交的事实和可信 checkpoint 恢复中断、失败或 `execution_lost` 状态

### Requirement: [Runtime] Interrupt request and interruption fact are distinct

系统 MUST 将用户中断表达为幂等的 `interrupt.requested`，并将 AgentLoop 停止事实表达为 `stream.interrupted`。请求事件 MUST 与 delta、模型、工具和 stream 终态使用同一消息流顺序；原控制入口按已绑定 execution 核验，持久受理后立即向该 scope 发送取消信号，不等待展示发布，取消当前操作并释放 operation lease。`stream.interrupted` 不得被解释为工具结果成功、持久资源已销毁或副作用已回滚。

#### Scenario: Interrupt is requested while the stream is active

- **WHEN** 用户对运行中的 Turn 发起中断
- **THEN** 系统先持久受理控制决定，按序投影 `interrupt.requested` 且不等待展示，阻止其后的新 block/tool delta，再取消受影响 execution 的 scope，闭合已有 partial block/tool_call，等待 Provider/工具确认停止并在 AgentLoop 停止事实确认后发布 `stream.interrupted`；未确认的工具结果仍以 `tool.completed(status=completed, outcome=outcome_unknown)` 或恢复等价事实标记，无法确认停止时改为 `stream.failed(execution_lost, after_interrupt_requested=true)`

#### Scenario: A delta races with an interrupt

- **WHEN** 一个 delta 与中断请求同时到达
- **THEN** event_seq 的线性化顺序决定结果；中断请求之后到达的该 execution 的迟到 delta 被拒绝，不污染后续恢复

#### Scenario: Interrupt is requested after terminal completion

- **WHEN** 原业务完成终态已经持久化后收到中断请求
- **THEN** 系统记录 `interrupt.rejected` 及 `already_terminal` 原因，不改变已完成的 stream

#### Scenario: Cancellation fails before the stop fact is committed

- **WHEN** 中断请求已记录但上游停止过程中发生错误或后端崩溃
- **THEN** 系统在恢复后的 snapshot 中保留请求状态、资源停止错误和执行事实，并表达 `stream.failed` 或明确的未确认状态，不能伪装为成功中断

#### Scenario: Crash after interrupt request has no confirmed stop fact

- **WHEN** 原控制入口已持久受理打断，但后端在 Provider/工具停止和中断终态提交之前崩溃
- **THEN** 恢复流程提交或在 snapshot 中表达 `stream.failed(execution_lost, after_interrupt_requested=true, resumable=false)`；只有停止事实已经确认并持久化时才允许使用 `stream.interrupted`

#### Scenario: 停止请求到达时原 Turn 已恢复
- **WHEN** 用户看到的 execution 已结算，而同一 Turn 已通过新 execution 恢复
- **THEN** 针对原 execution 的停止命令只返回原控制结果或目标不再活动，不取消恢复后的执行

### Requirement: [Terminal] Terminal events are emitted only after final business validation

系统 MUST 只在 Turn 的最终业务校验、所有必要的工具事实和最终 checkpoint 都成功完成后发布 `stream.completed`。同次执行的完成、真正中断和失败终态 MUST 互斥且幂等。原 Turn 合法恢复后，已结算 execution 的终态事实保留；原 Turn 用新 execution 的开始事实恢复活动。旧终态只按已提交身份回放，不能关闭恢复后的当前执行。

#### Scenario: Final response is accepted

- **WHEN** AgentLoop 最终校验通过且终态 checkpoint 成功持久化
- **THEN** 系统按顺序关闭当前 block/ModelCall 并发布唯一的 `stream.completed`

#### Scenario: Final validation requires another attempt

- **WHEN** 当前模型结果未通过最终业务校验
- **THEN** 系统发布显式的 retrying/next attempt 状态，不发布 `stream.completed`，并保留前一 attempt 的边界

#### Scenario: Terminal event is retried after a network failure

- **WHEN** 终态已持久化但客户端没有收到 live fanout，随后客户端重连
- **THEN** 服务端通过同代重播、快照或已交接历史返回同一个终态，不生成第二个逻辑完成结果

#### Scenario: A terminal stream closes its SSE subscription

- **WHEN** 原有限消息流读取已交付 `stream.completed`、`stream.interrupted`、`stream.failed` 或表示终态的 snapshot
- **THEN** 只结束该 execution 已收到终态的有限读取。原 WS 连接及其它订阅继续使用；确有恢复时在原 Turn 的位置订阅后继 execution 的流

## RENAMED Requirements

- FROM: `### Requirement: [Runtime] Turn execution control is scoped and composable`
- TO: `### Requirement: [Runtime] Execution control is scoped and composable`
