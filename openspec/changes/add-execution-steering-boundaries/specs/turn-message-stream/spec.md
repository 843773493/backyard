## MODIFIED Requirements

### Requirement: [Runtime] AgentLoop receives ordered control messages separately from cancellation

系统 MUST 为每个活动 execution 提供类型化、按序、可幂等去重的 `AgentControlInbox`，用于接收 interrupt、approval.result、resume 和资源操作结果等重复控制输入。控制输入按精确 `execution_id` 投递，同一 Turn 合法恢复成新 execution 后使用新 inbox。`CancellationSignal` MUST 只表达一次性取消广播；`AgentControlInbox` MUST 不承载 provider raw chunk、AIMessageChunk 或消息流输出事件。所有 provider delta、工具结果、控制命令和取消信号 MUST 由同一个 AgentLoop 协调器按线性化顺序处理。控制命令的 accepted/consumed/rejected 状态属于控制 API/控制日志；只有 interrupt 的用户可见请求/拒绝事实投影为 `interrupt.requested`/`interrupt.rejected`。Inbox 本身 MUST NOT 作为恢复权威；可接受的控制意图必须先提交到其领域的原持久 owner。steer 以 execution-steering 的 Thread 输入引用及首次封存关系为唯一接收／应用事实，持久接收后直接唤醒原执行，由模型边界确认待应用输入。

#### Scenario: Interrupt has one linearized cancellation path

- **WHEN** 用户重复提交同一个 interrupt 命令或多个并发 interrupt 命令
- **THEN** 协调器按命令幂等键和消息流顺序只提交一次 `interrupt.requested`，然后只触发一次 Turn scope cancellation；不得由 inbox 和其它 task cancellation 路径各自重复执行语义打断

#### Scenario: Late controls cannot revive an interrupted stream

- **WHEN** `interrupt.requested` 已提交或 stream 已进入 `interrupting`/terminal，随后到达 steer、resume、approval.result 或业务资源操作结果
- **THEN** 系统返回明确的控制拒绝或清理确认，不能产生新的模型/block/tool 事实，不能重新打开 stream，也不能重新启动已取消的 ToolCall

#### Scenario: Approval is bound to a pending ToolCall

- **WHEN** approval.result 到达 AgentLoop
- **THEN** 只有仍在等待该 approval 的指定 ToolCall 可以消费它；Turn 取消、ToolCall 超时或后端恢复为未知状态后，迟到审批结果必须被拒绝，不得把未知副作用自动重放为成功

#### Scenario: Steer and resume do not rewrite committed deltas

- **WHEN** AgentLoop 在允许控制输入的状态收到 steer 或 resume
- **THEN** 控制只影响后续模型输入、等待状态或恢复策略，不修改同代已经接纳的 block.delta，不覆盖已有 event_seq，也不把历史中间 ModelCall 改写成最终答案

#### Scenario: Host shutdown retains an external cancellation reason

- **WHEN** 应用或工作区关闭导致外层生命周期信号级联到活动 Turn
- **THEN** AgentLoop 释放当前操作并记录外部取消/执行丢失事实，但不伪造用户 `interrupt.requested` 或 `stream.interrupted`

#### Scenario: A crash between control acceptance and consumption is recoverable

- **WHEN** 控制命令已经被接受但 AgentLoop 尚未消费，后端在 inbox 入队、消费或结果提交之间崩溃
- **THEN** 重启流程根据持久化的 command 状态和当前 checkpoint 重新校验该命令；只恢复仍安全且仍适用的等待/控制意图，不能依赖内存 inbox，也不能自动重放可能产生副作用的工具或资源操作；旧 pending steer 按 execution-steering 收敛为 not_applied，不恢复为待消费命令，已 applied 关系保持

#### Scenario: Steer 只结束当前模型调用

- **WHEN** 活动任务 Turn 的执行在模型生成时接受可应用 steer
- **THEN** 仅结束原 model call 及其 draft，保持原 TurnStream 和 execution 活动；不触发 Turn scope cancellation、不发送整轮 interrupted，不由 inbox 或重连重复插入该输入

## ADDED Requirements

### Requirement: Steer 的模型闭合必须在事件与快照中保持局部范围

已开始且尚未闭合的模型调用因 steer 结束时，系统 SHALL 复用 `model.failed(outcome=interrupted, completion_reason=steer, retryable=false)`，以原 model_call_id 闭合本次调用；对应尚未闭合的 block／ToolCall 使用 steer 闭合原因，已正常闭合的实体不重复提交互斥结果；未执行调用继续遵守 incomplete／cancelled 与无 ToolExecution 的原合同。持久 ModelCall outcome 为 interrupted，不修改原 execution／Turn 的终态。Backend snapshot 与客户端事件投影 MUST 保留同一局部闭合事实，不能沿通用 model.failed 分支设置整轮 failure、把 AgentLoop 标为 failed 或关闭整个过程；真实 Provider／存储错误仍走原失败合同，不能为 steer 清除真实错误。

请求准备尚未发布 model.started 时 SHALL 只终止原准备或 ready 调用，不伪造流式模型开始／失败或工具事实；已封存未发送的调用仍按原 owner 收敛 interrupted／dispatch failed 并保留原封存关系。旧调用闭合后 MUST 阻止其后续 delta 及尚未发送的旧请求，不能借原 TurnStream 仍活动而将其记入新 model_call_id；复用原调用身份及闭合事实，不增加独立 fencing 账本。

#### Scenario: 局部失败事件后继续原消息流
- **WHEN** 已 started 的模型调用因 steer 闭合，客户端分别从实时事件和 snapshot 观察
- **THEN** 两条路径均显示旧调用已结束、原 execution／TurnStream 仍活动且没有 steer 造成的整轮 failure，新调用使用新身份，不继承旧思考的活动计时

#### Scenario: 准备阶段抢占没有虚假的上游请求
- **WHEN** steer 在旧准备或已封存未发送阶段取得控制权，旧调用尚未发布 model.started
- **THEN** 旧请求不发送，不补造 model.started／model.failed；已封存记录及 applied 关系保持，未封存候选仍按原顺序等待下一次准备

#### Scenario: 旧调用在闭合后仍有迟到回调
- **WHEN** 新调用已经开始，原传输或事件消费者又交回旧 model_call_id 的 delta
- **THEN** 旧 delta 不进入新调用的正文、工具声明或活动投影，不重新打开旧调用，也不结束原 TurnStream

#### Scenario: 通道来源执行被局部抢占
- **WHEN** 通道来源 Turn 的当前模型调用因 steer 闭合，原 Turn 继续生成
- **THEN** 原来源回复观察继续等待 Turn 终态，不以 model.failed、补充回执或新调用开始提前发送或结清；最终沿原通道合同发送一次该 Turn 的权威结果，不转发补充输入正文

