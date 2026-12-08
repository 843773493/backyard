## MODIFIED Requirements

### Requirement: main thread 与 durable child thread 必须支持真实的多任务协作模型

系统 SHALL 将每个 Session 的 main thread 作为默认用户任务和长期用户上下文入口，并允许用户使用不同 Session 的 main thread分别承担 Git 管理、代码分析、实施或报告汇总等独立任务。需要独立上下文时，系统 SHALL 支持在同一 Session 内显式创建 durable child thread；协作式自动委派的新增设计另见延期参考；child thread MUST 复用与 main thread相同的消息、执行、checkpoint、历史和恢复合同，但使用显式、可审计的能力配置。当前 child thread MUST 禁用 Goal，Goal 的 Session 默认入口 MUST 只定位 main thread。

child thread MUST 拥有独立 Turn、item、history、active view和执行状态。系统不得为方便委派而把完整 main-thread history隐式复制到 child，也不得把 child原始历史合并回 main；委派输入只能包含明确选择的任务 seed、引用和能力信息，完成汇报必须保留 parent/child thread、delegation、source execution/item provenance。用户直接向 child thread普通发送的消息属于该 child的真实用户输入并创建 child-local Turn；显式 steer 只向该 child 具备 steer 资格的精确活动任务执行追加非 root 输入，但不得改变 main history或自动启用 Goal。

每个SessionThread MUST持久化独立`ThreadExecutionQueue`。其唯一控制存储为该 Thread rollout SQLite，禁止以 Session pending JSON 或内存 dequeue 作为第二权威。queue entry 与 canonical acceptance/internal admission MUST 使用同一事务和原 admission commit cursor，不再另分配平行的 admission journal。领取至任务启动期间保留 durable claim，backend 重启先证明旧 holder 不再持有执行权，再按原身份继续或按既有 execution-lost 合同收敛；不能在 create_task 前删除唯一待执行事实。需要新execution的可信用户acceptance、delegation admission和内部wakeup在owner事务中分配不可重排的thread-local`admission_ordinal`及幂等identity；真实用户acceptance立即持久化自己的Turn/root/initial execution和`logical_turn_ordinal`，busy thread上的新root/seed使用queued visibility。每个active execution MUST冻结`ExecutionContextFence(admission_ordinal, logical_turn_ordinal, admitted_view_revision, execution_id)`及默认Turn级`ResourceActivationSnapshot`；后续model-call plan只能包含fence之前已可见history及当前execution因果产生的assistant/tool事实和按 execution-steering 合同已应用的非 root 用户输入；准备可临时加入一条同目标 pending 候选，但必须在同一 seal 事务转为 applied 后才成为可发送选集，必须按`causal_admission_ordinal`排除更晚未admit的root、entry-scoped seed/notice和execution。fence不得让独立ambient source的新revision丢失：文件/Skill/team revision仍由ResourceRegistry异步发布，但默认`turn`边界只在execution取得active slot时冻结一次，当前Turn后续tool-loop不得漂移；只有resource kind显式配置`model_call`时，后续model-call preparation才可从Registry内存snapshot激活新revision。两条路径都不得在请求阶段读取源。当前execution在未来root之后物理append的item仍按Turn因果/plan ordinal排在未来Turn前，`item_sequence`不得作为model/history全局排序替代。

同一thread任意时刻至多一个active root execution，其余保持runnable/pending，按 session-fifo-message-delivery 的持久调度位置及普通用户消息优先规则准入；默认顺序沿原 admission ordinal，显式重排不改 admission identity。workspace容量调度只能延迟、不能越过合法队首。前一execution终态后，owner MUST 按 session-fifo-message-delivery 的队首策略核验合法派发边界，再在同一事务激活下一entry、推进其visibility并冻结新fence，完成后才允许before-model和seal；不得让queued root提前进入旧execution。取消/失败保留ordinal及terminal queue/Turn record，不得删除后重排；未admit取消的真实用户Turn保持可审计cancelled且不调用Provider。属于现有execution的tool result、provider callback或resume signal必须绑定原execution并由generation fence提交，不能伪装成新queue entry；显式interrupt/cancel是控制操作，不是高优先级插队。不同thread拥有独立active slot，sibling child和其它Session可以并行。Session 查询只聚合已发布 Thread 的控制投影；主窗口主聊天与显式 thread 查询保持原精确范围，policy/取消继续核快照 precondition，不以 Session 聚合展示顺序改变各 Thread FIFO。fork 只保留来源历史事实，不复制或恢复来源 queue/claim/Job；目标后继输入建立自己的新 entry。

