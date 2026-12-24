> 本文记录前置实现。旧执行引导与等待打断已退役。 [现行 Thread 引导](../separate-thread-steering-from-message-queue/design.md)

## Context

动机见 proposal.md。源码核对显示：`ModelCallExecution._ainvoke` 等待完整 AIMessage，Graph 随后进入项目适配的 ToolNode，框架使用 `asyncio.gather` 执行本批工具。流式 delta 用于展示，不是执行工具的准入依据。旧 `after_tool_result` 没有生产工具边界通知，活动 Job 又阻止派发，实际在执行结束时通过 `tool_result_available=False` 回退；因此它是应删除的伪选项，不是待改名保留的能力。普通消息准入已经分配独立 Job／Turn，不能改写它们的身份去注入当前执行。

现有 pause 是安全边界准入，interrupt 是执行停止。steer 必须只结束一个模型请求，而不是借用整个 Job 的取消来实现；否则会误停工具、错误终结 Turn，或产生新的 execution。

以 `itemized-rollout-context` 的 Thread 独立 active slot／准入顺序、`rollout-checkpoint-storage` 的提交类型与不可变 item、`turn-message-stream` 的稳定 TurnStream 及 `interactive-latency-budgets` 的适用预算为前提。相关通道插件变更仍走普通消息准入，不因来源是平台消息而隐式 steer；活动组摘要继续消费原 ModelCall／Item 生命周期，不增加另一套计时或组身份。本变更不要求修改这两个并行变更的业务合同。

规范同步以本变更的 capability delta 为准：补全原 fence／acceptance、控制 inbox、两处 Turn 历史分页及分支继续合同；普通发送的新输入建立新 Turn，显式 steer 在活动 execution 内追加，不是 continue/resume；删除旧“合并 steering Job”语义。存储、恢复、历史读取和 fork 统一消费原 storage owner 登记的 canonical 格式与 SQLite 版本。该变更沿用原 owner 已登记的升级与冻结恢复边界。扩展授权续跑和周期维护只同步名称，不改变行为。主规范的 FIFO Purpose 已同步为 Thread 范围及原 durable claim 恢复合同，不再声称领取后允许丢失。不得仅在 design 中解释例外而让合并后的 requirement 仍互相矛盾。

逐项复核还确认以下问题。这里记录的是源码调用链与现有测试覆盖，不代表已完成动态复现或性能测量：

| 问题 | 源码与覆盖情况 | 本变更处理 |
| --- | --- | --- |
| 查询可能启动 Job | `JobService.list/list_pending` 调用 `_ensure_pending_loaded`，恢复结尾用 `idle` 派发；`_policy_allows` 对 idle 放行全部策略。自然结束后原本等待 interrupt 的队首可被下一次 GET 启动。部分持久恢复测试还通过 `list_pending` 触发启动，需迁到真实恢复入口 | 作为普通队列前置修正，拆开查询、恢复和派发 |
| Thread 快照返回内部原文 | container 为 `ExecutionQueueService` 注入 `accepted_job_message(display=False)`；Thread snapshot 直接 project，忽略 controller 的 display 参数。既有安全展示测试仅覆盖 Session 聚合路径；前端虽跳过无 Turn 项，原文仍已进入 HTTP 响应 | 统一后端展示出口，保留执行恢复所需原文 |
| 摘要先全量物化，修改后重复读 | `_snapshots` 物化 Session 各 Thread 的非终态记录，summary 再筛选、截断；controller/service 各构造修改回执，客户端丢弃后另发 Thread GET | 小队列保留简单读取，仅删除修改链路的重复快照和额外 GET |
| 策略 CAS 跨 Thread 误冲突 | `update_policy` 将全 Session revision 求和作比较；另一 Thread 变化就使当前操作过期。重排已经使用 Thread revision，前端也已有 `queueThreadRevision` | 策略修改复用目标 Thread 版本，聚合水位保持原用途 |
| 完成 Job 的运行对象长期驻留 | `_jobs` 保留输入、附件、外层 task 等引用；execution_task 已在完成后清空，正常终态只释放 claim／活动槽。list/get/list_steps、binding 和排空仍使用该表 | 本变更不实施，后续独立小切片处理；不把发现记录当作已完成修复 |

## Goals / Non-Goals

**Goals:**

- 在同一个普通用户 execution 内接受明确的补充输入；生成时抢占，工具批次内等待，逐条应用。
- 给模型响应结算、工具批次准入和 steer 接受建立单一有序边界，保留协议配对、真实历史和失败归属。
- 从实际 HTTP 接收、传输取消到下一次真实 Provider 请求及 UI 恢复形成可验证的纵向切片。

**Non-Goals:**

