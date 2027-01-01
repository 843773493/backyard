## MODIFIED Requirements

### Requirement: [Ingestion] A normalized upstream delta is committed before live fanout

系统 MUST 在 raw chunk 与最终聚合之间产生唯一的不可变 `NormalizedModelDelta`，按执行身份和顺序接纳后交给聚合和展示。普通展示的提交点为本流内存接纳，发布 MUST 晚于接纳，不能等待下一片、订阅者或磁盘。普通正文、纯文字思考和工具参数追加片段 MUST NOT 写入逐片事件日志、展示 checkpoint、去重文件、Trace 或其他重播副本。新流不维护磁盘展示快照或稀疏事件日志。完整输出、完整参数与真实结果沿原业务合同保存，展示裁剪不改变聚合或模型输入。

系统 MUST 按语义保留已受理输入、授权、审批、打断、活动、实际操作身份及结果、计量、幂等与终态的原持久保证。显式要求幂等的事件由原 owner 保存必要去重证据，同键异载荷拒绝。结构化推理、拒答、签名与密文按原载荷协议和可见性处理，不能作为普通文本泄露。未知载荷不默认视作可丢片段。展示序号不作为业务提交、重试或恢复凭证。

#### Scenario: Backend task runs without a frontend subscriber

- **WHEN** 后台任务在无订阅时持续输出，随后客户端打开
- **THEN** 仍维护有界内存投影，首读得到可确认历史和当前展示范围，不需要从开头读取事件。已省略部分明确标识

#### Scenario: 普通增量在内存接纳后发布

- **WHEN** 连续接纳 31、32、33 个普通片段，随后发生工具调用、打断、裁剪或终态
- **THEN** 在线正常订阅按原身份和序号收到已接纳片段。各边界的普通增量磁盘写入条数、字节、flush 和 fsync 均为零，关键事实不夹带片段日志。合法业务记录独立计量

#### Scenario: A slow subscriber cannot stop model processing

- **WHEN** 两端同时观察，一端停止读取，展示发送或快照编码受阻
- **THEN** 健康端、业务聚合、已获准的工具与下一次请求不等慢端。慢端失去连续性时独立切换基线，反复超限则明确断开，不堆积补发、占用控制通路或反复请求同一超限内容

#### Scenario: 区分片段接纳失败、展示故障和业务写入失败

- **WHEN** 接纳前失败，或已接纳后展示通道失败
- **THEN** 未接纳片段不得推送。展示失败明确报告并恢复可用投影，不能重做工具或将业务伪报失败。必要业务提交失败时仍禁止宣称相应操作已确认

#### Scenario: Hook failure stops downstream aggregation

- **WHEN** raw chunk 规范化或进入共享顺序前的业务校验失败
- **THEN** provider 不得继续为该 chunk 生成 `AIMessageChunk` 或调用 LangChain 聚合；当前 ModelCall 进入明确的失败/恢复路径，不能由 `on_chat_model_stream` 补发第二份 delta

#### Scenario: Every production provider uses the pre-aggregation hook

- **WHEN** LiteLLM Chat、LiteLLM Responses 或 Anthropic provider 收到 raw chunk
- **THEN** provider 在生成 `AIMessageChunk` 和调用 LangChain callback/聚合前，先将该 chunk 规范化并由同一个消息流 hook 按序接纳；生产 provider 不得把 `on_chat_model_stream` 重新作为实时消息流的回退来源

#### Scenario: A shared cancelable reader stops a pending provider read

- **WHEN** LiteLLM Chat、LiteLLM Responses 或 Anthropic SDK raw stream 正在等待 `anext()`，且该 Turn 的 `CancellationSignal` 被触发
- **THEN** 统一读取器主动取消 pending `anext()` 任务，调用并等待 Provider 的 `aclose()`/`close()`，再等待读取任务真正结束后抛出结构化取消；Provider 不得只依赖 `aclose()` 是否恰好唤醒 `anext()`，也不得为每个 Provider 复制一套取消竞速实现

#### Scenario: Current chunk processing is not cut in half

- **WHEN** raw chunk 已经被读取，规范化、消息流提交或 `AIMessageChunk` 转换期间收到取消
- **THEN** 当前消费任务完成该 chunk 的处理边界，不由读取器调用 `task.cancel()` 打断；按该 delta 与打断受理的先后裁决是否接纳，已接纳的片段交给原 writer 按序结清。不等展示发布才通知上游停止

#### Scenario: Provider cleanup waits for the read task

- **WHEN** Provider 流在读取任务 pending 时收到用户中断、Provider 异常、消费者提前退出或外层 task cancellation
- **THEN** 统一读取器执行幂等 close，并等待读取任务结束后再退出；close 或读取任务异常不能静默吞掉，AgentLoop 获得明确的取消、Provider error 或 execution_lost 事实

#### Scenario: Empty provider chunks do not create phantom deltas

- **WHEN** Provider 发送只包含 usage、finish reason、role 或其它 metadata 的空 chunk
- **THEN** 规范化器只推进 ModelCall/block 的完成状态，不产生空的可见 `block.delta`、新的 block 或新的 tool call

#### Scenario: Missing reasoning item IDs remain stable

- **WHEN** `reasoning_items` 的 Provider chunk 没有稳定 item ID，但后续 chunk 继续更新同一 reasoning item
- **THEN** 规范化器在该 ModelCall 内生成并复用稳定的本地 item key，不能每个 chunk 创建一个新的 item 或丢失已有 patch

#### Scenario: 载荷分类与幂等不依赖展示窗口

- **WHEN** 混合多字节文本、转义、思考、参数片段、结构化内容和同身份重复提交，在重播淘汰、重启后再次提交同一业务操作
- **THEN** 按原身份核实受保护的操作，只产生一次业务效果。片段丢失不能视为未执行，不完整参数不得启动工具。无权限端不能取得受保护载荷

### Requirement: [Runtime] AgentLoop receives ordered control messages separately from cancellation

系统 MUST 为每个活动 execution 提供类型化、按序、可幂等去重的 `AgentControlInbox`，用于接收 interrupt、approval.result、resume 和资源操作结果等重复控制输入。用户打断沿 [Thread 控制合同](../../../../specs/session-turn-history/spec.md) 在受理时绑定目标。绑定后的内部控制输入按精确 `execution_id` 和运行代次投递，同一 Turn 合法恢复成新 execution 后使用新 inbox。`CancellationSignal` MUST 只表达一次性取消广播；`AgentControlInbox` MUST 不承载 provider raw chunk、AIMessageChunk 或消息流输出事件。所有 provider delta、工具结果、控制命令和取消信号 MUST 由同一个 AgentLoop 协调器按线性化顺序处理。控制命令的 accepted/consumed/rejected 状态属于控制 API/控制日志；只有 interrupt 的用户可见请求/拒绝事实投影为 `interrupt.requested`/`interrupt.rejected`。Inbox 本身 MUST NOT 作为恢复权威；可接受的控制意图必须先提交到其领域的原持久 owner。Thread 引导由 Thread 输入 owner 接收、观察和采用；它不进入执行控制 inbox。

#### Scenario: Interrupt has one linearized cancellation path

- **WHEN** 用户重复提交同一个 interrupt 命令或多个并发 interrupt 命令
- **THEN** 协调器按原操作及执行绑定只接受一次有效打断。原控制决定持久提交后立即对该执行广播一次取消。`interrupt.requested` 沿同一身份按序投影一次，重复命令不重复取消。不得等待消息流写入或由 inbox 与任务清理路径分别执行打断

#### Scenario: Late controls cannot revive an interrupted stream

- **WHEN** 原控制已受理打断或流已进入中断中或终态，随后收到旧执行的 resume、approval.result 或业务资源操作结果，打断展示事件可能尚未发布
- **THEN** 拒绝失效控制，禁止恢复旧流或新增派发。已发出的工具和资源操作仍按原执行、代次与操作身份核对真实结果，不能丢弃结算证据、覆盖后继执行或重启已取消的调用

#### Scenario: Approval is bound to a pending ToolCall

- **WHEN** 用户显式配置的 LangChain 审批产生 `approval.result` 并到达 AgentLoop
- **THEN** 只有仍在等待该 approval 的指定 ToolCall 可以消费它；Turn 取消、ToolCall 超时或后端恢复为未知状态后，迟到审批结果必须被拒绝，不得把未知副作用自动重放为成功

#### Scenario: Resume does not rewrite committed deltas

- **WHEN** AgentLoop 在允许控制输入的状态收到 resume
- **THEN** 控制只影响后续模型输入、等待状态或恢复策略，不修改已经接纳的 block.delta，不覆盖已有 event_seq，也不把历史中间 ModelCall 改写成最终答案