普通用户消息入口 MUST 在返回 accepted/queued 回执前，经唯一 acceptance owner 提交 Turn、不可变 root 和 initial execution；Runner MUST 只核验并消费同一 acceptance，MUST NOT 将首次持久化延迟到执行启动。queued Turn MUST 立即可由 history API 读取，但 MUST NOT 提前占用 active slot、启动 checkpoint 或冻结资源激活 snapshot。排队消息 SHALL 只保留 policy 设置和删除；正文、附件编辑 API、DTO 和 Web 入口 MUST 物理下线，不保留兼容接口，也不新增撤回再接受链路。policy 更新 MUST 保持原 identity/ordinal；删除 MUST 保留原 Turn/root/ordinal 及 cancelled 终态，不修改已接受的正文和附件。

pending queue 持久记录 MUST 只保必要调度字段、policy/原序号及已接受输入的引用，MUST NOT 保存 raw 正文、附件镜像或参与正文权威判定。user 与 internal notice/seed MUST 在 Job 入队前经原 admission owner 提交冻结输入及 typed identity/preimage；internal MUST NOT 创建 Turn、提前占 active slot 或冻结 activation，初始 binder、runtime-source 等直接 Job caller MUST 复用同一幂等 admission。Runtime MUST 只核验并消费已提交输入；Runtime、恢复与公开 queued DTO MUST 经原 canonical/admission input projection 读取正文和附件，不得保 user/internal 两套正文存储。队列引用与已提交 root/admission 共同满足内容持久化合同。旧开发期未受支持的队列格式不兼容、不回填；历史 pending v5 不因保留迁移入口就成为当前目标的受支持来源。只有已登记支持来源及目标的转换，才可由显式一次性入口逐 Thread 验证原 canonical/admission identity、顺序与 hash 后幂等导入，全部验证并提交成功后才删除原 JSON；未登记到当前目标的转换必须在写入前明确拒绝并保留原件，启动检查不能隐式执行离线导入，正常 runtime 不双读。任何缺失或冲突 MUST 保留原件并明确失败，不得用 raw 请求、猜测的顺序或空正文继续执行。

`ExecutionContextFence` 的 entry 顺序 SHALL 复用同一 thread `storage_commits` owner 的唯一 `acceptance` / `execution_admission` 提交。owner MUST 按完整 admission identity 解析并冻结该提交的 `commit_id` 为可不连续的 admission cursor/ordinal；FIFO 准入与 canonical/checkpoint/closure/sealed assembly 选择 MUST 消费同一 typed fence。系统 MUST 排除更晚 entry-scoped root、notice 及其 execution，但保留当前 execution 随后产生的 tool/final 和按原 activation 合同生效的独立 ambient/resource revision。该 cursor MUST NOT 作为全部 context 的排序依据；缺失、重复或 identity 冲突 MUST 明确失败，不得从 item_sequence、时间戳或当前 view 推断，也不得新增平行 admission journal。

delegated child 的初始 execution 绑定 MUST 由生产提供真实 thread binder：worker MUST 只消费 `session-control.sqlite` 的持久状态索引，经 claim + `pending -> bound` CAS 幂等推进，并在 backend 重启后按同一 admission/claim identity 补齐全部未绑定 intent。缺少 binder 或 binder 无法绑定 identity 时，intent MUST NOT 永久停留 `pending`：系统 MUST 可观测地 fail-closed 报告 `unavailable`（含具体 admission identity 与原因），MUST NOT 静默停留、MUST NOT 把 intent 标成 `bound`、MUST NOT 以任何占位或伪造 execution 掩盖缺口。

#### Scenario: 多个 Session main thread 承担不同长期任务