- 不实现边收模型响应边派发工具，不改变批内并发上限或工具调度策略。
- 不把普通发送自动改成 steer；删除旧无效策略不等于自动将旧输入升级成 steer。不自动打断或停止插件、终端、浏览器、后台进程。
- steer 只接受指向真实任务 Turn 的活动执行、处于允许阶段且有 Thread 控制权限的提交。空闲或暂停时保持原状态。
- 不新增无限重试、跨库事务框架、第二套日志／监控、队列正文存储或自动历史迁移。
- 不重构全部历史 Job 查询或制定 Job 缓存保留政策；独立改造前须先厘清终态查询字段来源及收尾依赖，不能仅按 status 清除 `_jobs`。
- 不为通常5条以内、一般不超过10条的活动队列做专项索引、摘要 SQL、锁拆分、容量限制或压力基准；保留简单读取、遍历及现有完整校验时机，实际规模不作为硬上限。

## Decisions

### 0. 先统一名词与调度合同，不保留旧工具边界

普通排队只负责在前一 execution 结束后启动下一独立执行；steer 才负责补充当前 execution。统一以下名称，实施时迁齐声明、所有调用方、序列化、默认值、配置与测试，然后物理删除旧符号，不留 forwarding wrapper、deprecated alias 或旧值 fallback：

| 原名称 | 唯一目标／处理 |
| --- | --- |
| `after_turn` | `after_execution`：等待当前执行的已提交终态；不等待整个逻辑 Turn 的未来恢复 |
| `after_interrupt` 策略 | `after_execution_interrupt`：等待明确执行打断完成；空闲提交仍沿原规则可立即派发 |
| `after_tool_result` 策略／边界 | 删除；普通队列不提供活动执行内工具结果投递 |
| `DeliveryPolicy`／`DeliveryBoundary` | `QueueDispatchPolicy`／`QueueDispatchBoundary` |
| `delivery_policy`／`deliveryPolicy` | `queue_dispatch_policy`／`queueDispatchPolicy`，覆盖普通提交、任务、runtime source 与 DTO |
| `delivery_policy_default`／`defaultDeliveryPolicy` | `queue_dispatch_policy_default`／`defaultQueueDispatchPolicy`，保持原浏览器展示设置的 layout 层级及 Gateway 作用域 key |
| `delivery_boundary`／`last_boundary` | `queue_dispatch_boundary`／`last_dispatch_boundary` |
| 队列 boundary 值与 policy 共用 `after_*` | boundary 独立使用 `idle | execution_finished | execution_interrupted` |
| `notify_boundary` | `notify_execution_boundary`，携带精确 Thread／execution，拒绝迟到旧执行通知推进后继执行 |
| `_schedule_next_job_if_needed`／`_start_next_pending` | `_dispatch_after_execution`／`_dispatch_next_queued_execution`，名称明确独立执行调度 |
| `tool_result_available` 及相关回退／等待文案 | 连同失效分支删除，不改成另一个布尔补丁 |
| `deliveryPolicyPresentation.ts`／`nextDeliveryPolicy`／`DELIVERY_POLICY_LABELS`／`DELIVERY_POLICIES` | `queueDispatchPolicyPresentation.ts`／`nextQueueDispatchPolicy`／`QUEUE_DISPATCH_POLICY_LABELS`／`QUEUE_DISPATCH_POLICIES`；两项策略轮换，不保留第三个空选项 |

用户明确授权迁移既有浏览器偏好：`backyard-browser-views` v1→v2 由原 IndexedDB versionchange owner 调用 `uiSettings/migrations/v1_indexeddb_to_v2_indexeddb.ts`，仅转换具名 Gateway settings 行的 layout 字段。`after_turn`→`after_execution`、`after_interrupt`→`after_execution_interrupt`，null／未设置保留原语义；备份原设置、删除旧字段、目标校验及更新同事务提交。原设置备份保存在同一 views store 的独立 settings-backup key，草稿、历史及其它设置不变；当前版本重开不重复转换。旧 `after_tool_result`、未知值和新旧策略冲突需要用户决定，升级原子回滚并保留 v1；普通归一化仍拒绝旧字段，不保留运行时别名。这是用户指定的开发来源支持，不推定为 release 基线，也不升级 JSONC 或后端 SQLite 版本。

`execution_interrupted` 必须是整个执行的打断完成；steer 造成的 model call interrupted 不发该队列边界。`after_execution` 允许正常／失败／取消等原终态，执行打断也满足它；`after_execution_interrupt` 在执行自然结束时保持等待，在显式执行打断完成或真正的空闲首项准入时派发。Thread 当前没有活动槽，不足以把已在等待的队首重解释为空闲新准入。不把暂停或单个工具完成当执行终态。