#### Scenario: Host shutdown retains an external cancellation reason

- **WHEN** 应用或工作区关闭导致外层生命周期信号级联到活动 Turn
- **THEN** AgentLoop 释放当前操作并记录外部取消/执行丢失事实，但不伪造用户 `interrupt.requested` 或 `stream.interrupted`

#### Scenario: A crash between control acceptance and consumption is recoverable

- **WHEN** 控制命令已经被接受但 AgentLoop 尚未消费，后端在 inbox 入队、消费或结果提交之间崩溃
- **THEN** 重启流程根据持久化的 command 状态和可信 checkpoint 重新校验该命令；只恢复仍安全且仍适用的等待/控制意图，不能依赖内存 inbox，也不能自动重放可能产生副作用的工具或资源操作

### Requirement: [Runtime] Interrupt request and interruption fact are distinct

系统 MUST 沿原控制 owner 持久受理打断，以幂等的 `interrupt.requested` 展示该决定，以 `stream.interrupted` 表达已确认的停止。控制提交与执行内的输入、派发和终态裁决保持同一顺序。控制成功后先禁止新派发并立即向绑定的 scope 发送取消信号，取消当前操作并释放 operation lease。消息流按相同顺序投影，按原业务提交要求确认事实再发布对应状态。控制受理与取消广播不得等待展示队列容量、展示锁或事件同步。`stream.interrupted` 不得被解释为工具结果成功、持久资源已销毁或副作用已回滚。

#### Scenario: Interrupt is requested while the stream is active

- **WHEN** 用户对运行中的 Turn 发起中断
- **THEN** 原控制受理后即阻止后续新 block/tool delta 并触发取消。展示按序提交 `interrupt.requested` 和已有 partial block/tool_call 的闭合事件，等待 Provider/工具确认停止并在 AgentLoop 停止事实确认后发布 `stream.interrupted`；未确认的工具结果仍以 `tool.completed(status=completed, outcome=outcome_unknown)` 或恢复等价事实标记，无法确认停止时改为 `stream.failed(execution_lost, after_interrupt_requested=true)`

#### Scenario: A delta races with an interrupt

- **WHEN** 一个 delta 与中断请求同时到达
- **THEN** 以执行内接纳顺序为准。先接纳的 delta 可稍后发布，`event_seq` 仍排在打断事件之前。受理后迟到的 delta 即使先抵达 writer 也不能生效。只允许原操作收尾，不得把取消广播提前投影到前序片段之前

#### Scenario: Interrupt is requested after terminal completion

- **WHEN** 原执行的完成已先提交，随后收到已绑定该执行的中断命令，即使完成事件尚未发布
- **THEN** 系统记录 `interrupt.rejected` 及 `already_terminal` 原因，不改变已完成的 stream

#### Scenario: Cancellation fails before the stop fact is committed

- **WHEN** 中断请求已记录但上游停止过程中发生错误或后端崩溃
- **THEN** 系统在恢复后的 snapshot 中保留请求状态、资源停止错误和执行事实，并表达 `stream.failed` 或明确的未确认状态，不能伪装为成功中断

#### Scenario: Crash after interrupt request has no confirmed stop fact

- **WHEN** 打断已由原控制 owner 持久受理，但后端在 Provider/工具停止和中断终态提交之前崩溃，包括尚未发布 `interrupt.requested` 的情况
- **THEN** 按原操作及执行身份核实并补齐缺失的请求投影或等价快照，恢复流程提交或在 snapshot 中表达 `stream.failed(execution_lost, after_interrupt_requested=true, resumable=false)`；只有停止事实已经确认并持久化时才允许使用 `stream.interrupted`

#### Scenario: 控制提交后展示发布失败

- **WHEN** 控制已受理，取消触发时消息流队列满、展示发布失败、用户断连或打断提示尚未追加
- **THEN** 原执行停止推进，控制回执可沿原入口核对。按原控制记录判定 `CancelledError` 的原因。只有原执行没有已受理的用户打断时，才适用非用户取消的展示规则。消息流暂缺请求事件不足以判定取消原因。未接纳的展示不得推送，重连或重启后按同一控制身份恢复缺失投影，保留已提交顺序和终态
- **AND** 控制提交失败或成败未知时不得仅凭目标绑定、inbox 或展示状态宣称受理。按原身份对账，保留真实停止错误，禁止把结果未知的操作再次执行

#### Scenario: 首次受理与已绑定信号跨越不同执行
- **WHEN** 用户在 A 时点击 Thread 打断，请求首次受理时已是 B，即使 B 是同一 Turn 的恢复执行
- **THEN** 在与领取互斥的边界先按操作身份查重，再绑定当时可打断的 B。点击时的 A 和推理步骤序号都不是前置条件。首次受理时空闲则记录无活动结果
- **AND** C 开始后收到已绑定信号或同一操作的重试，只核对原绑定或原空闲结果，不影响 C。Thread 暂停沿原入口关闭后续领取，只有动作明确包含打断时才对绑定的执行发停止信号

### Requirement: [Recovery] Stream state is recoverable across arbitrary crash boundaries

恢复 MUST 以原执行已提交的业务、控制、终态与可恢复检查点为准。仅 Backend 进程退出也可能丢失任意数量已展示但没有持久业务依据的片段。恢复 MUST 明确失效的展示范围，禁止从客户端缓存、旧游标或缺失的展示文件推测执行结果。已确认的业务事实在展示前后崩溃均按原身份恢复。

#### Scenario: 普通片段没有可恢复的业务依据

- **WHEN** 片段尚未接纳、已接纳未发布或已显示但尚无业务提交时强退
- **THEN** 只恢复可核实的内容和操作状态，不伪造缺失片段、调用或停止结果。不能以 32 条的重播上限承诺崩溃损失范围

#### Scenario: 业务已提交但尚未发布展示

- **WHEN** 业务终态、打断或审批已确认，展示之前进程退出
- **THEN** 原身份、控制决定、结果和失败原因由原 owner 补齐。再次重启不重复执行、通知或生成新的业务身份

#### Scenario: Running state has no safe continuation proof

- **WHEN** 原恢复入口发现未结算执行且无已确认终态，但没有足够检查点证明模型或工具可以安全续接
- **THEN** 系统发布或在 snapshot 中表达 `stream.failed`，failure code 为 `execution_lost`，并将 `resumable` 设为 false

#### Scenario: Recovery does not silently replay side effects

- **WHEN** 崩溃发生在模型请求或工具执行边界
- **THEN** 系统恢复已知的 attempt 和工具事实，但默认不自动重放模型调用或可能有副作用的工具调用

#### Scenario: The interrupt gate rejects late model deltas

- **WHEN** 原控制 owner 已受理打断，展示事件可能仍未发布，而 provider 随后才到达新的模型 delta 或 `stream.completed`
- **THEN** writer 拒绝新的 block/tool/model 产生事件和完成事件；已开始的 block/tool 只允许提交收尾事实，最终只能进入 `stream.interrupted` 或 `stream.failed`

#### Scenario: Repeated interrupt does not replace the first request

- **WHEN** 原控制已受理打断，用户以不同操作身份再次请求中断同一执行
- **THEN** 系统返回 `interrupt.rejected(reason=already_interrupting)`，保留第一次的 `interrupt_request_id` 和请求状态。相同操作身份的重试只重取原结果，不产生新的拒绝事件

#### Scenario: 格式与过程文件完整性

- **WHEN** 同时读取登记为内存展示的新流、受支持的旧过程、未知来源和已过期的流
- **THEN** 新流不要求过程文件。旧格式依登记校验原有日志、快照、去重和裁剪范围，只有可证实的未完成末条允许原规则修复。已结束的损坏记录、意外缺失、归属冲突和快照超前均报告错误。未知来源保留原件，不能猜成新流或已过期

### Requirement: [Protocol] Message stream events have stable ordering and scope

系统 MUST 为任务 Turn 的每次实际 execution 建立有明确归属的消息流。每个业务事件包含 `session_id`、`thread_id`、`turn_id`、`execution_id`、可选的 `job_id`、`turn_stream_id`、`event_id` 和单调递增的 `event_seq`。事件类型至少覆盖 `stream.opened`、`stream.snapshot`、`model.*`、`block.*`、`tool_call.*`、`tool.*`、`activity.*`、`interrupt.requested`、`interrupt.rejected`、`stream.completed`、`stream.interrupted` 和 `stream.failed`。`stream.snapshot` 的 `event_seq` 表示该流的投影高水位，可以重复发送同一个序号。`turn_stream_id` 是 execution 对应消息流的重连身份，客户端只在可证明连续的同一流和同一展示代内比较 `event_seq`。

