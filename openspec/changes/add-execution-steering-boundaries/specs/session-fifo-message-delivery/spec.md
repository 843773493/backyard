> 本变更记载前置合同。绑定 execution 的引导及抢占由后继合同退役。 [现行 Thread 引导合同](../../../separate-thread-steering-from-message-queue/specs/execution-steering/spec.md)

## MODIFIED Requirements

### Requirement: Thread 消息按权威调度顺序逐条领取

系统 SHALL 为每条被接受的普通用户消息创建一个 Thread 队列项，并在精确 Thread 的持久队列中按服务端调度位置消费。入队身份与准入序号不可变；默认按接受顺序，显式重排只修改未领取的普通用户消息的调度位置；队列中只有当前队首可以领取，不建立 Session 级全局 FIFO。显式 steer 是绑定当前用户 execution 的非 root 补充输入，由同一输入调度 owner 管理，不创建新的普通执行项；它不得越过已经等待的普通队首，目标不适用时明确拒绝，不退回普通发送。

#### Scenario: 后来的消息不得绕过队首

- **WHEN** 消息 A 先于消息 B 被同一 Thread 接受，A 仍在等待其投递边界，且用户未显式重排
- **THEN** 系统 MUST 保持 A 在 B 之前，且不得投递、启动或注入 B

#### Scenario: 并发入队仍形成单一顺序

- **WHEN** 多个客户端向同一 Thread 并发提交用户消息
- **THEN** 系统 MUST 在该 Thread 的准入点为每条消息分配唯一入队序号，并在同一持久 owner 中确定默认调度位置；其它 Thread 独立运行，已领取的执行不受后到普通消息或重排抢占，显式 steer 仅按 execution-steering 的模型请求抢占及工具批次合同处理

#### Scenario: 空闲会话提交首条消息

- **WHEN** 目标 Thread 没有活动执行、等待队首或暂停门，客户端提交首条普通用户消息
- **THEN** 系统 MUST 先记录队列项，再将该队首消息在空闲安全边界投递，不得绕过队列直接创建无队列来源的执行

#### Scenario: 已有普通队首时请求 steer

- **WHEN** 普通消息 A 已在等待，而用户请求对当前执行补充 B
- **THEN** 明确拒绝该次 steer，不越过 A，不取消 A，也不自动把 B 入普通队列

### Requirement: 队首消息必须遵循显式投递策略

每个未消费普通执行队列项 SHALL 带有且只能带有一个 `queue_dispatch_policy`：`after_execution` 或 `after_execution_interrupt`。策略只决定队首独立执行最早可以启动的边界，不改变消息顺序，不表示向当前 execution 注入。默认值为 `after_execution`。旧 `after_turn`、`after_tool_result`、`after_interrupt` 不再是有效策略，MUST 明确拒绝，不通过别名或 fallback 接受。

#### Scenario: execution 结束策略

- **WHEN** 队首消息的策略为 `after_execution`，且当前 execution 到达已提交的正常或异常终态
- **THEN** 在该边界之后启动队首的独立执行，不要求等待逻辑 Turn 后续的显式恢复；当前仅暂停或单个模型请求结束不构成此边界

#### Scenario: 工具结果不启动下一独立执行

- **WHEN** 当前 execution 的工具批次返回结果，但 execution 尚未结束
- **THEN** 普通执行队列继续等待，不提供工具结果策略；需要补充当前执行时必须使用显式 steer

#### Scenario: execution interrupt 策略

- **WHEN** 队首消息的策略为 `after_execution_interrupt`，且整个当前 execution 已提交显式打断完成边界
- **THEN** 在该边界之后投递该队首消息；仅修改策略不主动打断，尾部消息不绕过队首，模型请求因 steer 中断不满足此条件

#### Scenario: 空闲准入及自然结束后的等待

- **WHEN** 无暂停门的空闲 Thread 接受首条普通消息，或一个带 `after_execution_interrupt` 的等待项观察到当前执行自然结束
- **THEN** 前者沿原空闲准入立即派发；后者继续等待显式 execution interrupt 边界，不将自然结束或随后读取列表误称为空闲新准入或打断完成

#### Scenario: 执行结束不得继承其启动边界

- **WHEN** 当前执行最初在 idle 或前序 execution interrupt 边界启动，随后自然结束，而队首等待 execution interrupt
- **THEN** 队首继续等待；重启或队列变更沿原终态重评，不将当前执行的启动边界复用为结束边界，也不为旧等待项补造空闲新准入