- **WHEN** 用户分别在 Git 管理、代码分析和实施 Session中持续对话
- **THEN** 每个 Session默认消息、Goal、历史和执行只进入自己的 main thread；任一 Session的上下文、队列或状态不得隐式成为另一个 Session的上下文或协作状态

#### Scenario: 显式创建可恢复 child thread

- **WHEN** 用户通过现有产品入口创建需要多轮、可恢复、可查看的独立 child thread
- **THEN** 同一 Session 内产生独立 durable Thread，按明确初始化意图选择 seed 或引用，不隐式复制 main 历史或创建 main 的真实用户 Turn；团队／自动委派及汇报专项待后续设计，不作为此通用 Thread 场景的前置

#### Scenario: 用户直接向 child thread 对话

- **WHEN** 用户打开一个 durable child thread并直接发送消息
- **THEN** 系统在该 child thread中创建正常 user Turn并按同一执行合同运行；该 thread保持 Goal disabled，main thread默认历史和当前执行不被替换或合并

#### Scenario: active child 收到用户新消息

- **WHEN**delegated child已有active execution，用户从右侧侧边栏向同一child发送真实消息，同时sibling child也有可运行工作
- **THEN**新消息立即按acceptance合同持久化自己的Turn/root与pending execution并取得下一个admission ordinal，DOM可显示queued状态；前一execution的后续tool-loop request/history projection由原ExecutionContextFence排除该root，直到前一execution终态且队首策略满足后才原子推进visibility并按持久调度位置启动。sibling child不共享active slot且可并行

#### Scenario: queued root 之后提交的旧 execution 结果仍保持因果顺序

- **WHEN**Turn B已queued并取得较早的物理item sequence，而active Turn A随后提交tool result和final item
- **THEN**A的model context与历史仍按A root→A tool/final完整排序，B只在A终态后进入下一execution；storage sequence只作append坐标，不得使B正文泄露给A或把A结果显示到B之后

#### Scenario: queued 回执之前已提交唯一 acceptance

- **WHEN** 真实 HTTP 消息入口在同一 child 的 active tool-loop 期间接受第二条用户消息，并返回 queued 回执
- **THEN** 立即通过 history API 可以读取该 Turn 的原 root/initial execution；第一条 execution 的后续请求仍排除该 root，第二条只能按持久调度位置及合法派发边界取得 active slot，原 admission identity 不变。相同 key/payload 的重试复用原 acceptance，不创建第二份记录

#### Scenario: 排队控制不改写已接受输入

- **WHEN** 用户查看 queued 消息、修改其 policy 或删除尚未消费的消息
- **THEN** 产品不提供正文、附件编辑入口或旧编辑 API；policy 更新保持 identity/ordinal，删除留下同一 Turn/root/ordinal 的 cancelled 历史且不调用 Provider，其余消息顺序不变

#### Scenario: queue admission 崩溃恢复不重排

- **WHEN**进程在queue entry提交后、active slot claim后或execution启动后退出
- **THEN**恢复按同一admission幂等identity和ordinal找回pending/active execution，至多启动一次且不越过更早entry；历史callback只能回到原execution

#### Scenario: 已加载调度器发现未派发的新 acceptance

- **WHEN** 同一 Thread 已有运行任务，后续用户消息完成 acceptance 事务后请求断开，尚未调用 start_job
- **THEN** 明确的启动恢复或只读 pending 查询从 SQLite 发现原 entry，保持其原 identity 和调度位置；查询只刷新镜像，不领取或启动，原运行 Job、claim 与 task 不被替换或重启

#### Scenario: 活 execution holder 阻止第二 runtime 就绪

- **WHEN** 启动恢复发现原进程仍持有 Thread execution 的 OS holder
- **THEN** 新 runtime 在服务就绪前明确失败，报告逻辑 owner 和 Job；不得跳过该 entry 后继续服务。原进程退出后，重启沿原 admission 和 generation fence 恢复

#### Scenario: 旧 active 缺冻结队列输入时拒绝升级运行

- **WHEN** 当前 owner 的未结算 execution 缺少持久执行队列输入，且受支持的显式旧 pending 导入不能提供该输入
- **THEN** 正常调度明确拒绝，要求在旧 runtime 先结算再升级；不得从 Trace 或当前配置猜补输入，也不得把旧 active 当成空队列。历史只读、显式迁移与 fork 历史的来源 owner 解析保持各自职责