#### Scenario: A stream starts with a stable identity

- **WHEN** 一个 Turn 开始产生响应
- **THEN** 系统先创建可重连的 `turn_stream_id`，并发布带 `event_seq` 的 `stream.opened`，后续事件都引用同一消息流标识

#### Scenario: Duplicate events do not change the projection

- **WHEN** 同一流同一展示代内的普通增量在重连时重复或乱序到达
- **THEN** 只推进连续应用的水位，忽略已覆盖的重复增量，缺口按有界重播或基线恢复。不得维护全流事件 ID 集合。权威快照单独校验，即使与已应用增量同序号也不能直接丢弃。业务终态通知仍依原业务身份去重

#### Scenario: Events from another stream cannot be applied

- **WHEN** 客户端收到 `turn_stream_id` 不属于当前消息流的事件
- **THEN** 客户端拒绝应用该事件，并显式记录协议关联错误

#### Scenario: 同一执行内的重试与正常续跑共用原流

- **WHEN** 同一 execution 内发生模型校验重试、路由回退、正常工具接续或按原 execution 继续恢复
- **THEN** 继续使用同一个 `turn_stream_id`；实际重新调用模型时使用新的 `model_call_id`，同代连续时从原游标续接，展示内存丢失则先废弃该代续点，用同一流的新基线重置。旧代事件不得命中新代，即使流 ID 和序号相同

每个实际开始的对话 execution SHALL 沿既有实时入口发布活动身份、可信开始时间、过程事件与权威终态，并在快照保留同一绑定。查询和事件使用精确工作区目标及 SessionThread scope。前端始终以 `turn_id` 聚合任务并沿 canonical Item 保留此前已提交的过程。仅在原 execution 已结算且原 Turn 合法恢复为新 execution 后，新 execution 才取得自己的流与游标；迟到旧终态仅归旧 execution。计时从 Turn 的首次权威开始边界起算。所有触发类型共用既有 WebSocket。

#### Scenario: 已结算的执行不关闭同一 Turn 的恢复执行

- **WHEN** 可恢复 Turn 已为原执行发布终态，用户随后恢复为新 execution
- **THEN** 当前订阅跟随新 execution 并从其游标开始，原流保持可核验的终态；两个执行的已提交 Item 仍属于同一 Turn，前端保留阅读锚点及原开始时间

#### Scenario: Goal 首次实际开始
- **WHEN** 同一 Thread 上的独立 Goal Turn 领取并开始，首个模型 Item 尚未出现
- **THEN** 已有订阅交付实际开始及精确身份，快照与随后的思考、工具、终态继续归入同一 Turn

### Requirement: [Recovery] Snapshots preserve entity lifecycle ordering

系统 MUST 在 `stream.snapshot` 的 `model_calls[]`、`blocks[]`、`tool_calls[]`、`tool_executions[]` 和 `activities[]` 投影中保留当前快照展示范围内每个实体的 `started_seq` 与 `last_event_seq`，实体闭合后 MUST 保留 `completed_seq`。这些序号 MUST 来自同一 `turn_stream_id` 的同一展示代内已接纳的 `event_seq`；可选的 `started_at`、`updated_at`、`completed_at` 只用于展示，不能作为权威排序依据。数组顺序、`updated_at` 或 snapshot 传输时间不得被客户端当作跨实体事件顺序。

#### Scenario: Snapshot exposes lifecycle boundaries

- **WHEN** 一个仍在活动快照范围内的 ModelCall、MessageBlock、ToolExecution 或 Activity 已经产生至少一个生命周期事件，服务端生成 snapshot
- **THEN** 对应实体包含 `started_seq`、`last_event_seq`，如果已经闭合则包含 `completed_seq`；这些序号均不大于 snapshot 的 `snapshot_seq`

#### Scenario: Consecutive compactions remain separate in one snapshot

- **WHEN** 同一个 Turn 内先后发生两次 `context.compaction`，且两次 Activity 使用不同的 `activity_id`
- **THEN** snapshot 的 `activities[]` 在二者都在展示范围内时同时包含两个 Activity，并分别保留各自的 `started_seq`、`last_event_seq` 和完成状态；后一个 Activity 不得覆盖或合并前一个 Activity

#### Scenario: Compaction does not create a new TurnStream

- **WHEN** AgentLoop 在同一个用户 Turn 的两个 ModelCall 之间自动执行上下文压缩
- **THEN** 压缩以该 TurnStream 内的 `context.compaction` Activity 表示；`turn_id` 与 `turn_stream_id` 保持不变，压缩后的真实 Provider 请求使用新的 `model_call_id`，不得因为上下文内容发生变化而创建新的 Turn、Job 或消息流

#### Scenario: Snapshot taken during the second compaction preserves the first result

- **WHEN** 第一次上下文压缩已完成，第二次上下文压缩已启动但尚未完成，服务端在第二次压缩期间生成 snapshot
- **THEN** 第一个 Activity 尚未交接时保留 `status=completed` 及其生命周期顺序，已交接时沿原历史定位读取。第二个 Activity 保持 `status=running|waiting|stopping`，`active_state.activity_id` 指向第二个 Activity

#### Scenario: A compacted snapshot does not invent omitted update events

- **WHEN** 客户端请求的 replay 游标早于事件保留范围，只能获得包含多个 Activity 的 snapshot
- **THEN** 客户端依据实体生命周期序号恢复已知的先后和当前状态；snapshot 不伪造已经被压缩掉的 `activity.updated` 或 `block.delta`，只可补读仍在连续窗口内的中间更新，超窗明确不可用

#### Scenario: Entity arrays are not the global timeline

- **WHEN** snapshot 中的 `activities[]`、`model_calls[]` 和 `blocks[]` 以各自的投影顺序返回
- **THEN** 客户端不得以数组位置或墙上时间推断 ModelCall、压缩 Activity 和后续 Block 的跨实体顺序；需要严格顺序时使用生命周期序号，完整事件顺序使用同一 TurnStream 的 `event_seq`

### Requirement: [Model/Tool] Partial blocks and tool calls have explicit interruption closure

系统在进程仍可提交时 MUST 为每个已创建但未正常结束的 `MessageBlock` 提交 `block.completed`，并携带 `completion_reason` 与 `partial`；进程直接崩溃时，恢复流程 MUST 对有业务依据的实体在 snapshot 中补出等价闭合事实。仅存在于失效投影的实体随基线一起撤下，禁止伪造实体、正文或参数。系统 MUST 为已创建但未完成的 `tool_call` 提交独立的 `tool_call.completed` 或对有业务依据的调用在恢复 snapshot 中补出等价事实；不能只停止后续 delta 或让客户端从一个长期 running 的投影猜测它是否被中断。

#### Scenario: A reasoning or text block is interrupted

- **WHEN** reasoning 或 text block 已提交至少一个 delta，随后 `interrupt.requested` 被线性化
- **THEN** 系统拒绝新的 block.delta，并提交 `block.completed(completion_reason=user_interrupt, partial=true)`；可用内容保留为部分结果，不得标记为正常上游完成

#### Scenario: A partial tool call is interrupted before execution

- **WHEN** tool call 的名称或参数仍在分片接收，尚未产生 `tool.started`，随后用户中断 Turn
- **THEN** 系统提交 `tool_call.completed(status=incomplete, completion_reason=user_interrupt, arguments_complete=false)`，不产生 `tool.started`，前端将其显示为已中断的未完成调用而不是运行中工具

#### Scenario: A complete tool call is cancelled before execution

- **WHEN** tool call 参数已经完整，但 AgentLoop 尚未启动工具执行，随后用户中断 Turn
- **THEN** 系统提交 `tool_call.completed(status=cancelled, completion_reason=user_interrupt)`，不启动工具，也不把它显示为工具成功或未知执行结果

#### Scenario: Provider content carrier changes during a model call

- **WHEN** Provider 从 reasoning carrier 切换到 text 或其它 content carrier
- **THEN** 规范化器先闭合前一个 block，再创建新的 content block；空 metadata/usage/finish chunk 不产生空的可见 block.delta

#### Scenario: Provider switches from content to tool calls

- **WHEN** Provider 从 reasoning/text content carrier 切换到 `tool_calls[]`
- **THEN** 规范化器先闭合当前 content block，再开始 `tool_call.delta` 生命周期；tool call 不被伪装成 MessageBlock

### Requirement: [Tool] Tool calls and tool executions have separate facts

