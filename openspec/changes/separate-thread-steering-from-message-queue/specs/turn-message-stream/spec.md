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

- **WHEN** 同一 execution 内发生模型校验重试、路由回退、正常工具接续或按原 execution 继续恢复
- **THEN** 继续使用同一个 `turn_stream_id`；实际重新调用模型时使用新的 `model_call_id`，同代连续时从原游标续接，展示代失效时沿该流重新取得基线

每个实际开始的对话 execution SHALL 沿既有实时入口发布活动身份、可信开始时间、过程事件与权威终态，并在快照保留同一绑定。查询和事件使用精确工作区目标及 SessionThread scope。前端始终以 `turn_id` 聚合任务并沿 canonical Item 保留此前已提交的过程。仅在原 execution 已结算且原 Turn 合法恢复为新 execution 后，新 execution 才取得自己的流与游标；迟到旧终态仅归旧 execution。计时从 Turn 的首次权威开始边界起算。所有触发类型共用既有 WebSocket。

#### Scenario: 已结算的执行不关闭同一 Turn 的恢复执行

- **WHEN** 可恢复 Turn 已为原执行发布终态，用户随后恢复为新 execution
- **THEN** 当前订阅跟随新 execution 并从其游标开始，原流保持可核验的终态；两个执行的已提交 Item 仍属于同一 Turn，前端保留阅读锚点及原开始时间

#### Scenario: Goal 首次实际开始
- **WHEN** 同一 Thread 上的独立 Goal Turn 领取并开始，首个模型 Item 尚未出现
- **THEN** 已有订阅交付实际开始及精确身份，快照与随后的思考、工具、终态继续归入同一 Turn

### Requirement: [Runtime] AgentLoop receives ordered control messages separately from cancellation

系统 MUST 为每个活动 execution 提供类型化、按序、可幂等去重的 `AgentControlInbox`，用于接收 interrupt、approval.result、resume 和资源操作结果等重复控制输入。控制输入按精确 `execution_id` 投递，同一 Turn 合法恢复成新 execution 后使用新 inbox。`CancellationSignal` MUST 只表达一次性取消广播；`AgentControlInbox` MUST 不承载 provider raw chunk、AIMessageChunk 或消息流输出事件。所有 provider delta、工具结果、控制命令和取消信号 MUST 由同一个 AgentLoop 协调器按线性化顺序处理。控制命令的 accepted/consumed/rejected 状态属于控制 API/控制日志；只有 interrupt 的用户可见请求/拒绝事实投影为 `interrupt.requested`/`interrupt.rejected`。Inbox 本身 MUST NOT 作为恢复权威；可接受的控制意图必须先提交到其领域的原持久 owner。Thread 引导由 Thread 输入 owner 接收、观察和采用；它不进入执行控制 inbox。

#### Scenario: Interrupt has one linearized cancellation path

- **WHEN** 用户重复提交同一个 interrupt 命令或多个并发 interrupt 命令
- **THEN** 协调器按命令幂等键和消息流顺序只提交一次 `interrupt.requested`，然后只触发一次 Turn scope cancellation；不得由 inbox 和其它 task cancellation 路径各自重复执行语义打断

#### Scenario: Late controls cannot revive an interrupted stream

- **WHEN** `interrupt.requested` 已提交或 stream 已进入 `interrupting`/terminal，随后到达针对旧执行的 resume、approval.result 或业务资源操作结果
- **THEN** 系统返回明确的控制拒绝或清理确认，不能产生新的模型/block/tool 事实，不能重新打开 stream，也不能重新启动已取消的 ToolCall

#### Scenario: Approval is bound to a pending ToolCall

- **WHEN** approval.result 到达 AgentLoop
- **THEN** 只有仍在等待该 approval 的指定 ToolCall 可以消费它；Turn 取消、ToolCall 超时或后端恢复为未知状态后，迟到审批结果必须被拒绝，不得把未知副作用自动重放为成功

#### Scenario: Resume does not rewrite committed deltas

- **WHEN** AgentLoop 在允许控制输入的状态收到 resume
- **THEN** 控制只影响后续模型输入、等待状态或恢复策略，不修改同代已经接纳的 block.delta，不覆盖已有 event_seq，也不把历史中间 ModelCall 改写成最终答案

#### Scenario: Host shutdown retains an external cancellation reason

- **WHEN** 应用或工作区关闭导致外层生命周期信号级联到活动 Turn
- **THEN** AgentLoop 释放当前操作并记录外部取消/执行丢失事实，但不伪造用户 `interrupt.requested` 或 `stream.interrupted`

#### Scenario: A crash between control acceptance and consumption is recoverable

- **WHEN** 控制命令已经被接受但 AgentLoop 尚未消费，后端在 inbox 入队、消费或结果提交之间崩溃
- **THEN** 重启流程根据持久化的 command 状态和当前 checkpoint 重新校验该命令；只恢复仍安全且仍适用的等待/控制意图，不能依赖内存 inbox，也不能自动重放可能产生副作用的工具或资源操作

## ADDED Requirements

### Requirement: Steer 的模型闭合必须在事件与快照中保持局部范围

显式用户引导结束在途请求时，消息流 SHALL 只闭合该模型调用、打开的 block 和尚未执行的 tool call。闭合使用原 model call 身份。替换请求开始前先完成原调用的局部闭合；Turn 继续运行，后到旧帧不能写入替换调用。

原模型调用按业务合同保留局部闭合事实，展示流用 `model.failed` 表达 `outcome=interrupted`、`completion_reason=steer`，快照保留相同原因。该事件不会形成 Provider 失败、整轮错误或执行打断。

#### Scenario: 引导后旧流仍有迟到回调
- **WHEN** 原模型调用因用户引导闭合，随后接到旧调用的回调
- **THEN** 旧回调不进入替换调用，消息流仍等待当前 Turn 的权威终态