#### Scenario: 装载后另一执行已经完成

- **WHEN** 操作装载时最近终态是 E1 的显式打断，实际派发前 E2 已开始并自然结束，队首等待 execution interrupt
- **THEN** 原派发 owner 在领取临界区按 E2 的当前事实重评，队首继续等待，不复用 E1 的快照或迟到通知，不增加边界账本

### Requirement: 队列状态必须可持久化并透明恢复

系统 SHALL 通过原 canonical 输入与持久队列引用保存仍在等待的消息、附件、入队序号和调度策略，不复制正文。只有持久化成功后，接口才能确认该消息已入队；重启后 SHALL 由明确的启动恢复入口按持久调度位置、优先级、原策略和暂停门恢复仍存在的 queued 消息。恢复不构成新 idle 准入，不能绕过等待 execution interrupt 的策略；普通 GET 不承担启动恢复职责。已取出消息仍沿既有执行恢复合同处理，不因本变更新增 delivery attempt、自动重入队或扩大重试保证，不删除或伪造旧会话历史。

新输入在原准入事务取得的空闲首项资格 SHALL 随该队列记录冻结，领取前崩溃不得丢失；恢复只沿用原资格，不因当前空闲重新授予。领取仍核当前队首、暂停门和最近实际执行；仅使用空闲资格放行时，已有前序执行的终态必须早于该项 admission，排队期间才结束的执行不能授予空闲资格。正常等待项仍按其策略检查后续已提交终态，不受该空闲资格条件替代。

#### Scenario: 尚未取出的消息在重启后恢复

- **WHEN** 消息 A、B 已收到入队成功响应，随后服务进程崩溃并重启
- **THEN** 明确的启动恢复入口恢复仍存在的 A、B 顺序和策略，只在合法边界消费队首；暂停或仍等待 execution interrupt 的队首不能因恢复而被放行

#### Scenario: 崩溃发生在确认之前

- **WHEN** 服务在入队持久化完成前崩溃
- **THEN** 该次提交可以不出现在恢复队列中，但系统 MUST 不得影响已存在的会话历史，并且客户端不能收到该消息已入队的成功确认

#### Scenario: 领取尚未启动时恢复原记录

- **WHEN** 服务在队首消息已领取但尚未启动时崩溃
- **THEN** 原 Thread owner 按已提交 admission／Job identity 和原 generation 规则恢复领取状态，不得永久丢失该记录；不新建 delivery attempt 或由客户端重新入队，已启动执行仍按原执行恢复合同处理

#### Scenario: 空闲准入后领取前崩溃

- **WHEN** 前序执行早已结束，空闲 Thread 接受首项 A，A 使用 `after_execution_interrupt`，服务在其准入提交后、领取前崩溃
- **THEN** 显式启动恢复沿用 A 的原空闲资格，在队首、暂停及当前前序执行核验通过后启动原 A；不需要再次提交或修改策略，也不把其它原等待项升级为空闲新输入

### Requirement: 投递不得破坏工具调用边界

系统 MUST 将 assistant 的 tool call 与其对应的 tool result 视为不可拆分的边界单元，不得在二者之间应用用户输入。每个输入应用或独立执行派发边界 SHALL 先完成必要结果与 checkpoint 的持久化。普通队列只在 execution 安全终止后派发；显式 steer 在当前工具整批收尾后才应用，不在单个结果返回时提前应用。

#### Scenario: tool call 尚未返回结果

- **WHEN** 当前工具批次已经准入，但仍有一个或多个对应结果未完成
- **THEN** 普通下一执行不启动，待应用 steer 继续等待；不能使用旧工具结果策略或单个结果通知绕过本批收尾

#### Scenario: 边界消费与崩溃竞态

- **WHEN** 系统在取出普通队首消息后、启动或完成后续执行之前发生崩溃
- **THEN** 按原领取状态及执行恢复合同收敛，不得丢失已提交的领取记录或影响已写历史，不新建 delivery attempt 或自动重新入队；steer 的已接受／已应用事实按 execution-steering 合同查询，不借此自动重发

### Requirement: 队列消息必须逐条消费且禁止聚合

系统 SHALL 每次只消费一个队列项。任何执行请求、上下文注入、状态转换和实时事件 MUST 能明确关联到单个消息；系统 MUST NOT 将多个普通执行队列项拼接为一个 prompt、一个 Job 或一个合并事件。显式 steer 不创建普通执行队列项；同一 execution 内每个新封存 assembly 至多首次采用一条补充输入，保留独立身份及应用关系，不把多条输入正文合并为一条消息。