系统 MUST 区分模型声明的 `tool_calls[]`、工具开始执行和工具结果，并为工具执行表达生命周期 `status=completed|failed` 与结果 `outcome=success|outcome_unknown`。`tool.started` 已提交而结果无法确认时，系统 MUST 在进程仍可提交时发布 `tool.completed(status=completed, outcome=outcome_unknown)`；如果进程直接崩溃，恢复流程 MUST 补出等价的权威事实。工具执行结果未知时，系统 MUST 保留该事实且默认不得自动重放工具。

#### Scenario: Tool call is separate from tool result

- **WHEN** 模型声明一个工具调用并且后端开始执行该工具
- **THEN** 消息流分别表达工具调用生命周期和 `tool.started`，工具返回后再表达 `tool.completed`

#### Scenario: Crash after tool start

- **WHEN** 后端已持久化工具开始执行但在工具结果持久化前崩溃
- **THEN** 先沿原操作核实结果。无法确认时由恢复基线或已接管的历史表达 `status=completed, outcome=outcome_unknown`，禁止自动重做可能产生副作用的操作

#### Scenario: Interrupt does not hide an unknown tool result

- **WHEN** 用户在工具执行期间请求中断且工具结果无法确认
- **THEN** 活动快照或接管该项的历史与原执行结算保留 `status=completed, outcome=outcome_unknown`，不能仅以 `stream.interrupted` 覆盖工具事实

#### Scenario: Live interruption publishes an unknown tool result

- **WHEN** `tool.started` 已提交，取消 hook 已停止当前操作，但工具没有返回可验证结果且后端仍可写入事件
- **THEN** 系统先提交 `tool.completed(status=completed, outcome=outcome_unknown)`；Provider 和工具确认停止时提交 `stream.interrupted`，停止过程有错误或无法确认时提交 `stream.failed(execution_lost, after_interrupt_requested=true)`，在线前端无需等待 snapshot 就能停止显示该工具为 running

#### Scenario: Reconnecting preserves tool call arguments

- **WHEN** 客户端通过 snapshot 恢复一个已经声明工具调用、但尚未完成工具执行的消息流
- **THEN** 未启动时仅恢复声明。已启动时按同一模型请求、调用与执行身份恢复关联，声明已交接时允许使用其可读历史定位和最小运行信息。参数按展示预算提供预览或省略提示，执行端只使用原业务链的完整参数

#### Scenario: Tool call fragments retain one provider identity

- **WHEN** provider 在多个 delta 中逐步发送同一个工具调用，后续 delta 缺少名称或只包含部分参数
- **THEN** 所有 `tool_call` 事件使用同一个 `tool_call_id`，规范化状态保留已经收到的非空工具名并合并参数；关联的 `tool.started` 和 `tool.completed` 使用独立的 `tool_execution_id`，但继续引用该 `tool_call_id`

#### Scenario: Custom tool entry and target tool remain distinguishable

- **WHEN** 模型通过 `invoke_extension_tool` 入口请求一个目标工具
- **THEN** 原调用保留入口与参数，执行可展示解析后的目标工具名称。前端沿原精确关联读取获准展示的参数或定位，不能因执行 run ID 不同而显示空参数，也不按入口名硬编码配对

### Requirement: [Model] Model calls and retries are explicit

系统 MUST 为每一次真实的上游模型请求分配独立的 `model_call_id` 和 attempt 序号，并通过模型生命周期事件表达开始、完成、失败和重试。首个语义 delta 已提交后，系统 MUST NOT 将同一个 ModelCall 静默重试为另一个请求。

#### Scenario: A model call emits lifecycle boundaries

- **WHEN** 一次上游模型请求开始、返回、失败或触发业务重试
- **THEN** 消息流分别表达 `model.started`、`model.completed`、`model.failed` 或 `model.retrying`，并携带对应的 ModelCall 标识和结果

#### Scenario: User interruption closes the current model attempt

- **WHEN** 原控制 owner 已持久受理打断，Provider stream 被关闭且当前 ModelCall 尚未正常完成
- **THEN** 系统提交 `model.failed(outcome=user_interrupt, retryable=false)`；它不表示完整模型结果，也不得触发同一 ModelCall 的静默重试

#### Scenario: Validation retry does not masquerade as completion

- **WHEN** ModelCall 已产生文本但 Turn 的业务校验发现必须重新请求模型
- **THEN** 该文本被标记为中间或已取代结果，系统在最终校验通过前不得发布 `stream.completed`

#### Scenario: A completed model call is not emitted twice before retry

- **WHEN** 当前 ModelCall 已发布 `model.completed(outcome=validation_failed)`，随后 AgentLoop 进入下一 attempt
- **THEN** 系统不重复发布该 ModelCall 的 `model.completed`，而是保留原 attempt 并发布 `model.retrying` 与新的 `model.started`

#### Scenario: Crash occurs before retry decision

- **WHEN** 后端在 ModelCall 完成与下一次重试决策之间崩溃
- **THEN** 先核对原执行已提交的终态。无终态时，仅当原检查点和执行 owner 确认可以继续时才展示对应的校验或重试状态。没有恢复依据时沿原规则报告 `execution_lost`，未决副作用按原身份对账。不得从前驱、残留文本或步骤号补发请求、推断重试或宣告完成

### Requirement: [Recovery] Reconnection uses cursor replay and authoritative snapshots

系统 MUST 支持客户端携带 `after_seq` 重连。精确流订阅在能够证明同代且能补齐游标之后的事件时 MUST 按序补发。Thread 常驻正文观察按跨端状态同步约定选择快照或短窗口重放。活动流无法保证完整事件区间时 MUST 返回可独立应用的有界 snapshot，并从 snapshot 序号之后继续发送新事件。客户端应用 snapshot 时 MUST 替换该消息流的完整 live projection。

精确事件分页只返回真实保留的连续范围，缺口沿原裁剪语义报告，不以快照冒充事件。精确事件读取的旧代续点显式报告失效，同代游标超前保留 `message_stream_cursor_ahead`，不得比较不同代的数字。先核验权限与归属，未知流返回 `404 stream_not_found`，已登记过期返回 `410 message_stream_expired`，未过期且已交接的内存流由可核实的业务投影恢复状态，不伪造重播。Thread 观察可按历史版本接管，不循环请求过期过程。

页面常驻正文观察 MUST 复用 `/api/gateway/realtime` WebSocket，内部订阅沿原 NDJSON，有限读取沿原 HTTP 入口。JSON 边界的 `event_seq` 与 `snapshot_seq` MUST 是可无损比较的非负整数，禁止直接交付 Protobuf JSON 默认的 int64 字符串。

`stream.snapshot` MUST 是该 `snapshot_seq` 对应的有界、自足展示投影，明确已交接历史定位、展示缺口和可用尾部，至少包含 blocks、tool_calls、tool_executions、activities、current ModelCall/attempt、AgentLoop、active_state、interrupt、resource_refs、failure、recovery 和 resumable 状态；它 MUST 能按可核实的业务事实及本代有效范围独立恢复 partial block、incomplete/cancelled tool call、`outcome_unknown` ToolExecution、通用 Activity 和用户中断的 ModelCall，不得要求客户端保留此前 live event 才能解释当前状态。核心模型/工具状态的 `active_state.kind/phase` MUST 明确表示 model output 的 reasoning/text、tool_call、tool_execution、interrupting 或 terminal 阶段，并携带对应实体 ID；非核心耗时路径 MUST 使用 `active_state.kind=activity`，携带 `activity_id`、`activity_kind`、通用状态和可选 detail 引用，不得为每个扩展路径新增顶层 phase。`stream.snapshot` 是由当前展示投影和可确认业务事实生成的协议控制帧，不是新的业务事实；其 envelope `event_seq` MUST 等于 `snapshot_seq`，不额外推进消息流序号。前端不得只按 `event_id` 去重相同序号的 snapshot。

#### Scenario: Reconnect with an available event range

- **WHEN** 客户端携带最后确认的 `after_seq` 重连精确流订阅，且服务端确认同代并完整保留该游标之后的事件
- **THEN** 服务端按 event_seq 连续补发缺失事件，客户端恢复后继续接收实时事件

#### Scenario: Reconnect after the event range is compacted

- **WHEN** 客户端请求的游标早于服务端可 replay 的最小序号
- **THEN** 服务端先返回包含 blocks、ModelCall、ToolExecution、AgentLoop、关联 resource_refs 和 interrupt 状态的 snapshot，再发送 snapshot_seq 之后的事件；resource_refs 只描述关联资源和操作/lease 状态，资源详情仍由 ResourceManager 提供

#### Scenario: Snapshot replaces stale disconnected content

