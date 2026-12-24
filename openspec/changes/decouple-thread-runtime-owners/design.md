> 下述独立执行 Steer 路由及回执命名属于旧链路。后继变更退役该输入控制，原 owner 提供 Thread 引导受理与对账。 [后继规范](../separate-thread-steering-from-message-queue/specs/execution-steering/spec.md)

## Context

Thread 的持久身份由 Session 目录解析，执行由工作区后端调度。下面列出各 owner 接口及当前耦合。归档、团队和命名的改造任务在对应变更中维护。

| 模块 | 需要知道什么 | 不需要知道什么 | 如何被使用 | 当前耦合情况 |
| --- | --- | --- | --- | --- |
| Thread 目录与生命周期 | Session／Thread 身份、创建和归档状态、写入准入、执行设置的当前引用 | 团队任务、模型请求正文、资源进程细节 | 解析精确目标，在原写入临界区核验新工作准入。归档关闭准入、调用停止、提交可见性变化。 | `SessionService` 同时管理目录、选择、上下文控制租约和归档。创建事务直接写协作记录。 [Session 服务](../../../app/services/business/session_service.py#L142) · [创建发布](../../../app/core/session_control_store/thread_creation_publish.py#L359) |
| Thread 队列与执行 | 已受理输入、目标执行、队列顺序、暂停门、终态和是否还有接力 | 团队判权、Goal 预算、目录命名方式 | 用户和业务模块共用排队、Steer、暂停、继续和打断入口，读取原回执及执行状态。 | 两类 Steer 已共用提交。打断会枚举 Job 再筛目标，Job 侧还等待本地命名。 [Steer](../../../app/services/orchestration/session_messages.py#L242) · [打断](../../../app/services/business/session_interrupt_service.py#L72) · [Job](../../../app/services/orchestration/job_execution_service.py#L69) |
| 团队与委派 | 成员、任务、权限、原派发及回报目标 | 队列领取、模型启动、上下文拼装 | 登记已有 Thread，或组合创建与成员发布。消息和控制使用公共执行入口；来源交给 CSM；回报按原委派结算。 | 已有成员登记独立；新成员与创建直接接线。初始执行服务负责回报，通用 Runner 识别协作义务及团队工具开关。 [成员登记](../../../app/services/business/team/service.py#L256) · [回报](../../../app/services/orchestration/thread_initial_execution_service.py#L181) · [Runner](../../../app/services/orchestration/execution_step/runner.py#L354) |
| Goal 与持久任务 | 任务定义、触发、预算、目标 Thread、运行和投递身份 | Transcript 的终态发布、队列内部挑选逻辑 | 消费执行事实，核对当前资格并发布状态、提交接力或发起原派生执行。把自己的接力决定交给调度 owner。 | Job 直接把空闲交接交给持久任务，任务 worker 发布 `transcript.settled`；普通 Job 终态监听会枚举持久任务。通用状态唤醒还认识持久任务专用元数据。 [交接](../../../app/services/business/job/service.py#L1511) · [监听](../../../app/services/orchestration/persistent_tasks/runtime.py#L243) · [唤醒](../../../app/services/orchestration/runtime_source_dispatcher.py#L230) |
| CSM | 来源身份、已授权的冻结正文、版本、采用及撤回边界 | 团队账本、Goal 预算、MCP 连接细节 | 领域发布版本，CSM 采用和封存，历史按原引用回读。 | 团队资源由执行器显式订阅，rollout 有专用观察检查和封存前组批。 [执行订阅](../../../app/services/orchestration/agent_execution_service.py#L311) · [组批](../../../app/services/infrastructure/rollout_context/checkpoint/seal/preparation.py#L230) |
| Rollout | 有效历史视图、精确执行身份及已提交终态 | Trace 日志正文和日志存储格式 | 失败重试与启动恢复读取原执行结果，沿各自准入和收尾边界处理。 | 失败重试先查进程内 Job，找不到匹配记录才查 Trace。启动恢复已有原终态读取，Job 归属仍从 Trace 构建。 [失败重试](../../../app/services/orchestration/session_turn_replay_service.py#L238) · [现行启动恢复合同](../../specs/turn-message-stream/spec.md#requirement-跨存储中断沿已有启动恢复补齐终态镜像) |
| Trace | 诊断事件、关联身份及诊断存储格式 | 当前 Turn 的重试资格和 Job 恢复决策 | 日志、诊断搜索及审计读取原事件；必要的版本预检沿原检查入口处理。 | 失败重试的 Trace 分支命中任一历史失败即通过；启动恢复遍历 Trace 存储列出的 Session 和事件来校验并构建 Job 归属。 [失败记录查询](../../../app/services/orchestration/session_turn_replay_service.py#L251) · [归属扫描](../../../app/services/orchestration/workspace_runtime_lifecycle.py#L129) |
| 调试、终端、浏览器及后台资源 | 原进程和句柄、保留范围、活跃阻塞及退出结果 | Thread 的调度、对话循环和归档状态机 | 向驻留模块提供 blocker，参与按范围停止，报告实际释放结果。 | Terminal、Browser 和后台任务走资源 Provider。调试已注册驻留 blocker，停止仍由协调器直接调用。 [资源 Provider](../../../app/services/business/session_resources/registry.py#L109) · [停止](../../../app/services/orchestration/session_stop.py#L212) |
| MCP 与 Skill | 各自发布的目录、权限、版本、实际可调用能力 | Thread 调度、团队成员、聊天历史 | 经公共装配交付资源快照。MCP owner 核对原目录、目标权限和实际调用句柄的一致性。 | Thread runtime 用 MCP owner 的锁和校验器构造整个资源注册表，Skill 和团队也走该捕获路径。 [装配](../../../app/services/orchestration/agent_execution_service.py#L311) · [MCP 校验](../../../app/services/infrastructure/mcp/catalog_owner.py#L448) |
| 会话命名 | 首次有效用户输入、目标名称及版本、命名配置 | Job 执行阶段和调度顺序 | 消费首次权威准入事实，通过目录 owner 采用结果，保留用户改名优先。 | 模型命名已独立派生，本地截字仍由 Job 同步等待。 [命名服务](../../../app/services/orchestration/session_title_service.py#L271) |

## Goals / Non-Goals

通用 Thread 执行只消费原 owner 的精确目标、已提交事实和接力结果。变更可按下面的纵向切片分别验证。保持现行公开操作、Thread 与 Session 归属、持久队列、终态及归档原子性。范围限于表中涉及的跨模块边界，文件规模本身不决定重构范围。

## Decisions

1. **失败重试和启动恢复读原执行结果。** 由原 Rollout owner 在同一有效视图内解析目标 Turn 及最近一次相关执行的权威终态，返回资格或明确原因。保持现有可重试状态集合与最末用户 Turn 规则。热态内存 Job 与 Trace 都退出资格判定。启动按原 catalog、持久准入、队列和终态读取恢复集合，保留原所有权冲突、claim、打断、暂停门、checkpoint 和消息流补齐。Trace 的历史格式及归属审计归诊断 owner，以受支持基线确认是否有启动前置检查，沿原升级／检查入口移交；正常恢复不再解析全量诊断正文来构造 Job 归属。发现当前权威数据矛盾时在写入恢复结果前报错。
2. **调度 owner 发布收敛。** 执行终态在原事务提交。原调度结果确认本次没有直接派发后继、接力已结算且无后继实际获准入时，调度 owner 沿原 Thread 流发布 `transcript.settled`。暂停门留下的排队输入继续保留。Goal 与持久任务返回自己的已接力、无接力或仍在结算结果；实际接受的新执行仍由原队列证明。覆盖正常完成、取消、后继接力、拒绝、失败和关停，保留当前去重及断线恢复语义。Job 启动时必须与业务修改并发核验的 Goal 归属仍在原同步边界固定。终态后的任务枚举、派发及通知由现有 worker 消费目标和稳定提交身份，避免在 Job 事件发布锁内执行；通用唤醒只携带明确的业务关联，由原任务 owner 解释和复核，收口对持久任务元数据的逐字段处理。
3. **精确活动执行与目录入口。** 复用 Job owner 当前活动槽和执行回执，从明确的 `(session_id, thread_id)` 解析一次打断目标。终态竞争在原执行 owner 裁决；捕获后原执行结束时按原合同返回，无后继改投。公开会话入口按原规则解析主 Thread，核心操作以精确 Thread 为单位。对改动触达的目录、设置与准入调用改用对应 owner 已有结果；作用域、原存储和提交边界沿用现行合同。归档停止细化见 [归档设计](../archive-sessions-and-threads/design.md#2-先关闭准入再走通用停止与归档提交)。
4. **公共资源装配管理捕获。** 组合根使用现有资源注册与冻结接口组织发布者，Thread 执行器消费组装好的视图。保留 active 配置快照与 MCP publication 的共同发布边界，沿用现有共享锁捕获匹配版本。MCP owner 在领域发布和真实调用边界校验版本、捕获内容和调用句柄的一致性。Skill、团队及无 MCP 的普通运行使用相同的资源激活入口；MCP 的更新、连接策略及认证沿其现行规范。 [Agent 能力准备规范](../../specs/agent-capability-preparation/spec.md)
5. **领域改造的落点。** [团队解耦](../decouple-team-from-thread-runtime/design.md) 负责团队来源、工具装配、原子成员创建和协作回报。[归档](../archive-sessions-and-threads/design.md) 负责调试停止参与者和实际退出确认。[会话命名](../add-model-assisted-session-naming/design.md) 负责把本地命名迁出 Job；接力的业务状态、预算和触发仍由 [Goal 和任务](../align-goal-context-and-execution/design.md) 维护。

### Steer 回执与 Goal 请求资格命名

- Steer 的提交入口用 `submit`，持久受理用 `accept`，回执点查用 `get_execution_steer_receipt()` 一类的名字。现有多个 `execution_steer()` 实际只读回执，迁齐 HTTP 装配、消息编排以及 Rollout 直接消费者。输入被模型请求采用仍使用现有采纳证据与回执状态。保留现有路由、操作 ID、状态字段和精确目标规则。 [编排回执](../../../app/services/orchestration/session_messages.py#L339) · [Rollout 回执](../../../app/services/infrastructure/rollout_context/execution/steering.py#L100)
- `goal_seen_by_model()` 检查指定 `model_call_id` 是否有携带当前 Goal 控制版本的已派发封存请求，并返回 `goal_id` 与 `control_revision`。可改为 `require_goal_revision_for_model_call()`，工具调用点也显式使用 `control_revision`。`prepare_goal_context()` 在模型调用前结算用量、发布状态，布尔结果表示是否只允许无工具收尾。将这一结果在接线处命名为 `requires_tool_free_finalization`，继续由 Goal 编排和原模型调用准备边界各自消费。 [Goal 编排](../../../app/services/orchestration/persistent_tasks/goal.py#L54) · [派发证据](../../../app/services/infrastructure/rollout_context/assembly/reader.py#L62) · [工具调用](../../../app/agents/tools/persistent_tasks.py#L70)

## Risks / Trade-offs

- 接力在途时把业务终态立即等同于 Thread 收敛会导致界面提前提示。沿用原流中两个信号，以同一身份关联并验证接力成功和明确拒绝。
- 旧数据缺失持久执行归属或终态时，以已验收发布证据确定是否需要迁移。恢复不能从较早日志推定已提交终态，也不能因去除全历史 Trace 读取而忽略原权威 owner 的冲突。
- 性能验收以真实入口的完整响应或可操作 UI 为终点。记录阶段和读取范围，避免把全库审计、任务枚举或重试等待搬到另一同步层。 [交互延迟预算](../../specs/interactive-latency-budgets/spec.md)

## Migration Plan

按失败重试和恢复、调度收敛、精确控制和资源装配推进，可逐片验证和提交。涉及持久格式时先核对发布基线，经原 owner 支持的迁移保护已有记录；迁齐生产调用方后移除旧路径。相关规范各自更新完成后按实际交付切片归档。