#### Scenario: 连续消息逐条执行

- **WHEN** 队列依次包含 A、B、C，且 A 到达可投递边界
- **THEN** 系统 MUST 只消费 A，B 和 C 仍保持原顺序等待下一次各自的投递边界

#### Scenario: 不再产生 steering 合并

- **WHEN** 多条普通消息连续等待同一个当前 turn 结束
- **THEN** 系统 MUST 为每条消息分别产生投递和执行记录，不得产生合并后的内容或将 B、C 标记为附属于 A

#### Scenario: 连续显式补充逐条应用

- **WHEN** 同一活动执行先后接受补充输入 S1、S2
- **THEN** 在先后不同的 assembly 封存边界依次首次采用 S1、S2，后续请求可以包含已应用历史，但不把两者同时首次采用或拼接为一个输入 item

### Requirement: Web 界面必须以按钮表达投递策略

维护的 Web 客户端 SHALL 展示队列的权威顺序、队首标记、每条普通消息的 `queue_dispatch_policy` 和等待原因。每条尚未消费的普通消息 SHALL 提供“执行结束后”与“执行打断后”两项策略按钮，支持悬停与可访问 focus 提示，默认 `after_execution`；MUST 删除“工具结果后”选项及原三项轮换。界面 SHALL 通过专用拖拽把手及 Alt+上下方向键重排服务端标为 reorderable 的消息，乐观更新并静默同步完整快照；本地未确认提交、系统消息及已领取项不提供把手。重排不改变策略，不增加 steering/queued 分组或立即发送按钮；显式“补充当前执行”属于独立控制操作，不能由旧策略按钮伪装。

#### Scenario: 用户查看队列顺序

- **WHEN** 会话中存在多个待处理普通消息
- **THEN** Web 界面 MUST 按服务端快照显示稳定的队列顺序，并明确标识当前只有队首可以派发

#### Scenario: 用户修改尾部策略

- **WHEN** 用户点击队尾消息的调度策略按钮
- **THEN** 界面 MUST 只提交该消息的新策略值，并在成功后用完整权威快照更新队列，不得本地调整消息顺序或发送 steer

#### Scenario: 边界等待状态

- **WHEN** 队首消息尚未到达其策略允许的边界
- **THEN** 界面 MUST 显示等待当前执行结束或等待执行打断完成，不能显示等待单个工具结果，也不能显示为已执行

#### Scenario: 策略更新失败

- **WHEN** 策略按钮请求被拒绝或网络失败
- **THEN** 界面 MUST 显示错误并重新获取权威队列快照，不保留未经确认的本地策略或顺序

### Requirement: 消息提交必须从客户端操作交接到唯一权威队列项

普通用户消息提交 SHALL 按跨端同步合同保留稳定操作身份，权威接收回执关联该操作与唯一的 message、Job、适用的 Turn 和 Thread 身份，并保留原队列顺序依据。重复提交同一操作 MUST 返回同一接收事实而不再次入队；不同载荷或操作类型复用身份 MUST 冲突。显式 steer 复用输入冻结与对账，但只交接到原 execution 的补充输入回执，不创建普通队列项。前端 outbox 只负责未确认提交，按操作类型向对应权威镜像交接，不成为第二个执行调度器。

#### Scenario: 入队成功响应丢失后重试
- **WHEN** 普通消息已持久入队而客户端因超时使用原操作身份重试
- **THEN** 返回原消息及 Job 身份，队列中仅有一项且入队序号不变，前端不会出现本地待发送与后端排队的重复行

#### Scenario: 两个不同操作提交相同正文
- **WHEN** 用户明确发送两次相同正文且两次操作身份不同
- **THEN** 两条普通消息分别入队，服务端不得以正文相同误去重，仍保持既有 Thread 调度顺序

#### Scenario: 补充操作响应丢失
- **WHEN** steer 已被接受但客户端尚未收到回执
- **THEN** 按原目标及操作类型查询或重试原 steer，不将冻结输入交给普通发送入口，不创建额外 Job

### Requirement: 队列状态与执行状态必须按权威身份同步