当前执行不得继承其启动时的 idle／前序执行边界作为自身结束边界。输入准入事务在原队列记录冻结 `idle_eligible`：仅当当时没有活动执行、等待项和暂停门时为真，作为调度事实而非用户 payload 的一部分。启动恢复及队列变更不重新计算或授予资格；空闲接收后、领取前崩溃仍保留原资格。不新增边界账本或靠进程内“已加载”标记推测。

装载快照本身不授予派发权。实际领取仍在原 Thread 派发临界区核对活动槽、队首、暂停门及最近已领取执行的已提交终态；若装载后已开始或结束另一执行，按其当前事实重评，不能复用更早执行的 interrupt。迟到终态通知只收尾其精确 execution，不推进已被后继执行取代的边界。空闲资格从原记录读取，不由入口传 `allow_idle`；已有前序执行时，其当前终态提交还必须早于本项 admission，才能沿用该资格。无前序执行时按初始执行规则派发；一旦前序已实际执行，排队期间才结束的执行不能授予空闲例外。复用现有 owner 和锁，不新增边界缓存或账本。

终端完成通知是内部 runtime source，不是用户 steer。同一命名清理切片将 `TerminalSteeringService`／模块／装配字段改为 `TerminalCompletionNotificationService`／相应 completion_notification 名称；`claim_terminal_steering`、`finish_terminal_steering` 及 JS 对应方法改为 `claim_terminal_completion_notification`、`finish_terminal_completion_notification` 和对应 camelCase；路由改为 `claim-completion-notification`／`finish-completion-notification`，状态改为 `completion_notification_dispatching`／`completion_notification_dispatched`。沿原 claim／finish、SQLite owner、恢复与通知链迁齐，不修改投递行为，不新建另一套监控器。

检索范围包括 app、受维护客户端／工作区服务、SDK、配置、脚本、正式测试、当前业务文档和相关 active spec；排除 reference_repo、上游 vendored 源码及 OpenSpec archive 的历史文本。旧词可以出现在明确的改名说明／支持来源迁移中，但不能作为当前可接受值、运行时别名或误称。active spec 中命名受影响的合同实施时一并对齐，不能只改本变更而留下当前规范要求旧枚举。

### 0.1. 先修通同一队列链路的查询、投影和控制

**查询不派发。** 删除 `_ensure_pending_loaded` 中装载即启动的混合职责，不在它外层叠加 `read_only`／`allow_dispatch` 开关。Job／pending 列表、摘要、提交及 steer 回执查询只读取权威事实并刷新必要镜像，不领取、启动、恢复执行或推进持久 revision。启动恢复由 `WorkspaceRuntimeLifecycle`／`start_restored_executions` 明确调用，新输入准入、显式恢复推进、真实执行终态各调用对应派发入口；修改策略、撤回和清空也不因准备阶段的隐式恢复启动其它 Job。恢复 queued 项须保留原策略和暂停门，不能把恢复或 GET 当成新 idle 边界；已有 checkpoint 续接仍沿原恢复合同，不新增 delivery attempt。现有以 GET 触发恢复的测试改从启动恢复入口证明原行为，同时补自然结束→多种查询→仍等待的用例。

策略修改或撤回提升新队首后，由显式变更链路按原已提交执行事实重新评估合法派发，不能依赖用户下次 GET 才推进；变更本身不产生 execution interrupt。已等待的队首也不能因后到消息而获得新的 idle 准入，FIFO 与策略条件须同时成立。领取恢复沿现行 Thread 存储合同：已领取尚未启动的 entry 不得永久丢失，已启动执行沿原恢复规则处理；不沿用旧队列规范中笼统的“取出后允许丢失”，也不新增执行重试或自动重新入队。

**公开展示和执行原文分开。** 原 canonical reader 继续是唯一输入来源，但恢复执行明确读取原文，所有公开 pending 快照统一经过现有 `project_message_for_display` 规则，不能将恢复用 DTO 直接作为 HTTP 回执。Session、精确 Thread 和 main-thread 路径均遵守同一内部摘要／hidden 正文与公开 metadata 规则，保留原队列成员、顺序和控制身份。迁齐 `_load_pending_records`、启动恢复等原文消费者后移除现在混用的 project／display 分支，不为 Session 和 Thread 各造一套转换器，也不靠前端过滤保密。

