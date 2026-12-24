> 本前置变更中的精确 Steer 及普通队列回退由后继变更退役。继续沿用统一通信入口，由目标 Thread owner 决定采用。 [后继规范](../separate-thread-steering-from-message-queue/specs/thread-collaboration/spec.md)

## Why

普通委派已经能创建独立的子 Thread 并把结果交回发起者，但 Thread 的创建、运行和停止仍依赖团队服务。模型的通用发送工具只能定位到 Session 的主 Thread，向指定子 Thread 通信要借用团队成员关系。

## What Changes

- 主 Thread 和子 Thread 共用创建子 Thread、执行、历史、上下文、通信和生命周期能力。Session 目录保存主 Thread 指针，已发布的子 Thread 在所属 Session 的 Thread 目录中管理。
- **BREAKING** 用 `send_message_to_thread` 替换 `send_message_to_session` 和团队专用发送入口。发送、活动查询、等待与撤回使用同一套精确 Thread 地址。默认方式为 `steer`，也可显式选择 `queue` 或 `mailbox`。排队默认沿用 `after_execution` 调度。
- 协作消息和后台结果共用按 `(session_id, thread_id)` 收件的持久信箱。同一 Thread 更换 Agent 后，当前获授权的执行可继续读取该信箱。
- 团队随 Workspace Backend 发布，由后端启动装配入口在启用时显式接入，在同一进程异步运行。团队模块负责模式、成员、任务、派发和工作流，调用通用 Thread 操作，并按具体角色发布由 CSM 管理的规则和状态。
- 移除普通 Thread 对团队初始化、成员账本、模型专用规则和清理确认的依赖。后续内置团队模式沿同一装配边界接入。团队模式的独立交付和动态发现留待有实际需求时另行设计。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `thread-collaboration` 统一精确 Thread 通信、投递时机和回执。
- `remote-gateway-federation` 扩展授权路由至精确子 Thread，保持不同投递动作的权限边界。
- `virtual-resource-addressing` 将已登记的精确 Thread URI 用于授权通信。
- `session-context-resource-addressing` 让上下文分支与通信各自消费同一正式 Thread URI。
- `itemized-rollout-context` 统一主 Thread、子 Thread 的创建能力和索引归属，并明确全部信箱消息的 Thread 归属。
- `checkpoint-context-branching` 区分普通委派与团队成员登记。
- `context-injection-lifecycle` 由团队贡献为获授权的 Thread 发布具名、版本化的上下文来源，沿原 CSM 边界采用。
- `session-team-control` 由 Workspace 的团队贡献持有团队状态、视图和任务控制，消费通用 Thread 操作与事件。
- `session-fifo-message-delivery` 让显式发送和团队产生的后台结果分别沿其已有准入边界交付。

## Impact

涉及 Workspace Thread 创建、调度与信箱、通信 ledger、Gateway 联邦、Agent 工具及其回执消费者，以及团队模块的后端装配、现有团队视图和发布迁移。保留 Team／Thread 的稳定身份及已封存历史。本提案只制定规范和验收。