队列镜像 SHALL 使用原 owner／范围的权威版本：Thread revision 用于该 Thread 的策略与重排 CAS，Session snapshot_version 继续用于原聚合通知及 dispatch 关联，两者不得互换或混比。客户端 SHALL 保留各范围最高已确认水位，空快照仍保留它，低水位不得应用。出队／开始执行的权威投影 SHALL 沿原 dispatch.queue_snapshot_version 关联队列变化，同一 Job 的已开始／终态不得被旧 queued 投影覆盖；缺少关联依据仅触发有界确认，不比较 Job 版本或事件 cursor 与队列版本。前端 SHALL 区分未确认、排队、等待执行边界、执行及终态；缺项本身不证明成功或未接收。steer 状态只按其权威回执更新，不按普通队列缺项推断应用。水位随原范围缓存释放，不新增持久队列副本。

#### Scenario: 已接收消息仍等待执行边界
- **WHEN** 后端已确认普通消息但其策略要求继续等待执行结束或显式执行打断
- **THEN** 本地提交等待结束，消息以原身份显示为后端排队项及等待原因，不显示为已完成，也不再次提交

#### Scenario: 旧队列快照晚于开始执行事件到达
- **WHEN** 客户端已确认某 Job 开始执行，较旧的 queued 快照随后到达
- **THEN** 界面按已确认 dispatch 水位拒绝旧快照，不把该消息复活为待发送或重新调度

#### Scenario: 队列清空后旧非空快照迟到
- **WHEN** 客户端已应用版本12的空队列，随后收到同范围版本11的非空快照
- **THEN** 仍按保留的版本12水位拒绝旧快照，不重新显示旧排队项

### Requirement: 提交幂等不得扩大出队后的执行恢复保证

系统 SHALL 保留原 Thread owner 的领取恢复和执行恢复合同：已领取未启动的原记录不得永久丢失，已启动执行仅沿既有可证明的恢复规则处理。命令去重 MUST NOT 被解释为端到端 exactly-once；结果缺失不得由前端 outbox、Gateway 或新增 delivery attempt 自动重新入队。无法恢复或确认结果时 SHALL 保留已提交历史并透明报告未知或错误，不伪报成功。steer 不扩大恢复范围，旧 pending 输入按启动收敛规则结为 not_applied。

#### Scenario: 消息出队后进程崩溃
- **WHEN** 消息已领取且执行未完成时进程退出，恢复无法取得完整执行结果或合法续接证明
- **THEN** 保留原领取记录和可读历史，按原失败／execution_lost 合同收敛；客户端显示已确认事实，不自动重发或创建新的排队项

## ADDED Requirements

### Requirement: 调度命名必须贯通当前协议配置和持久记录

当前普通提交、任务／runtime source、队列快照和 UI 设置 SHALL 使用统一的 queue dispatch 字段与两项策略，真实调度边界 SHALL 独立表达 `idle | execution_finished | execution_interrupted`，不复用策略值或暴露伪工具结果边界。相关默认值、原 owner 的格式校验、生成协议及客户端消费者 MUST 同步，不保留旧名称运行时双读双写。旧开发输入明确报不匹配，不自动猜测转换；已验收支持来源仅沿原 owner 迁移合同处理，保留冻结请求及其 hash。

默认策略 SHALL 继续由原浏览器展示设置保存，保持原 Gateway 作用域 key 和 layout 层级；声明文件位于 Gateway DTO 不改变持久 owner。读写校验与客户端消费同步改名，旧字段／无效策略明确报错并保留原记录，不清空其它设置，不迁入后端配置或新增跨客户端配置同步。没有该字段的 Gateway／Workspace JSONC 不因本次命名变化升版或新增迁移。

#### Scenario: 提交旧策略或字段
- **WHEN** 调用方提交旧 `delivery_policy` 字段或 `after_turn`／`after_tool_result`／`after_interrupt` 策略值
- **THEN** 明确报错，不静默回退到默认策略，不把旧工具结果选项当作 steer

### Requirement: 显式补充输入不得重解释普通执行调度

显式补充输入 SHALL 复用原 Thread 持久调度 owner、操作幂等和原快照，不复制正文或另建投递队列。多条补充输入按接受顺序逐条应用，不拼接成一个 prompt；它们的应用回执必须与普通消息创建新执行的回执区分，不参加普通队列重排、派发或 Job 计数。普通策略更新不得自动触发 steer。

#### Scenario: 普通发送和显式补充采用不同身份
- **WHEN** 用户分别执行普通发送和“补充当前执行”
- **THEN** 前者继续取得独立用户执行身份，后者引用精确活动执行，不把已有普通消息的 Job／Turn 改绑为当前执行