**目标版本和单次回执。** 保留现有队列 API 路径形状：策略 PATCH 请求必填 `thread_id` 与 `expected_thread_revision`，替换可选的 `expected_snapshot_version`。API 校验 Thread 归属，SQLite owner 在同一写事务核对目标版本、消息归属和未领取状态。单条撤回继续从原 Session／消息引用解析目标 Thread，不为本次修改增加必填输入。重排沿用已有 Thread CAS；Thread 清空继续显式传 Thread，真正 Session 清空保留聚合语义，不隐式缩小范围。策略冲突不因其它 Thread 变化而发生，同 Thread 的旧版本仍冲突；不自动重试旧写入。

controller→service→JobService→HTTP 只传递一次最终权威快照：策略更新、撤回和 Thread 清空返回目标 Thread、其 revision、原聚合水位及完整展示列表；Session 清空返回 Session 聚合。前端成功时校验回执 owner／范围并直接替换对应镜像，不再丢弃回执追加 GET；失败沿原有界重取规则保留真实错误。精确 Thread revision 用于策略／重排 CAS，Session snapshot_version 用于原聚合通知和 dispatch 关联，不能互换或混比。

队列读写和状态排序复用原 owner 与现有锁；按实际小队列规模保留简单读取和遍历，不附带拆锁或损坏检测时机调整。以上正确性修正先作为一个队列纵向切片完成并验证，再接入 steer，不与终端命名整理混在同一实现批次。

Job 释放留待独立变更，不作为本变更实现或验收任务；不能为 steer 顺带改造历史查询、运行对象收尾或增加回收机制。

### 1. 独立命令，同一输入调度 owner

新增 `POST /api/v1/sessions/{session_id}/threads/{thread_id}/executions/{execution_id}/steer`。请求使用稳定 `operation_id` 和现有用户输入结构（正文及附件），不携带模型、Agent、预算覆盖等启动选项；它沿用当前执行冻结的运行配置。前端复用原未确认提交输入的冻结和对账机制，操作类型纳入幂等 preimage。

权威回执至少包含 operation_id、message_id、session_id、thread_id、job_id、execution_id、turn_id、状态和 owner revision。状态为 `pending | applied | not_applied`；applied 返回首次采用它的 assembly_id／model_call_id。accepted/pending 仅证明接收，不能证明已发送给模型。相同前缀下 `GET .../steer/{operation_id}` 查询原回执；重复 POST 先核对原接收事实及载荷，再判断是否首次准入，不能因执行已结束而丢失原回执。响应丢失不得触发重复插入。

回执 GET 仅定点读取原事实，不能借恢复／对账派发普通队列或应用 pending steer；它沿 0.1 的查询、展示与版本边界实现。

沿既有 Thread 输入锁／执行队列 SQLite owner 增加显式的补充输入记录分支：引用原 message／canonical item 和目标 execution，不构造新的 UserExecutionIdentity。普通执行项继续使用原 execution binding。只有一个调度顺序与正文来源，通知只负责唤醒，持久记录决定 pending 状态；不得另建 `steering.sqlite` 或进程内正文 inbox。

持久接收后直接唤醒原执行。如果接收跨过运行 scope 登记，提交后按原 execution 定位；模型首次发送前也读取持久队首。模型边界沿原执行控制锁读取；控制 inbox 负责有序消费 interrupt、审批等命令，steer 唤醒不经过该队列。普通提交回执继续创建唯一普通队列项，steer 回执则指向原活动执行和非 root 输入；outbox 按操作类型交接，不能因为两者复用冻结装具而把 steer 再送入普通消息入口。

顺序与 revision 都限定同一 Thread，不建立 Session 级全局序号。普通派发、重排和普通队列计数只消费普通执行项；steer 引用不成为可启动／可重排的 Job。原 Thread 活动快照只携带尚待应用的 steer 引用及等待原因；状态变化沿原实时事件交付该操作的完整权威回执，接受和结算复用同一 owner 的单调 revision，不以消息流 event_seq 或 Session 聚合版本替代。客户端不能以迟到的 pending POST 回执覆盖先到的 applied／not_applied。断线恢复或快照中已知 pending 缺失时，沿原有界对账定点读取这些操作；缺项本身不证明已应用。冷历史只读取当前窗口的回执，不扫描全部已结算操作；活动快照不累计重送结算历史。前端复用原 outbox 及正文窗口释放已交接引用，不新增永久回执缓存。先接受的 steer 不因后来普通消息入队而被撤销；后续新 steer 仍须检查已有普通队首。

单条操作回执与完整快照必须按覆盖范围合并：回执 revision 表示该操作最后变化时的 Thread 输入版本，只替换同一操作的较旧镜像，不能据此丢弃其它操作的回执或推进完整 pending 快照水位；完整快照才整体替换其目标范围。迟到 pending 回执若早于已接受的完整快照且该操作已缺失，沿原定点对账取得结果，不重新加入活动等待列表。只复用已有操作镜像和完整快照水位，不增加第二套序号、永久 tombstone 或回执缓存。

