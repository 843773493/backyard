## Why

用户点击「补充执行」后，消息仍会卡在普通待发项后面。同一个引导概念还有一条绑定 execution、可中断模型流的独立路径。两条旧路径让界面、协作工具和恢复逻辑对同一个动作采用不同语义。队列里的「等待当前执行被打断后投递」也可能在前序自然完成后一直等待。

## What Changes

- **BREAKING** 退役普通队列的 `supplement` 策略及绑定 execution 的独立 steer API、工具参数与待采用通道。同时删除 `after_execution_interrupt`、仍可接收的 `interrupt_then_send` 残留、策略下拉及对应设置。Composer 待发项直接显示「引导」按钮。显式用户引导可截断在途响应的未采用部分，逐项采用的工具全部沿原身份收尾，包括尚未启动的成员。显式停止继续由现有执行控制负责。
- 「引导」以 Thread 为收件目标。共用 `start_or_steer_turn` 语义，由后端在可采用的边界决定加入活动轮或开启新轮。引导有独立的待投递顺序，复用 Thread owner、现有模型准备、持久化和实时通道。
- Composer 草稿及未领取待发项、授权的 Thread 协作消息和确有继续执行意图的后台消息使用同一引导操作。普通排队、执行停止与恢复、只发布上下文和仅收件各由原 owner 受理。已结算历史和可核实升级证据按原身份读取。
- 待发项转引导与领取、重排和撤回原子裁决。复用正文、附件、原消息身份及权威回执，按实际采用边界显示历史。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `session-fifo-message-delivery` 普通队列、退役策略、队列行引导、恢复和实时同步。
- `execution-steering` Thread 级引导的采用顺序、开轮与旧精确控制退役。
- `responsive-session-composer` 草稿引导、快捷键与偏好。
- `thread-collaboration` 兼顾权限与因果边界的协作投递。
- `remote-gateway-federation` Thread 引导的能力协商、授权及未确认回执。
- `workspace-persistent-tasks` 任务执行动作和被动打断策略的退役。
- `itemized-rollout-context` 执行准入、活动视图与待采用输入的归属。
- `rollout-checkpoint-storage` 首次封存、历史归属及崩溃恢复。
- `context-injection-lifecycle` 按实际消费冻结上下文。
- `turn-message-stream` 按原模型调用身份局部闭合，执行控制仍独立。
- `checkpoint-context-branching` 按实际采用区分引导、继续执行及派生历史。
- `session-turn-history` 与 `checkpoint-history-loading` 以实际采用和封存事实投影历史中的引导输入。
- `conversation-process-presentation` 同轮采用和开轮使用实际归属，同步不依赖旧执行控制。
- `session-team-control` 团队成员的引导复用目标 Thread 输入，任务停止与取消沿原控制入口。
- `composer-predictions` 以用户角色和实际采用事实选择文本。

## Impact

涉及 Workspace 调度、持久输入、通信、任务定义及公开 DTO，Gateway 透明代理与授权，Web／Electron 共用 Composer、任务编辑器、设置与跨端同步。实施前按已验收发布基线核对旧配置、队列和回执。