- **WHEN** 客户端断线期间本地展示了尚未确认的 delta，随后收到权威 snapshot
- **THEN** 客户端以 snapshot 替换旧 projection，并保留连接状态和协议错误提示，不把临时内容误当作最终结果

#### Scenario: Snapshot contains complete interruption projection

- **WHEN** 客户端通过 `stream.snapshot` 恢复一个在 reasoning/text/tool_call/ToolExecution 或通用 Activity 任意阶段被中断的 Turn
- **THEN** snapshot 按可确认的实体提供 partial blocks、incomplete/cancelled tool calls、`outcome_unknown` ToolExecution、Activity 的通用终态、ModelCall 的用户中断结果、interrupt 请求状态和 failure/recovery 状态；前端不依赖之前收到的 live delta 才能正确展示

#### Scenario: Snapshot identifies the reasoning phase

- **WHEN** snapshot 截取时当前 ModelCall 正在输出 reasoning carrier
- **THEN** `active_state.kind=model_output`、`active_state.phase=reasoning`，并携带当前 `block_id`、`carrier_type` 和 block 状态；已完成 block 在保留范围内可见，超限后提供已交接定位或省略提示

#### Scenario: Snapshot identifies the text phase

- **WHEN** snapshot 截取时当前 ModelCall 正在输出 text carrier
- **THEN** `active_state.kind=model_output`、`active_state.phase=text`，并携带当前 text block 的 `block_id`；前端不会把此前的 reasoning block 误显示为仍在生成

#### Scenario: Snapshot identifies the tool-call phase

- **WHEN** snapshot 截取时模型正在累积 tool call 名称或参数，且工具尚未启动
- **THEN** `active_state.kind=tool_call`、`active_state.phase=accumulating`，并携带 `tool_call_id`；`tool_calls[]` 返回可展示的有界参数片段、是否省略和 `arguments_complete`，`tool_executions[]` 不创建运行中的工具

#### Scenario: Snapshot identifies the tool-execution phase

- **WHEN** snapshot 截取时 `tool.started` 已提交且工具仍在执行
- **THEN** `active_state.kind=tool_execution`、`active_state.phase=running`，并携带 `tool_execution_id`、关联 lease 和执行状态；如果结果不可确认，active state 和 `tool_executions[]` 都必须显示 `status=completed, outcome=outcome_unknown`

#### Scenario: Snapshot identifies interruption or terminal phase

- **WHEN** snapshot 截取时 Turn 正在停止或已经进入终态
- **THEN** `active_state.kind` 分别为 `interrupting` 或 `terminal`，并携带 `last_kind`、可选 `last_phase`、中断/终态原因和对应实体状态；前端不通过数组扫描猜测当前阶段

#### Scenario: Snapshot sequence is the applied high-water mark

- **WHEN** 服务端发送 `stream.snapshot`
- **THEN** envelope 的 `event_seq` 等于 payload 的 `snapshot_seq`，snapshot 不额外消耗 event_seq；客户端应用后将游标推进到 snapshot_seq，后续只接受大于该序号的事件

#### Scenario: Reconnect registers before snapshot replay

- **WHEN** 客户端断线后携带 `after_seq` 重新连接
- **THEN** 服务端先建立该 `turn_stream_id` 的订阅，再读取 replay/snapshot；读取期间产生的事件不会落在订阅和 snapshot 之间的竞态窗口中

#### Scenario: Concurrent live events do not get lost around a snapshot

- **WHEN** snapshot 与 event_seq 大于或小于 snapshot_seq 的 live event 交错到达，或先收到 `snapshot_seq+2` 而尚未收到 `snapshot_seq+1`
- **THEN** 客户端在接收预算内暂存无法连续应用的事件，超限立即作废缺口后队列并重建基线，snapshot 完整替换 projection 后丢弃或去重不大于 snapshot_seq 的事件，并按序应用大于 snapshot_seq 的事件；存在中间缺口时继续 replay 或重新请求 snapshot，不产生伪缺口或重复 block

#### Scenario: 单流终态保留 Thread 观察

- **WHEN** `stream.snapshot` 的 `stream_status` 是 completed、interrupted 或 failed
- **THEN** 终态只结束该流的有限读取。Thread 观察继续接收历史接管、合法终态修正和后继执行，不按单流终态取消观察或重新订阅

#### Scenario: Snapshot envelope fields remain outside the payload

- **WHEN** 服务端把包含 session、Turn 和 stream 定位字段的内部展示投影 编码为 `stream.snapshot`
- **THEN** 定位字段保留在事件信封中，`StreamSnapshot` payload 不重复承载未知的信封字段，JSON/Protobuf 两种边界都可以严格解码

### Requirement: [Frontend] Frontend displays protocol state without becoming its authority

Web 客户端 MUST 以消息流事件更新展示镜像，但不得仅凭本地 React 状态宣布 Turn 成功。前端 MUST 展示 reasoning、文本、工具、中断、失败和重连状态，并在后端状态变化后以完整对象替换对应展示镜像。

#### Scenario: Reasoning and text are rendered independently

- **WHEN** 客户端收到不同 carrier type 的 block.delta
- **THEN** 展示层按 Thinking、Redacted Thinking、文本或工具归类，并保留 block 顺序，不因渲染批处理丢失 delta

#### Scenario: Frontend phase indicators use active_state

- **WHEN** 客户端通过 live event 或 snapshot 更新消息流
- **THEN** 阶段指示器读取 `active_state.kind`、可选的 `active_state.phase`、Activity 通用状态和关联实体 ID；不通过最后一个 block、工具或 Activity 数组推断当前状态，阶段切换后旧实体仍保留在时间线中

#### Scenario: Connection loss is visible but not terminal

- **WHEN** 正文观察断开而 Turn 仍未收到权威终态
- **THEN** 前端标记连接异常并在当前视图预算内保留标为未确认的临时展示，但不把连接断开显示为完成或成功中断

#### Scenario: Backend failure is resolved after reconnect

- **WHEN** 后端重启后前端重新连接
- **THEN** 前端沿当前活动基线或已接管的历史与控制结果显示可验证的恢复状态、终态或 `execution_lost`，未确认的操作标为 `outcome_unknown`。没有活动流时不等待旧流快照

#### Scenario: Tool markup is not treated as a workspace file reference

- **WHEN** 未知工具的中间消息包含 XML/function 标记、未知链接或其它不符合工作区路径形态的内容
- **THEN** 前端按普通消息内容展示，不触发工作区文件读取请求；文件引用组件仍必须在最终解析边界再次校验目标，不能仅依赖 Markdown 文本预处理

#### Scenario: Unknown tool outcome remains visible in live and snapshot paths

- **WHEN** `tool.started` 已提交而 `tool.completed` 尚未提交，随后收到 `stream.failed`、`stream.interrupted` 或恢复 snapshot
- **THEN** 前端展示 `outcome_unknown`，不得将该工具显示为成功，也不得把它静默从时间线移除

#### Scenario: Interrupted partial tool call is not shown as running

- **WHEN** 前端收到 `tool_call.completed(status=incomplete|cancelled)`，且该调用从未收到 `tool.started`
- **THEN** 前端展示未完成/已取消的模型工具调用，不创建运行中的 ToolExecution，也不等待一个永远不会到达的 `tool.completed`

#### Scenario: Failed history does not keep an unresolved tool running

- **WHEN** 用户刷新后打开一个已经失败/中断的历史 Turn，历史 response parts 只有 `tool_call` 而没有对应 `tool_result`
- **THEN** 先核对原执行状态及结果覆盖。已取消或未完整且未执行的调用只显示声明状态。确认执行已开始且无法核实结果时才显示 `outcome_unknown`。分页、隐藏、未加载或缺少证据不推断执行结果，不残留运行态

#### Scenario: Refresh hydrates an existing message stream snapshot

- **WHEN** 用户刷新或重新打开包含活动执行和已结算执行的 Thread
- **THEN** 前端沿共享正文观察取得活动基线，已结算执行按历史范围接管。恢复可确认的工具、未知结果和失败或中断终态，不逐 Turn 查询过程快照

#### Scenario: A legacy Turn without a message stream is explicit

- **WHEN** 历史 Turn 从未登记 message.v1 流身份
- **THEN** 沿原历史入口明确该流不存在，客户端仅将该 Turn 作为历史归档 detail 展示，不把旧历史字段当作实时消息流，也不为该 Turn 建立无限重连

#### Scenario: Read APIs do not create a stream

- **WHEN** 客户端对没有持久化 `turn_stream_id` 的 Turn 请求精确流读取、事件重播或快照
- **THEN** 服务端返回明确的 `404 stream_not_found`，不写入 `stream.opened`、空 checkpoint 或新的消息流索引