pending 快照不是新增输入的完整发现来源：操作可能在两次快照之间接受并应用，或者发生在另一端离线期间，客户端从未取得其 operation_id。提交端必须将 POST／原 outbox 对账返回的回执交接给同一输入镜像；观察端在原初始化、重连及输入变化交接中，复用原 Turn 历史入口有界刷新受影响 Turn 的用户输入和回执，不能只查询已知 pending。正文仍受原窗口与字节预算约束，页外内容不强行物化，旧正文与阅读位置不因刷新被整体替换；不扫描全部结算记录、重建整段 Turn 或新增持久发现游标。实时通知可合并唤醒，但不能因此永久漏掉已接收输入。

如果已有普通未领取队首，拒绝新 steer 并明确告知先处理／撤回已有排队消息；不得让 steer 越过它。多个先后接受的 steer 按原 owner 顺序逐条消费。每个新封存 assembly 至多首次采用一条 steer；不聚合正文，也不要求多条 steer 在同一请求中生效。用户仍可选择普通发送排队。

删除旧无效工具策略后，真正 steer 使用显式命令；不会借修改普通队列策略来重新绑定已创建的 Turn／Job，也不会增加“after_tool_batch”这样的普通投递策略。工具批次是当前 execution 内的推进边界，不属于下一独立执行的队列枚举。

### 2. 明确批次准入，而不是按单个工具是否开始判断

在活动执行 owner 中，为接受 steer、模型响应结算／整批工具准入和执行最终结束排序。无工具响应结束后仍可能有业务校验或重试，不等于执行已结束；受理截止点是原最终校验后的执行结束转换。锁只覆盖这些必要转换，不持有到业务校验、工具操作或网络等待结束，不扫描历史。

| 接受 steer 时的阶段 | 行为 |
| --- | --- |
| 模型请求准备或模型生成／重试等待 | 阻止过时请求发送，或取消并结算当前 model call；下一次请求采用 steer |
| 完整响应已到达但工具批次尚未准入 | 由上述排序裁决；steer 先接受则不准入旧工具批次 |
| 工具批次已准入，包括等待审批、锁或并发槽位的成员 | 本批全部维持原流程，不因 steer 跳过其中一部分；结果及 checkpoint 收尾后采用 steer |
| 批次结束、下一次请求尚未发送 | 直接在下一次新 assembly 中采用 steer |
| 无工具响应已成功结算，执行仍在校验／重试间隙 | 保留原成功调用及输出，应用 steer 后继续；不把已完成调用重写为 interrupted |
| 执行最终结束、暂停、停止或失败已经取得控制权 | 不续跑；未应用输入按明确原因收敛为 not_applied |

“有工具派发就等”在本设计中精确定义为**整批工具已准入**，而非 `gather` 内恰好哪个协程先启动。steer 不改变工具原有超时、失败、审批、停止规则；存在等待用户审批的工具时，明确显示等待本批收尾。

执行最终结束参加同一排序：steer 先接受时，Turn finalization 必须让出推进权；旧模型调用尚未结算则按截断规则收尾，已经成功结算则保留原 outcome 和中间输出，不补发 model.failed，也不将该输出提交为 Turn 的最终结果。最终校验后的执行结束先取得控制权时，拒绝新操作。多条已接受输入尚未首次采用完时，正常完成不能越过它们；失败、暂停或停止仍可使剩余输入 not_applied。不得先发整轮成功终态再为刚接受的输入重新打开消息流。

### 3. 只取消模型请求，不取消执行任务

为当前 model call 建立隶属原 execution 的短生命周期取消信号，用于传输接收及模型重试退避；它与执行 interrupt/pause 信号区分。取消路径必须关闭实际上游 HTTP 响应、停止后续重试，等待模型适配器结算，不能仅取消前端展示订阅。通知丢失或接受发生在安装监听前时，发送前仍检查原 owner 中尚未处理的输入。每轮准备选定最早 pending 候选后，该候选和此前已知的后续 pending 不得反复取消这轮准备；先让候选成功封存，再按原顺序推进剩余输入。新接受的操作可截止过时准备，但不能跳过原队首；同操作重复通知或迟到通知不能抢占已采用它的调用。判断复用原持久引用与本次准备的候选，不另设 consumed 账本。

只有明确因 steer 结束的模型请求进入 steer 续跑路径：原 model call 以 `outcome=interrupted` 和 steer 原因收尾，原 execution／Job／Turn／turn_stream_id 仍活动。只闭合该调用的 block／tool-call draft，不发布整轮 stream.interrupted／failed／completed，也不设置 Turn failure；新调用继续使用原流的事件序号。传输故障、工具错误、封存失败继续走原错误处理，不能被笼统 CancelledError／except 吞成成功 steer。新请求使用新 model_call_id，并按原 seal→dispatch 链路生成一次新 assembly；不重发或改写旧 sealed 请求。