#### Scenario: 删除排空覆盖已经接受但尚未启动的任务

- **WHEN** Session 已进入 deleting，存在 active、已装载 queued 和 acceptance 已提交但未调用 start_job 的任务
- **THEN** 删除 owner 按精确 Session catalog 枚举全部 Thread 并结算原队列，不能借用隐藏 deleting 节点的全局列表；逐项取消 queued，全部提交后才取消并等待 active。后续 queued 落盘失败时，已提交项保持终态，活任务及剩余 FIFO 保持可重试状态

#### Scenario: 缺 binder 时初始 execution 不得静默滞留 pending

- **WHEN**已发布的 durable child 拥有初始 execution intent，但生产未提供可用的真实 thread binder
- **THEN**worker 可观测地 fail-closed 报告 `unavailable` 并保留 intent 为可恢复的 `pending`，MUST NOT 将 intent 标成 `bound`、MUST NOT 启动占位/伪造 execution、MUST NOT 静默停留在 pending；后端重启后以同一 identity 重试，补齐 binder 时同一 intent 至多绑定一次

#### Scenario: 当前执行应用非 root 补充输入

- **WHEN** 当前 execution E 接受 steer S，并在首次采用 S 的 assembly 中成功封存
- **THEN** E 原 fence、admission 和 Turn root 不变，选集包含 S 的原 item 引用；准备阶段仅允许一条 pending S 作为本请求私有候选，在同一 seal 事务转为 applied 后才可发送；后到普通消息的 root 及其它 pending／not_applied 输入仍被排除，不分配新 admission 或另一执行


### Requirement: Turn 起点必须由真实用户输入显式确定

`Turn.status` 在本 change 内统一使用闭合集合 `open | active | completed | completed_empty | interrupted | cancelled | failed | unknown`；`open`/`active` 非终态，其余为 terminal outcome。`completed_empty` 是唯一的“请求正常结束但没有 canonical output item”名称，不能使用 `empty`、`no_output` 或其它别名，且不属于 `CanonicalItemRecord.status`。合法转移固定为：

| 当前 `Turn.status` | 允许的下一状态 | 条件 |
|---|---|---|
| `open` | `active`, `cancelled`, `failed`, `unknown` | acceptance 已提交后由执行启动或明确控制结果收敛 |
| `active` | `completed`, `completed_empty`, `interrupted`, `cancelled`, `failed`, `unknown` | provider/工具/控制结果在 terminal convergence 中一次提交 |
| `interrupted` | `active` | 仅显式 resume；必须创建新的 `execution_id`，无新用户输入继续原 Turn |
| `unknown` | `active` | 仅 reason=`execution_lost` 的显式 resume；必须创建新的 `execution_id` |
| `completed` | 无 | terminal；`final_item_id` 必须非空 |
| `completed_empty` | 无 | terminal；`final_item_id=NULL` |
| `cancelled` | 无 | terminal；对该 Turn 的 `resume_turn` 或绑定原 `turn_id` 的 `dispatch_replay` 均返回 `turn_not_resumable`；新执行只能调用独立的 `replay_as_new_turn` |
| `failed` | 无 | terminal；只能由新的真实用户输入创建新 Turn |

回放操作的 API 语义固定分离：`history_replay` 只生成历史 projection，不创建 execution；`resume_turn` 只对状态表允许的 `interrupted` 或 reason=`execution_lost` 的 `unknown` 复用原 Turn 并创建新 execution；`dispatch_replay` 表示把 Provider dispatch 绑定到原 `turn_id`，对普通 `cancelled` 和 fork imported history 均返回 `turn_not_resumable`，不得写入新 execution 或修改原 Turn；`replay_as_new_turn` 才是重新执行能力的独立显式新 Turn 创建操作，创建新的 target-local Turn/root/accepted ingress/acceptance/initial execution，并用 `replay_of_turn_id` 保存 lineage。它不是原 cancelled Turn 的 `dispatch_replay` 或 `resume_turn`，同一个 API 请求不得一边按 `dispatch_replay` 返回错误、一边创建新 Turn。