#### Scenario: Snapshot hydration and live events share one reducer

- **WHEN** 一次性 snapshot hydration 与活动 Turn 的 live event 在相邻时刻到达
- **THEN** 两者先核对目标、流、展示代和观察轮次，在同一代内按 `event_seq` 合并；较旧的 snapshot 不得覆盖较新的 live projection，异步 snapshot 到达后必须触发聊天展示更新

#### Scenario: Non-user cancellation is not shown as a user interrupt

- **WHEN** AgentLoop 收到 `CancelledError` 且原控制 owner 没有受理对应用户打断
- **THEN** 后端记录明确的取消/失败事实，不发布伪造的用户 `stream.interrupted`

### Requirement: 跨存储中断沿已有启动恢复补齐终态镜像

现有 Job 启动恢复入口 SHALL 在决定恢复、标记丢失、收口工具和记录 Trace 前，以原精确 admission／execution 读取已提交终态。已提交成功、失败或取消／中断的执行 SHALL 沿原 owner 收尾队列／claim，按该结果补齐缺失的消息流终态，不重新恢复为活动 Job、不重放工具、不追加固定 execution_lost Trace。终态写入端口表示已处理的布尔结果 MUST NOT 被当成“本次确实写入了 execution_lost”。仅无已提交终态且原 checkpoint 恢复不成立时才走原丢失分支。Job 与消息流恢复 SHALL 复用同一原终态读取端口，不新增恢复缓存、协调服务或历史全扫描。

启动恢复 SHALL 沿[未结 Thread 登记](../../../recover-pending-thread-work/specs/thread-work-recovery/spec.md)和既有专用索引有界发现目标，以权威目录核验定位，再由原准入、队列及持久终态确认恢复资格和 Job 归属。未闭合流及待交付终态修正沿公共入口登记和复核，推理步骤和易失展示不单独登记。活跃记录身份冲突 MUST 在写入恢复结果前明确报告。正常恢复 MUST NOT 通过全量解析历史 Trace 建立 Job 归属或判断终态。Trace 诊断及审计仍由原 owner 提供，发布版本的必要格式校验沿已支持的升级或启动预检边界执行。

已有启动恢复 SHALL 对其原集合内未闭合流，按精确 SessionThread／Turn／execution 查询原 convergence 终态，优先用已提交结果补齐镜像，不把已知业务失败改成固定 execution_lost。恢复 SHALL 复用原 writer 及 execution／terminal commit 派生的稳定事件身份，同一提交重复恢复不得增加终态事件或重放业务执行；原 resumed job 跳过规则保持。没有已提交终态时 SHALL 沿原执行恢复／execution_lost 判定，不从 attempt、日志或当前配置补造原因。普通 snapshot／历史查询 SHALL 保持只读，不负责补写。

同一 terminal commit 的镜像内容冲突 SHALL 明确报告一致性错误。原 owner 合法产生 execution_lost 到 cancelled／interrupted 的后续修正时 SHALL 保留原提交和仍保留的旧快照，经原 writer／控制事件路径交付当前结果，MUST NOT 当作同一提交损坏或用旧 event_id 写入不同内容。修正不得重复业务执行、首次完成通知或改变 first-end 分页／订阅顺序；启动恢复原集合内待交付的修正 SHALL 复用同一读取及幂等路径，不另扫全历史。系统 MUST NOT 为此新增 outbox、恢复队列、常驻协调服务或轮询。

#### Scenario: 已结束 Job 在消息流闭合前重启
- **WHEN** execution 的成功、失败或取消／中断终态已提交，Job 收尾或消息流尚未完成时进程重启
- **THEN** 真实启动恢复入口先消费该结果，队列／claim 正常收尾，Job 不恢复执行，Trace 不新增相矛盾的 execution_lost，消息流和历史保留该终态；成功结果不带 failure

#### Scenario: rollout 已提交但消息流尚未闭合
- **WHEN** rollout 失败终态提交后、消息流终态写入前进程中断，随后执行已有启动恢复
- **THEN** 未闭合流按原提交补齐同一失败原因及归属，恢复快照与历史一致，不用 execution_lost 替换已知原因

#### Scenario: rollout 提交前进程中断
- **WHEN** 异常已发生但 rollout 终态事务未提交，进程中断且原恢复无法恢复执行
- **THEN** 沿原规则判定 execution_lost，不把未持久异常或较早 attempt 失败伪造成已确认的业务失败

#### Scenario: 重复执行启动恢复
- **WHEN** 同一 execution 已按终态提交补齐镜像，再次运行已有启动恢复
- **THEN** 不新增终态事件，不重复业务执行，已闭合流保持原事件身份及原因
- **AND** 已完整交接且无需检查修正时，仅按登记格式核对该流应保留的文件，读取时再校验过程正文。内存展示不要求过程文件。后续回收仍核对原执行终态，不触发 Rollout 升级

#### Scenario: 原 owner 确认后续控制修正
- **WHEN** 原 execution_lost 提交后，owner 按原规则提交 cancelled／interrupted 修正
- **THEN** 仍保留的旧快照维持原结果，当前投影显示已确认修正，不报同一提交内容冲突、不重写旧事件，不重复执行或首次完成通知，原 first-end 游标顺序不变

#### Scenario: 历史 Trace 与当前恢复范围分离

- **WHEN** 工作区同时有大量已结束的诊断历史和一个有待恢复的活动 Thread
- **THEN** 只对待恢复候选核对原执行和消息流，不遍历空闲 Thread、历史 Rollout 或 Trace。单个 Thread 核对失败时保留其待办并明确报告，不阻塞其他 Thread 或 Backend 就绪

#### Scenario: 活跃队列与原准入身份冲突

- **WHEN** 启动恢复发现活跃队列记录与原准入的执行归属冲突
- **THEN** 明确报告冲突，并在写入该恢复结果前拒绝处理

### Requirement: Steer 的模型闭合必须在事件与快照中保持局部范围

显式用户引导截断在途响应时，消息流 SHALL 在替换请求开始前只闭合原模型调用、打开的内容块和未采用的声明片段。已采用的调用即使仍在等待启动，也保留原身份和结果配对，工具回调仍沿原调用交付。

原业务链保留局部闭合事实。展示沿原身份用 `model.failed` 表达 `outcome=interrupted`、`completion_reason=steer`，在覆盖该项的快照或历史中保留相同原因。不得计为 Provider 故障、整轮失败或用户打断。

#### Scenario: 引导后旧流仍有迟到回调
- **WHEN** 原模型调用因用户引导闭合，随后接到旧调用的回调
- **THEN** 旧回调不进入替换调用，原 Turn 继续等待权威终态。交接后不为重发闭合事件而重建旧块，不改变已结清的引导回执

## ADDED Requirements

### Requirement: 执行丢失的风险由同一 Thread 下一次推理获知

原执行 owner 确认无法安全续接并将参与 Thread 对话的执行结算为 `execution_lost` 时，除原控制已有专属提醒的情形外，系统 SHALL 在同一 Rollout 写事务中幂等追加一条 `runtime_notice`。该项 MUST 绑定原 SessionThread 和 `execution_id`，使用 `turn_scope=pending_next_turn`、`turn_id=null`，保留稳定来源、冻结正文及可选择的视图关联。提醒 SHALL 说明历史可能不完整、未确认操作可能已经生效、应先核实再决定是否继续，保留已确认结果。不得断言具体调用已经发生，不授予重试或继续旧任务的权限。仅断线、展示换代、仍可安全恢复或已有确定业务终态时 MUST NOT 由展示层推断执行丢失。

#### Scenario: 强退发生在工具声明持久化之前
- **WHEN** 原执行已可能产生外部效果，但没有可核实的工具声明或结果，后端重启后确认执行丢失
- **THEN** 即使没有可配对的工具也写入风险提醒，不补造调用或工具结果。写入不创建 Turn、Job、队列输入或模型请求。无后续输入时提醒已持久化且保持待采用，不主动唤醒 Thread
- **AND** 存在可核实的工具声明时，原请求组装仍逐项区分已结算、明确未执行、只读中断与可能已执行。通用提醒不能替代精确回执或将已知成功降为未知

#### Scenario: 提醒与丢失终态原子可见
- **WHEN** 在提醒追加到 JSONL 后、终态写入后但 SQLite 尚未提交、事务已提交但回执未返回三个位置分别强退
- **THEN** 前两种情况下未提交尾部不可读，重启仍沿原未结执行处理。后一种情况下可同时读取终态与唯一提醒，重入不产生新 Item 或第二份正文。提醒写入失败时不得单独提交丢失终态，原待办保留并明确报告，其他 Thread 不受影响
- **AND** 同一 Turn 的不同执行按原执行身份分别核对。提醒不成为 Turn 成员、最终输出或独立待调度任务。不得依赖下一次启动、打开历史或客户端补写