复用原模型事件，不增加一种消息流终态：已发布 `model.started` 且尚未闭合的旧调用以 `model.failed(outcome=interrupted, completion_reason=steer, retryable=false)` 闭合，尚未闭合的 block／ToolCall 使用同一 steer 原因。已正常闭合的实体保持原事实，不重复提交互斥结果。Backend snapshot 和客户端事件投影均只结束该调用，不能沿现有通用 `model.failed` 分支写入 stream failure、把 AgentLoop 标为失败或终结活动组所属的整个过程；真实 Provider 错误仍保留原失败归属。旧调用闭合后拒收它的后续 delta，不能因原 TurnStream 仍活动而把迟到输出挂到新调用；复用原 model_call_id 和已闭合事实，不加 generation 账本。

请求准备尚未产生 `model.started` 时，只终止原准备／ready 调用，不伪造 started、流式失败或工具事实。已封存但未发送的调用沿原 owner 结为 interrupted／dispatch failed，保留 sealed bytes 及已应用关系；没有封存的候选仍是 pending，由下一次准备按原顺序选择。发送前检查、旧传输关闭和新调用开始由同一执行 owner 交接，不允许旧发送任务迟到发出请求。

### 4. 补充输入和被截断响应的存储语义

补充输入保存为原 Turn 的非 root `user_input` 成员，复用已有 `turn_scope=turn_member`，绑定原 execution 与稳定 operation identity；原 accepted_ingress／root／initial execution 不变。不能新增 supplemental scope，不能把 steer 编码成 runtime notice 或新 Turn。附件沿原解析／预览／引用准入链处理；准备结束后在实际接受边界重新核对原目标和状态，不能将准备期间已结束的执行换成后继执行。接收沿原 `item_convergence/item_bearing` 提交保存输入及 pending 引用，不增加 acceptance、execution admission 或新的 storage commit 类型。接收记录引用同一个 canonical item，不重复存正文。尚未应用的输入不进入当前有效 Provider context view，避免仅因物理追加就提前泄漏到请求。

附件 pin 的接受结算及冷恢复必须识别该 canonical 接收事实，不能以缺少普通 acceptance／队列项误判未接受。复用原精确 message reader、ingest 和 pin 结算，不另存关联；已接受输入后来 not_applied 不等于未上传草稿，历史／sealed 依赖继续沿原附件 owner 保护。

原 `ExecutionContextFence` 的 admission 和 root 不变；同 execution 的补充输入是明确绑定的非 root 成员。准备可在请求私有选集中加入一条 pending 候选；仅在首次成功 seal 的同一事务内将其转为 applied 并提交选集，发送只消费已封存结果。该候选例外不授权其它准备、后续执行或历史读取使用 pending 输入。它不取得新 admission ordinal，不重做 acceptance 冻结的 notice 选集或资源激活，不放宽后到普通 entry 的隔离。历史可见与 Provider 选集分开：按原有界历史 owner 展示 pending／not_applied 输入，不要求为显示它们将其提升为 context-selected。

首次采用只在原 `assembly_sealed/metadata_only` 事务提交：与停止排序后，核对原 execution、候选仍 pending、有效 view 及最终 included 的输入引用，同时保存选集与 applied 关系。历史成员、backing-only 或 omitted ref 不构成采用；原预算处理后仍无法包含输入时沿原准备错误退出。checkpoint／准备完成及 seal 失败均不产生 applied，原接收事实保留，执行因此结束时收敛为 not_applied。seal 成功后即使尚未发送、Provider 失败或进程退出，applied 及首次引用也不回退或重复插入。每个新 assembly 至多首次采用一条，后续请求可以包含已应用历史；pending／not_applied 在后续执行、恢复及 fork 中仍只供历史阅读。已封存未发送请求被截止时，沿原调用／assembly 终止路径保留原字节及首次引用，再建新 assembly，不覆盖旧请求或伪报已发送。复用原存储事务，不新增预算、重试规则、跨库协调或恢复账本。

被截断调用中尚未提交的 assistant 文本／reasoning 按现有 partial item 规则收尾，已提交 item 的 status／payload／hash 不变；`interrupted` 是 model call outcome，不能写成 canonical item status。只清除旧调用的 live draft 活动态，历史可读但本次被截断输出不进入后续 Provider 请求的有效上下文，显式恢复和 fork 也沿用该排除事实；不能只在紧邻下一请求临时过滤，随后又从 checkpoint/history 恢复为有效输出。排除由原 view／assembly 选集表达，不改历史正文或另存过滤账本。未完成响应中的工具调用不执行、不当作成功 carrier 注入下一次请求；对应流式 ToolCall 明确闭合为未执行，不制造 ToolExecution 或工具结果。必须把成功响应结算／批次准入放在有序转换内，不能先提交不可撤销的完整 tool-call carrier、再把“尚未准入”当作可直接丢弃；批次一旦成功准入，则走结果配对收尾路径。

