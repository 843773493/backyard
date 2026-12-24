> 本前置变更的队首补充、策略下拉及等待打断由后继变更退役。新引导复用统一 Thread 入参和独立待采用顺序。 [后继规范](../separate-thread-steering-from-message-queue/specs/session-fifo-message-delivery/spec.md)

## Why

目前 Composer 的普通消息进入待发队列，显式 Steer 则立即尝试绑定当前执行，有普通消息在等待时直接拒绝。用户无法在保持队列顺序的同时，把某条待发消息改为补充执行，也无法让它补进前一条消息即将开启的轮次。

## What Changes

- 普通发送和补充执行使用同一 Thread 用户输入队列。发送时入队，未领取时可切换投递方式，只有后端取到队首才根据执行状态确定用途，不超车、不自动打断。
- 普通队首开启新轮后，后端在首个模型请求前纳入当时可消费、连续位于队首的补充输入。每条输入仍是独立用户 Item 和气泡，不为它另开一轮，不拼接正文。
- 默认 Enter 普通发送，Shift+Enter 换行；macOS Cmd+Enter、Windows/Linux Ctrl+Enter 把当前有内容的草稿按「补充执行」提交，空草稿不操作队列。已有 Enter 偏好继续生效，不增加设置，也不改变原位编辑／Replay 的提交动作。
- **BREAKING**：产品 Composer 不再调用精确 execution Steer 写入入口，也不再用 Ctrl/Cmd+Enter 换行。用户队列的接收回执不再要求每条待发项已经拥有独立 Job／Turn；实际归属由消费回执提供。
- 保留自动化、Goal 等后台优先级、现有被动打断边界及团队／跨会话绑定精确执行的控制合同。后者不是用户队列的快捷入口。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `session-fifo-message-delivery`：用户输入的单一队列、队首投递、策略变更、受理和实际投递回执。
- `responsive-session-composer`：Composer 的快捷键、提交动作和输入状态。
- `execution-steering`：精确控制仍绑定并可抢占原执行，明确排除 Composer 用户队列。
- `itemized-rollout-context`：用户输入与执行准入分开，消费后才形成 root 或非 root 归属。
- `rollout-checkpoint-storage`：多个独立补充输入的首次封存、附件使用与恢复事实。
- `context-injection-lifecycle`：入队、开轮和首次采用各自的上下文生效边界。
- `session-turn-history`：只在实际开轮或应用后显示对应历史，不要求用户待发项先建立 Turn。
- `workspace-persistent-tasks`：Goal 自然语言控制使用相同队首规则，原显式控制不变。

## Impact

- Workspace Backend 的用户消息接受、Thread 调度、首次封存、实际输入选集和历史投影。Gateway 仍只路由；不新增轮询、独立队列或专用数据库。
- Web／Electron 共用 Composer、待发菜单、附件未确认交接、跨端镜像和 Transcript 用户输入投影。Replay、协作工具和原执行控制入口保持各自业务语义。