`cancelled` 是吸收态。fork imported history 必须保持不可恢复，保留原历史状态，不将其改写为 cancelled；`resume_turn` 不创建 execution/model-call、不改变该 Turn，并返回 `turn_not_resumable`。对该历史的 `history_replay` 只能生成 projection；若要重新执行，调用方必须明确选择独立的 `replay_as_new_turn`，而不是要求原 Turn 的 Provider dispatch。所有 status 转移、execution outcome 和 `final_item_id` 约束必须在同一 SQLite 收敛事务中可见。

`accepted_ingress_id` 与 `acceptance_idempotency_key` 各自在 `(session_id, thread_id, accepted_ingress_id)` 与 `(session_id, thread_id, acceptance_idempotency_key)` 范围内唯一，并各自一对一指向一个 accepted Turn。相同 key、相同 ingress、相同 payload hash 和相同 source branch 的重试返回原 Turn/root/initial execution；相同 key 但 ingress、payload 或 branch 不同，或相同 ingress 但 key/payload 不同，必须返回明确 acceptance idempotency conflict，不创建第二个 Turn/root，也不修改原记录。检查与创建必须在同一 SQLite 事务内完成。

系统 SHALL 在普通用户消息 acceptance 时创建或恢复一个 `TurnRecord`，并为新 Turn 保存唯一的 `root_input_item_id` 和对应的物理 item sequence。显式 steer 按 execution-steering 合同保存原 Turn 的非 root 用户输入，不执行新的 acceptance，不创建或恢复 Turn。权威 `TurnRecord` 至少包含 `turn_id`、thread-global 且不可重排的 `turn_ordinal`、`accepted_ingress_id`、thread 内唯一的 `acceptance_idempotency_key`、`root_input_item_id`、`root_input_item_sequence`、`initial_execution_id`、`last_execution_id?`、`final_item_id?`、`status` 和不可变的 origin `source_branch_id`。`root_input_item_id` MUST 指向 `semantic_kind=user_input` 且 `producer_ref.producer_kind=user` 的 canonical item；Turn 的 identity 和起点不得从 `wire_role`、LangChain message 类型、首个物理 item、`message_group_id` 或 Provider model call 推断。一个 Turn 可以包含多个 execution/model-call，并允许在没有新用户输入时 resume 原 Turn。

`acceptance_idempotency_key` 在 `(session_id, thread_id, acceptance_idempotency_key)` 范围内唯一。同一 key 重复提交相同 ingress payload hash 时，系统 MUST 返回原 `turn_id`、root item 和 `initial_execution_id`；同一 key 对应不同 payload 时 MUST 返回幂等冲突，不得创建第二个 Turn/root。acceptance-time 的 Turn、root item 和首次 execution 必须作为同一可重试提交边界可见。

首次 acceptance MUST 在唯一 owner 的 `BEGIN IMMEDIATE` 事务内、追加 `root_input_item_id` 前，冻结 source/admission cut 之前的 head view 中可见、`display_only` 且 `context_selected` 的 head-internal `runtime_notice`。每个 notice entry 按该 view 的 `context_ordinal` 排序，保存 notice item ID、execution/admission identity、source branch/view identity 与 ordinal；同一 canonical internal execution/admission 中经 typed provenance 关联的私有 `assistant_output` 只保存按同一 view ordinal 排序且依 typed carrier supersession 规则筛出的 survivor item IDs，不得从正文、物理邻接或时间推断归属。不可变的规范化选集、cut 与 `selection_hash` 写入同一 `acceptance` commit metadata，hash 绑定所有身份及归属，但不保存私有正文。该选集表示本次 user request 必须排除的旧 internal notice 及其私有 response，不是可由 Runner 或 preparation 重选的当前 pending 列表。

相同 acceptance key 重放 MUST 读回原冻结值，即使 catalog、view membership、队列或 notice 状态已变化也不得重选；同 key 不同 payload 仍按既有 acceptance conflict 处理。用户 payload digest 与 `user_turn_admission_payload_hash` 不含 notice 集合、私有输出 IDs、cut 或 selection hash。每个用户 acceptance 的 seal binding MUST 使用 `RuntimeNoticeAcceptanceRef(acceptance_commit_id, selection_hash)` 精确引用该 acceptance 的冻结选集，不复制选集或建立第二 ledger；即使没有 notice wire ref 需要移除，也必须绑定当前 acceptance 自己的 ref。