同一执行接受多条 steer 时，每条独立保留；下一次请求的输入在既有已校验 history view 基础上按应用顺序追加，不对 1M 上下文重新扫描审计，不复制完整历史以备撤销。

### 5. 终态与停止优先，不隐式恢复

接受时核对精确 Thread、任务 Turn、当前 execution、运行阶段和控制权限。暂停／暂停中、已停止、已结束或无任务 Turn 时应明确拒绝，并保留命令原绑定。接受后的 pause／interrupt／删除／进程退出可能先于应用：沿原控制 owner 将未采用记录标为 not_applied，保留输入及原因，允许用户明确重新提交，不能自动改绑后继 execution 或普通队列。删除完成后的数据可读性沿原删除合同，不另建删除后回执存储。

程序重启沿原 execution_lost、ready assembly 及安全 checkpoint 的恢复合同处理；steer 不扩大也不禁止原本合法的恢复。旧 pending steer 在原启动收敛中结为 not_applied，不以它触发续跑或自动带入恢复后的执行；已 applied 输入则随其原 sealed assembly 保留，不因重启再次首次采用。封存前后只按原已提交事实判定，不以是否收到 HTTP 回执推断。

上述启动结算只处理当前可运行 owner 的执行，不处理 fork 导入的只读历史。fork 沿原 namespace binding 保留所选历史中补充输入的捕获时状态及适用的首次封存引用；导入的 pending 仅表示捕获时未应用，不进入目标活动 pending 快照、候选选择或启动结算，也不能被新的操作重试命中为目标当前准入。历史沿原只读来源标识显示，不新增状态枚举，不改写源回执或伪造 not_applied；目标新输入使用原目标本地准入身份。完整复制和 view 前缀复制均遵守同一边界，引用依赖只供历史核验，不因此变成目标可运行状态。

### 6. 复用 Composer 控制菜单和实时连接

有内容且后端报告目标 execution 可 steer 时，现有控制菜单增加“补充当前执行”；默认发送按钮、空输入“继续”与停止策略不改。普通队列只显示“执行结束后”与“执行打断后”两项真实策略，默认 `after_execution`；删除“工具结果后”按钮、提示及三项轮换代码。不可用时展示原因。待确认输入沿原 outbox 冻结，确定接收后才能交接并按既有规则清理草稿。

界面区分“等待本批工具完成”“等待应用”“已加入请求”“未应用”；从后端完整回执／快照更新，不靠队列消失推定成功。沿既有 Gateway realtime 复用通知及有界定点对账，不加轮询。两个客户端同步业务状态，阅读位置保持各自独立。

等待工具的文案只消费原执行／工具生命周期中的已准入批次事实；只有 pending 而缺少该证据时显示“等待应用”，不能把所有 pending 都解释成工具等待，也不为文案增加阶段账本或状态查询。

冷读和实时交接按原 item identity 保留非 root 补充输入及其接收／应用状态，位置属于原 Turn，不覆盖根 user_message，也不新增顶层 Turn。旧调用收尾后，活动组摘要切换到实际新调用；不把 model call interrupted 当成整个 Turn 或活动执行终止。

通道插件继续只观察其来源 Turn 的最终结果：steer 的局部 model.failed、pending／applied 回执或新 model.started 都不结清来源回复，不提前发送旧中间文本，也不新增一次 delivery。原 Turn 真正终态后才沿原绑定和账号规则交付一次最终结果；不转发 steer 正文或其它工作台消息，不因本变更新建通道停止、续跑或重投策略。

## Risks / Trade-offs

- [批次内有长工具或用户审批] → steer 必须等本批原有结束条件；UI 明示等待原因。需要立即停止时仍使用 interrupt。
- [上游不能立即停止计算] → 本地关闭并结算传输，但不承诺远端停止计费；验收本地不再接收／派发旧响应。
- [连续 steer 使前一次请求被再次抢占] → 输入独立保存、逐条采用，保持原总执行期限与预算，不为 steer 无限重置计数或重试。
- [接受、结算、批次准入竞态] → 用受控 transport 和批次准入屏障验证两种明确先后顺序，不能只测 helper。
- [身份与存储类型变化] → 真实类型检查优先；canonical writer、checkpoint、历史投影、模型上下文和客户端同时迁齐，不通过“user role 就是 root”的旧假设。