#### Scenario: 打断、暂停和失联后继续分别处理
- **WHEN** 对照普通暂停后原地继续、已受理打断后进程退出、暂停中失联后用户显式继续
- **THEN** 第一种不注入任何暂停或继续提示。第二种按原控制身份保留一份打断提示，不伪称用户未打断或工具副作用已回滚。已有超时专属提醒时也不重复注入通用提示
- **AND** 第三种保留暂停门，用户显式继续才创建后继执行。同一原执行的风险由 `execution_resume` 一次表达，不同时选入通用丢失提醒，也不延后重复追加。修正终态时只调整尚未采用的选择，原 Item 和已封存请求保持不变

#### Scenario: 后继请求按实际采用位置接收提醒
- **WHEN** 下一次合法推理由用户、Goal、持久任务或其他 Thread 输入触发，包括后继输入早于前序丢失终态入队的情况，其前发生历史读取、预读、仅发布上下文、派生执行或未派发的重新组装
- **THEN** 上述准备和独立读取均不消耗提醒。下一次实际采用该 Thread 对话上下文的请求在新输入前包含一份可定位的提醒，保留旧执行来源和新请求采用关系。既有封存重试复用原位置，后续请求不因重启或历史重读再次追加。同会话其他 Thread 与 Fork 不继承待采用义务

#### Scenario: 恢复后由原任务规则决定是否继续
- **WHEN** 当前版本活动 Goal 自身的工作执行丢失，或创建 Goal 的普通用户执行在首次 Goal 投递前丢失
- **THEN** 前者按原失败规则进入 `blocked`，不自动重跑。后者若 Goal 仍活动且满足空闲准入，可由原调度器发起带提醒的新 Turn。旧执行结算不覆盖已变更的目标、暂停或预算状态
- **AND** 已订阅执行结束的持久任务按原游标和条件处理终态，定时任务按原到期规则推进。暂停期间不派发，重复重启不重复触发。提醒自身不是任务触发事件

### Requirement: AgentLoopStep 关联一次逻辑推理及其工具批次

AgentLoop SHALL 在原 Execution 内用 `AgentLoopStep` 表示从合法输入准备到本次逻辑推理结清的范围。同一步可以包含多次请求准备、封存和实际派发。每次真实模型尝试、每个工具操作及子调用 MUST 沿原身份独立记录和结算。步骤 MUST NOT 改写原输入采用、模型计费、工具准入、写入进度、历史交接或控制目标。不得用图节点、checkpoint 序号、重试次数或前端折叠组划分步骤。

推进步骤的唯一入口 SHALL 是原执行的 AgentLoop，按原请求校验、逐项采用和批次结算结果决定继续原因。模型仍可生成新声明时，已采用工具 SHALL 可并行执行并交付真实结果。只有原响应不再产生声明且全部已采用成员结清后，才可按原控制与派发限制继续推理。模型节点、工具完成回调及图重入不得独立开步。步骤只持有当前运行所需的引用，MUST NOT 增设持久步骤身份、调度队列、恢复日志、订阅或默认审批。

#### Scenario: 普通续跑也有前驱请求
- **WHEN** 一次空答或义务校验失败后重试，随后采用工具批次并用结果继续推理，两次新请求均登记了前驱
- **THEN** 未通过校验的尝试与重试同属一步，批次结清后再推理进入下一步。前驱字段、attempt、封存引用或有无工具均不能单独证明重试或允许复用封存。已结束的步骤不会因新的业务提醒而重开
- **AND** 未发出的准备不计派发。SDK 发送前连接失败与实际重发沿原派发入口分别核验，不能因同属一步而略过重发准入、跳过写入约束或重复记账

#### Scenario: 并行批次只触发一次续跑
- **WHEN** 批次包含串行屏障、并发工具、`run_code` 子调用和返回后台任务标识的工具，最后两项同时结束，又收到重复回调
- **THEN** 以原批次结算为准，只有一次进入下一步的机会。后台任务按原工具返回合同结清，独立通知不再推进旧步骤。显式审批未结、暂停、取消或失败时沿原推进规则裁决，步骤闭合本身不授予派发权

#### Scenario: 同步骤重试后并行调用工具
- **WHEN** A 请求失败，B 在本步回退成功并发起三个工具，工具逆序返回后模型 C 读取结果继续推理
- **THEN** A 与 B 归同一步，工具批次仅由 B 的已采用声明产生。三个工具按原身份结算，全部成员依原规则结清后 C 才进入下一步。两步共有三次实际模型派发，C 仍受 A 对应的原写入进度约束
- **AND** B 的待交接内容可与 C 的活动内容共存，步骤切换不等待展示回执，也不得清空未交接内容。原步骤及其反向引用不会随已完成步骤数持续积累

#### Scenario: 引导与单项采用竞争
- **WHEN** 显式引导先于任何工具采用并由原输入 owner 裁决替换
- **THEN** 在同一步重新准备，旧封存与实际派发仍可对账。旧片段及迟到声明不能触发工具，已采用输入不重复采用
- **AND** 若 A 已启动、B 已采用等待启动、C 尚在拼接，截断只排除未采用尾部。A、B 在原步骤结清后才能在下一步按原序携带配对及引导，C 不进入模型。重复通知不会触发第二次替换

#### Scenario: 工具先于模型结束或流在采用后失败
- **WHEN** A 已完成而模型仍生成 B，随后正常结束、断流或与最后一项工具同时结束
- **THEN** 立即沿原流展示 A 的结果。不能因暂时无在途工具而续跑，也不能因模型结束而提前关闭在途工具。满足继续条件时只推进一次。已采用后失败不得整次重发以重建调用，沿原身份核对已产生的义务及未知结果

#### Scenario: 暂停时模型和工具仍有交错活动
- **WHEN** Thread 暂停已受理，已发送请求继续生成并确认新调用，在途工具返回，另有工具等待锁或编排子调用等待启动
- **THEN** 沿原流继续收取声明与结果，保留已采用但未启动成员。后续工具、子调用与模型不得越过暂停门。安全边界只等实际仍需收尾的活动，已挂起且仅等待受门限制的子调用的编排不得造成相互等待，也不得伪造结束
- **AND** 暂停中即可继续或打断。已通过校验的最终回答可以正常结算，后续领取仍关闭。独立后台任务不阻塞当前执行暂停

#### Scenario: 暂停、恢复和最终结算
- **WHEN** 工具批次执行中暂停后继续，或通过已核验的原 checkpoint 恢复待处理工具
- **THEN** 沿原执行和批次处理剩余义务，不因图重新调度而开始新的逻辑推理。已完成的工具不重跑，结果未知的副作用沿原身份对账。缺乏恢复证据时沿原失败规则收尾
- **AND** 最终文本仍待校验时不得宣布步骤或 Turn 成功。验证通过的最终回答结束该步。取消、失败或打断不能被步骤收尾改写成成功，后继执行不继承旧步骤的派发权

### Requirement: 活动快照只持有未交接内容和必要运行状态

Backend SHALL 在原 TurnStream 内随可核验的历史提交释放已交接实体，保留流与执行身份、计时依据、有界统计和覆盖范围。快照的实体数组只描述剩余范围。每个仍活动、未确认、结果未知或待配对的实体 MUST 保留解释其当前状态所需的关联，直至原 owner 接管。已提交统计的覆盖范围、未交接实体及 `snapshot_seq` MUST 对应同一逻辑位置。不得以整轮逐项锚点清单替代正文，也不得因释放展示记录改变业务配对、打断、计量、恢复或终态。

#### Scenario: 请求登记与输出交接独立
- **WHEN** 新 ModelCall 的请求登记、输入或来源已经提交，思考与正文仍在生成，或同时收到前一请求的提交回执
- **THEN** 只核销原请求中被证明已交接的内容。新请求的活动块、工具参数和用量归属不变，不能用登记成功、最新请求号或全局最大提交位置清空输出

#### Scenario: 请求收尾与提交回执交换顺序
- **WHEN** 同一 ModelCall 的部分已封存 Item 先获得可见历史定位，其余在请求收尾之后才收到确认
- **THEN** 对已闭合且已交接的内容立即释放展示副本。先收到定位的未闭合实体在闭合时复核，先收尾的请求只留待确认内容及必要关联。最终回答归属尚待裁决时不得按过程正文提前撤下
- **AND** 即使没有下一次派发、后续文本或订阅者，最后一项确认且运行依赖解除后也释放请求展示结构，不轮询。回执缺失时沿原缺口恢复，不能靠请求切换猜测提交成功