execution preparation MUST 按 acceptance 冻结集合与已应用的 notice 及私有输出 wire refs 求差；该消费判断独立于 CSM source `applied_revision`，也不取代 canonical `pending_next_turn`/`include_pending_notices` 查询。集合相同则复用当前 applied epoch；仅当必须移除已处理 notice 或其私有输出的旧 wire refs 时，才通过唯一 `context_epoch_transitions`/prefix-epoch applied owner 登记并消费 `runtime_notice_consumed` transition。queued acceptance B 即使与已消费 acceptance A 的选集相同，也必须在自己的 seal binding 上引用 B 的 `RuntimeNoticeAcceptanceRef`，继承当前 applied epoch，不创建第二条 transition 或消费确认。纯 `runtime_notice_consumed` row 的 source checkpoint、control sequence 与 canonical source-cut 字段 MUST 为空；若消费与真实 rewind/compaction 同 seal，保留该 transition 原有 source reason 和真实 source boundary 字段，只另挂 acceptance ref。

该 transition 只改变新 request 的 wire refs，不 claim/delete canonical item、不改 history view、`display_only` membership、`pending_next_turn` scope、source overlay、ToolSet 或旧 sealed snapshot；现有 source restore、checkpoint capture、fork/copy lineage consumers MUST 明确排除纯 `runtime_notice_consumed`，不能把它当作 rewind/compaction source boundary。`runtime_notice_consumed` 与 rewind/compaction 同时待应用时必须由同一 transition owner 提交并分别保留 notice consumption 与 source rebuild 两类原因事实，不新增第二 ledger。首次成功 seal MUST 在同一 SQLite 事务原子提交 assembly snapshot、prefix epoch 及 consumption confirmation；若同 seal 执行合法 CSM source restore，source owner 的 applied revision、source transition、assembly 和 notice consumption 也必须原子可见，但仍由各自唯一 owner 维护各自事实。seal 前失败不消费，冷恢复沿用 acceptance 冻结集合，seal 后取消不回滚。可恢复 owner MUST 保留原 acceptance 和冻结集合。尚可重新领取的执行沿原执行身份推进；已结算为 `execution_lost` 的可恢复 Turn 通过显式恢复创建新 execution。只有 canonical terminal cancel/failure 可放弃该 owner 的未 seal 消费权，后续独立 acceptance MUST NOT 接管或重选其冻结集合。

#### Scenario: 普通用户消息开启新 Turn

- **WHEN** 一条普通用户消息经 acceptance 被接受并准备进入 AgentLoop
- **THEN** 系统以 acceptance idempotency key 原子确定新的 `turn_id`、`turn_ordinal`、`root_input_item_id`、`source_branch_id` 和 `initial_execution_id`，再将用户 input item 纳入该 Turn；后续 assistant、tool 和持久化 runtime notice 通过明确关系加入，而不是重新猜测 Turn 起点

#### Scenario: acceptance 重放复用已冻结的 notice cut

- **WHEN** acceptance commit 已提交但 HTTP 回执丢失，重试前又出现新的 internal notice 或队列状态变化
- **THEN** 同 key 重试返回原 Turn/root/initial execution，并复用原 ordered notice IDs、execution/admission/source cut 与 selection hash；不重新选择 notice，用户 payload digest 和 `user_turn_admission_payload_hash` 保持原语义

#### Scenario: notice 消费与首次 assembly seal 原子提交

- **WHEN** preparation 发现 acceptance 冻结集合要求从旧 sealed wire refs 移除已处理 internal notice，并成功 seal 新 assembly
- **THEN** 唯一 transition/applied owner 在同一 SQLite 事务提交新 assembly、epoch 与 notice consumption；seal 前失败只保留 acceptance 冻结事实，冷恢复使用同一集合；`runtime_notice_consumed` 不改变历史 view/source overlay/ToolSet，也不触发 fork/source restore