#### Scenario: 补充输入之后普通消息入队
- **WHEN** 活动执行先接受 steer S，随后同一 Thread 接受普通消息 A
- **THEN** S 保留原接受顺序并按当前执行边界处理，A 等待独立执行调度；此后新 steer 不能越过 A，普通重排不移动 S

### Requirement: 队列查询必须与恢复派发分离

Job 列表、Session／Thread／main-thread pending 列表、摘要与操作回执查询 SHALL 只读取权威事实及刷新必要镜像，不得领取、启动或恢复 Job，不得消费消息、应用 steer 或推进持久队列 revision。启动恢复、新输入准入、显式恢复推进和真实执行终态 SHALL 使用明确的业务入口；修改策略、撤回和清空的准备过程也不得通过隐式恢复派发其它工作。没有活动 Job 不代表一个等待项获得新的 idle 边界。

修改策略或撤回后，显式变更链路 SHALL 按原已提交执行事实重新评估队首的合法派发，不依赖随后 GET；变更不得伪造 execution interrupt，后到消息不得给既有等待项补造 idle 边界。

#### Scenario: 查看自然结束后的等待队列

- **WHEN** 当前执行自然结束，队首策略仍为 `after_execution_interrupt`，客户端读取 Job 列表及各范围 pending 列表／摘要
- **THEN** 队首保持原身份和等待状态，没有新 Job 启动，持久队列 revision 不变

#### Scenario: 显式修改解除等待条件

- **WHEN** 原执行已经提交自然终态，用户将仍在等待的队首策略从 `after_execution_interrupt` 改为 `after_execution`
- **THEN** 显式变更链路依据原终态评估并推进队首，不要求先读取列表，不伪造 execution interrupt

### Requirement: 公开队列快照必须统一采用展示投影

Session、精确 Thread、main-thread 的公开 pending 列表和修改回执 SHALL 使用现有后端内部消息展示规则，仅返回允许展示的正文和 metadata；hidden 输入不得返回原文，摘要输入仅返回既有安全摘要。成员、顺序、控制身份沿原队列合同，不由前端过滤替代后端投影。执行准入和恢复 SHALL 从同一 canonical owner 取得原始输入，不得将展示摘要替代执行正文，也不得将恢复用原文 DTO 直接发送给展示接口。

#### Scenario: 内部输入具有控制正文和展示摘要

- **WHEN** 队列含内部控制正文及独立展示摘要，客户端经各列表或修改回执读取，随后执行恢复消费该输入
- **THEN** HTTP 中仅有安全摘要及公开 metadata，没有内部控制正文；执行仍取得原 canonical 正文

#### Scenario: 内部输入不允许展示正文

- **WHEN** hidden 内部输入存在于队列，客户端读取精确 Thread、主 Thread 或 Session 快照
- **THEN** 各路径均遵守同一 hidden 展示规则，不返回内部原文或私有 metadata，不依赖客户端是否把该项渲染到 DOM

### Requirement: 策略冲突检查与修改回执必须匹配目标范围

策略更新 SHALL 必填精确 `thread_id` 和 `expected_thread_revision`，由原 SQLite owner 在同一写事务校验目标版本、消息归属和未领取状态；旧策略请求中的 `expected_snapshot_version` MUST 明确拒绝。单条撤回沿原 Session／消息引用解析目标 Thread，不增加必填输入。策略更新、撤回和 Thread 清空 SHALL 返回目标 Thread 的完整权威展示快照与 Thread revision，真正 Session 清空仍返回聚合快照。各服务层只传递最终快照，客户端成功后直接校验范围并采用回执，不丢弃回执再 GET；失败按原规则有界重取且保留原错误。Session snapshot_version 继续承担原聚合通知／dispatch 关联，不与 Thread revision 互换或混比。

#### Scenario: 另一 Thread 变化不使策略修改过期

- **WHEN** 客户端取得 A 的 revision，B 随后改变队列，客户端以 A 原 revision 修改 A 的未领取消息策略
- **THEN** A 未发生变化时修改成功；若 A 自身 revision 已变化则明确冲突，不改变策略

#### Scenario: 修改成功直接更新目标镜像

- **WHEN** 策略更新或单条撤回成功返回 A 的完整快照
- **THEN** 各层传递该权威快照，客户端以其替换 A 的镜像，不额外请求列表，不把 Session 聚合或 B 的快照写入 A

#### Scenario: 变更失败后的对账

- **WHEN** 变更请求被拒绝或响应丢失，客户端重取目标 Thread 状态
- **THEN** 按权威水位对账，不自动重试旧写入；即使重取失败，仍保留并呈现原变更错误