#### Scenario: 提交成功但最后一次交接通知遗失
- **WHEN** 历史写入已成功，展示观察因队列满或关闭丢失最后一次通知，无后续帧或订阅者，或终态已经发布
- **THEN** 原提交与收尾路径合并核对受影响范围，释放已确认实体，保留核对期间新出现的待办。观察者从原交接事件或失效后新基线获知变化，不得无声丢弃后继续宣称游标连续。核对失败显式报告缺口，不阻塞模型、不逐项请求、不轮询

#### Scenario: 历史可见性与模型采用分离
- **WHEN** 引导替换留下可读的部分输出，另有未完成参数、失败项、多个候选共享块标识、无工具的最终正文和仅供临时展示的 Activity
- **THEN** 按原可见历史和最终裁决逐段核实。已交接的部分输出不会重新进入模型输入。映射有歧义时按原范围核对，不能按块名、相同正文或上下文是否选中推断交接。确认不再可见的项撤下，纯临时项闭合且无运行引用时释放，不为它们捏造历史
- **AND** 清空所有已交接块后，原终态校验、空答判断、未读和首次回复通知与未释放时一致。最终正文只采用一次，无重复请求或成功通知

#### Scenario: 工具阶段与后继请求共享原流
- **WHEN** A 已结束生成，工具仍执行。其后 A 组按原规则闭合，B 已开始生成而 A 的结果尚未全部提交
- **THEN** 工具按原 ToolExecution 与 attempt 恢复，声明已交接时仍可定位原调用。B 不等待 A 的展示清理。迟到的 A 结果、用量或重试通知只影响 A，即使 B 复用了相同的 Provider 调用 ID
- **AND** 派发 C 仍受原业务连续提交位置约束。A 的业务提交已达标而展示回执延迟时，不为展示阻挡 C。所有请求共享原流的展示预算，不为每次尝试重新分配窗口或重置水位

#### Scenario: 乱序完成和写入失败
- **WHEN** 同批 A、B 均已声明，B 的结果先提交，A 仍运行，另一个内容块的写入只获受理后失败
- **THEN** 即使无人订阅，B 的已交接展示记录和索引也被释放。A 的声明关联、原 attempt 和实时状态可独立恢复。失败内容不计入已提交范围，明确报告缺口并沿原失败规则核对
- **AND** 迟到或重复的 B 交接不能复活 B、重复计数或关闭 A。A 随后完成时沿原身份交接，重播仍遵守原条数与字节上限

#### Scenario: 已交接范围持续增长
- **WHEN** 同一 Turn 分批交接数千次工具调用、思考和模型输出，保持相同规模的未完成集合，并在重播窗口淘汰后取快照
- **THEN** 早期记录可沿历史分页读取。活动快照及其反向索引、统计和去重结构不按已完成项或历史组数逐项增长，预算内保留解释未结项所需的最小关联。正文超限沿原尾部省略规则处理，必要状态超限时明确返回容量错误，不能静默丢项或突破预算。有效快照无需旧帧即可解释当前活动，继续按同代序号交付

### Requirement: 活动统计复用可见历史查询

历史入口 SHALL 在已有读快照和选集上同时返回请求所需的整轮与窗口分组统计，按分页前可见、去重、配对后的逻辑项计算。原条目数、计量及计时语义保持不变。活动期间 SHALL 增量维护相同口径的内存统计。不得新增持久统计、全量展示日志、逐帧统计查询、独立计数往返或为统计读取工具正文。查询 SHALL 利用已有成员和块页索引核对选集，避免逐候选遍历全部视图页。

#### Scenario: 视图、边界与配对决定计数
- **WHEN** 10 对调用与结果中有一对在所选视图不可见，其余包含不同模型请求复用的调用 ID，声明与结果可跨页
- **THEN** 整轮显示 9 次工具。翻页、前插、重复载体和工具结果到达不改变同一版本的数量。编排子调用按原摘要另计，不能叠加为顶层工具。孤立结果按现有可见行计数，不与其他请求的同名声明合并。声明已计入历史时，其运行态和后到结果不另计
- **AND** Fork 切点、压缩、替换、缺失条目及内部执行沿各自读边界和归属计算，不借用另一视图或执行的统计，不能将未加载或未确认当成零

#### Scenario: 分组边界变化与计数重叠
- **WHEN** 活动组跨越历史与实时边界，普通正文的采用或撤回使组拆分或合并，旧组所在页随后才返回
- **THEN** 按相同视图、历史版本及活动水位核对受影响组的组首和可见成员。只改变分组时整轮总数不变，旧页不能恢复旧分组。无法确认的范围明确待核对，不读取整轮详情或累积已完成组的清单

#### Scenario: 只请求有限窗口
- **WHEN** 打开长 Turn 的一页活动轮廓，或只请求用户输入预览
- **THEN** 轮廓在同次选集查询内完成所需汇总，返回页坐标、组首、顺序、缺口和游标与优化前一致。输入预览保留跳过活动查询的路径

### Requirement: 并发工具的历史因果顺序与计时

历史 owner SHALL 在原可见选集内按执行、模型调用与工具调用身份归并重复载体。声明与其结果都可见时，声明 MUST 位于该结果之前。完整响应补充声明内容不得改变其因果位置或增加计数。逻辑顺序、成员间隔、组边界和续点 SHALL 在同一读版本、分页之前确定。展示顺序不得改写业务提交、原始时间、模型消息或 Fork 边界。

#### Scenario: 工具结果先于完整响应提交
- **WHEN** 模型仍在生成，A 的声明已采用且其结果已提交，迟到的完整响应还包含思考、A 的重复声明和 B 的声明，B 与另一请求中的工具复用相同调用 ID
- **THEN** 同一请求的 A 只显示一份声明和一份结果，声明在前。模型消息内的思考与声明遵循原块顺序。B 与另一请求的结果不串配。整轮条目分别计声明和结果，工具行只计一次调用
- **AND** 默认历史、活动轮廓、精确详情、前后翻页、刷新和重启冷读对同一选集给出一致的身份、顺序及计数。页边界或 Fork 切点只覆盖一方时，按原范围读取，不引入范围外成员

#### Scenario: 并发成员创建时间交错
- **WHEN** 原结果先提交，后提交的完整响应中某成员创建时间早于该结果 8.325 ms，两者有同一模型请求与工具并行的证据
- **THEN** 普通 Turn 和内部执行的历史读取均能返回可见内容。后端按相邻逻辑成员已覆盖的时间计算非负间隔，重叠部分不重复累计。跨页首项沿用全选集的前驱进度。原工具实际耗时和整轮时长不变
- **AND** 同一执行区间结束早于开始、缺少必填时间或时区、无并发依据的非法倒序和成员版本矛盾仍明确报错，不得用绝对值、全局钳零或跳过成员掩盖错误

### Requirement: 活动展示内存按 Turn 共享并有界释放

系统 SHALL 将每个活动 Turn 的后端展示专用持有量限制在 3 MiB 内。活动投影最多 2 MiB，连续重播后缀最多 32 条且不超过 256 KiB，待交付与在途合计最多 512 KiB，实体、去重、订阅等元数据最多 256 KiB。按实际保留量计费，包含被引用的大对象、碎片及临时副本。各客户端共享正文，进程与页面另设有限总量及并发上限。业务聚合与原业务写入独立受限，不得迁移展示副本以逃避计量。

#### Scenario: 大快照引用的交付不会突破在途预算

- **WHEN** 快照超过实时单帧或剩余交付预算，但仍在投影上限内，多个订阅者同时恢复
- **THEN** 沿原快照引用读取，分段编码发送或共享已经计入预算的不可变载荷，不能为每个请求再分配一整份正文。旧版本的在途引用仍计入预算，超限时取消失效读取或明确拒绝，禁止要求超大整帧先取得超过上限的容量

#### Scenario: 长输出、并行工具和慢客户端

- **WHEN** 跨越十万细片、长思考、超大参数、图片、并行工具、连续百轮及多端并发，分别触发各分项与总量上限
- **THEN** 按已提交范围用定位代替副本，限制片段数，工具结果和图片使用原引用。超限保留可解释的活动状态与安全截断的尾部，明确已省略范围，不拆坏字符或伪称参数完整。必要状态超限时明确报告展示容量错误，业务继续按原约束运行
- **AND** 多端不按订阅数复制整份投影。终态交接后释放活动缓冲、引用与去重集合，未完成交接也不得无限累积。分别核验各类持有量、进程峰值与反复开关后保留量