## Migration Plan

先完成第0节队列正确性切片，再按命名表迁齐普通调度与终端完成通知各自的纵向消费者，最后接入真正 steer；各切片独立验证，不能在旧伪接口外包一层。复用 `rollout-checkpoint-storage` 定义的现行 canonical user_input／turn_member。队列结构由原 rollout SQLite owner、终端状态由原 terminal SQLite owner 维护，实际 DDL 改变才提升对应库 schema version。

已核对 `browserUiSettings.ts`：默认队列策略保存在原浏览器 IndexedDB 展示设置中，以 Gateway 身份隔离；`app/schemas/gateway/ui_settings.py` 的 DTO 文件位置不代表它是 Gateway 配置。字段及两项枚举沿原展示设置 reader／writer、声明和客户端消费者迁齐，旧字段／非法值明确拒绝并保留原记录，不清空数据库或其它设置，不向 Backend 新增设置同步。当前 Gateway／Workspace JSONC 均没有该字段，本次不提升它们的 config_version、不修改安装器或新增配置迁移；仅当后续发现真实配置消费者时，才按该 owner 的实际契约处理，不凭全仓改名机械扩张。

队列切片当时将 rollout SQLite 从开发版34提升为35，覆盖空闲资格、普通队列及 runtime wakeup 的 queue dispatch 字段；SessionControlStore 从开发版20提升为21，覆盖通信 inbox／outbox 的同名持久列。新库沿各原 owner 初始化当前结构，旧版本的支持范围以对应 owner 的维护入口为准。历史迁移 SQL、冻结 payload 和 hash 保持原值，各迁移步骤输出其登记的目标版本。终端库的目标版本由终端 owner 确定。

当前 `refs/backyard/releases/` 无可核验发布记录，34的开发队列也无法还原当时空闲资格，因此不新增猜测回填或34→35、20→21自动迁移。现有有序迁移保留原来源、目标与结构校验；旧离线入口输出的历史格式仍须由其原后续链处理，不能直接冒充当前可运行数据。

冻结边界也适用于旧 pending v5 的输入 DTO：不能继承本次改名后的当前 DTO，使同一个 version=5 悄然改读新字段。迁移用例须使用来源实际字段与枚举，不能通过当前 `_control` 导出值冒充旧格式。保留迁移入口不等于 v5 是当前目标的受支持来源；沿原迁移 owner 核对其启动调用方及目标合同，启动检查不能隐式执行离线导入。没有登记到当前目标的受支持转换时，在写入前明确拒绝并保留原件，不新增猜测映射或删除既有迁移。

旧开发数据或配置显式不匹配时报错，不自动把 `after_tool_result` 翻译为 steer／after_execution，也不接受旧字段别名。仅当核实 release 支持来源后，才在原 owner 的有序离线迁移中登记源版本、目标版本及确定语义；不能篡改已冻结的历史请求或其 hash，不能为未知来源猜测转换。缺少 release 基线时报告缺口，用新的隔离工作区验证，保留既有迁移及用户数据。本提案不授权升级正在运行的 dev／release 数据。

## Validation

复用已有 HTTP transport 响应回放／受控流入口、真实 Graph 和可控工具，覆盖生成中截断、批次等待、准入竞态、重复提交、多输入顺序及停止／错误归属；不另起手写 SSE 服务。测试检验上游实际请求和工具副作用，而非绑定某条 SQL 或内部调用次数。

队列前置切片复用现有装具和少量输入，覆盖查询不派发、内部展示安全、Thread 版本隔离及成功直接采用目标快照；恢复和失败对账沿原行为核验。不为小队列构造大规模压力场景，不断言 SQL 文本或固定查询次数，不另设队列性能验收。

真实 Workbench→Gateway→workspace 操作验证菜单、草稿、partial draft 收尾、重连与两个独立浏览器上下文同步。保留完整响应／正确 UI 镜像时序；回执 GET 沿用 `interactive-latency-budgets` 的适用暖读预算和采样规则，复用同一验收证据。该规范的暖读阈值不直接套到 steer POST 或 UI，不另造20次写操作／UI 性能门槛；外部模型／工具等待单列。受控模型在 steer 后保持旧流不自然结束，仍须观察到它被关闭及带输入的新请求；不能等待释放旧流后才判定抢占成功。

所有测试带进程外超时及内存保护，保留正式同名测试目录的命令、指纹、request_id、原始输出与退出码；前端完成真实类型检查及 Web build。OpenSpec 严格校验只证明规划格式有效，不代替实现及产品验收；完成状态以 tasks.md 和实际验证证据为准。