#### Scenario: 可恢复 owner 不转移 notice consumption

- **WHEN** notice consumption owner 对应的 execution 为 `unknown`/可恢复并在 dispatch、Job 启动或 HTTP cancel 请求后重启
- **THEN** queue 按 canonical execution outcome 恢复同一 acceptance owner及冻结集合，不因 `dispatch_generation`、已启动 Job 或 cancel 请求释放/转移；只有 canonical terminal cancel/failure 可放弃未 seal 的消费权，后续 acceptance 不继承该集合

#### Scenario: 排队 acceptance 保留重叠 notice 冻结集合

- **WHEN** 两个用户 acceptance 在同一 thread 排队且冻结的已处理 notice IDs 有重叠，随后又追加 cut 之后的 internal notice
- **THEN** 两个 acceptance 各自保留其不可变有序集合与 admission/source cut，不 claim/delete 公共 notice、不相互转交消费权；后追加 notice 不回写任一集合并由各自 admission fence 排除

#### Scenario: 无差集的排队 acceptance 引用自身冻结选集

- **WHEN** acceptance A 已消费 notice 并 seal，排队 acceptance B 冻结相同选集，且 B preparation 无需从已应用 prefix 移除任何 notice 或私有输出 wire ref
- **THEN** B 的 seal binding 引用 B 自己的 `RuntimeNoticeAcceptanceRef`，复用 A 已应用的 epoch，不新增 `runtime_notice_consumed` transition 或消费确认；A 的冻结 metadata 与既有消费记录保持不变

#### Scenario: seal 回执丢失后冷重试复用同一 assembly

- **WHEN** 首次 assembly seal 已提交但调用方未收到回执，进程重启后以原 acceptance 恢复并重试
- **THEN** 重试返回同一 sealed assembly、prefix epoch 和 consumption confirmation，不重新选择 notice、不重复消费或创建第二个 assembly；既有旧 sealed snapshot 保持不可变

#### Scenario: 打断提醒不创建新 Turn

- **WHEN** AgentLoop 被打断，系统注入一个语义为 runtime notice 的 `system_reminder`，且下一条才是普通用户输入
- **THEN** reminder 可以作为 `semantic_kind=runtime_notice`、`turn_scope=pending_next_turn` 的 canonical item 或 request-only contribution 记录，但不得创建 normal Turn、占用 `root_input_item_id` 或因为其 LangChain/wire role 为 user 而改变 Turn 顺序；下一条真实用户输入才创建新的 root

#### Scenario: Provider 改变 wire role

- **WHEN** 同一个用户 input 或 runtime notice 被不同 Provider 编码为 user、system、developer 或其它等价角色
- **THEN** canonical item 的 `turn_id`、`root_input_item_id`、semantic kind 和 producer 保持不变，wire role 变化不影响 Turn 分组

#### Scenario: 无新用户输入的 resume

- **WHEN** 上一次 execution 被中断或执行丢失，但用户通过 continue/resume 继续同一个请求
- **THEN** 对符合 Turn.status 转移表的 `interrupted` 或 reason=`execution_lost` 的 `unknown` Turn，系统保留原 `turn_id` 和 `root_input_item_id`，创建新的 `execution_id`/model-call identity，并通过 `resumes_execution_id` 或等价关系连接两次执行；对 `cancelled` Turn 不适用 `resume_turn`，必须返回 `turn_not_resumable`

#### Scenario: Turn status 的显式恢复边界

- **WHEN** 用户对 `interrupted` Turn，或 reason=`execution_lost` 的 `unknown` Turn 发起显式 resume
- **THEN** Turn 才能转回 `active`，并创建新的 execution/model-call lineage；`completed`、`completed_empty`、`failed` 和 `cancelled`（包括 fork imported history）均返回 `turn_not_resumable`，不修改原终态

#### Scenario: 补充输入不改变原 acceptance

- **WHEN** 具备 steer 资格的活动任务执行接受显式 steer
- **THEN** 保存独立非 root user_input，原 root、accepted ingress、acceptance 冻结选集和 initial execution 保持不变；普通发送仍创建独立 Turn，不能因正文或 wire role 相同误判为 steer

