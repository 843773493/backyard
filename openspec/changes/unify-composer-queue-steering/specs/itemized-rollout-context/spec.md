## MODIFIED Requirements

### Requirement: Turn 起点由已接受的独立任务输入确定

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
| `failed` | 无 | terminal；后续独立任务经新 acceptance 创建新 Turn |

回放操作的 API 语义固定分离：`history_replay` 只生成历史 projection，不创建 execution；`resume_turn` 只对状态表允许的 `interrupted` 或 reason=`execution_lost` 的 `unknown` 复用原 Turn 并创建新 execution；`dispatch_replay` 表示把 Provider dispatch 绑定到原 `turn_id`，对普通 `cancelled` 和 fork imported history 均返回 `turn_not_resumable`，不得写入新 execution 或修改原 Turn；`replay_as_new_turn` 显式创建新的 target-local Turn、同类根、acceptance 和初始 execution，并用 `replay_of_turn_id` 保存 lineage。普通用户根沿原回放合约登记 ingress，非用户任务根保留触发来源、引用与正文保护，不登记用户 ingress。同一个 API 请求不得一边按 `dispatch_replay` 返回错误、一边创建新 Turn。

`cancelled` 是吸收态。fork imported history 必须保持不可恢复，保留原历史状态，不将其改写为 cancelled；`resume_turn` 不创建 execution/model-call、不改变该 Turn，并返回 `turn_not_resumable`。对该历史的 `history_replay` 只能生成 projection；若要重新执行，调用方必须明确选择独立的 `replay_as_new_turn`，而不是要求原 Turn 的 Provider dispatch。所有 status 转移、execution outcome 和 `final_item_id` 约束必须在同一 SQLite 收敛事务中可见。

Turn acceptance SHALL 由唯一目标 SessionThread 持有。`acceptance_idempotency_key` 在目标 owner 内一对一标识该项任务。真实用户 ingress 存在时，其 `accepted_ingress_id` 同样在该范围内唯一。相同 key 核验触发来源、稳定业务身份、真实 ingress（若有）、冻结 payload hash 和 source branch，一致时返回原 Turn/root/initial execution，冲突时不修改原记录。检查与创建在同一事务内完成。

系统 SHALL 在接受独立对话任务时创建或找回 `TurnRecord`，持久记录 `turn_id`、thread-local 不可重排的 `turn_ordinal`、acceptance 关系、`root_input_item_id` 与物理序号、`initial_execution_id`、可空的 `last_execution_id`、`final_item_id`、原 source branch 和状态。根为真实用户产生的 `user_input`，或原业务 owner 提交的 `task_input`。后者使用闭合的结构化 payload，保留 typed 触发来源、稳定来源引用和冻结输入；受保护正文只供有权的运行和封存读取，Web 仅取得安全来源摘要。来源和归属不从 wire role、内容、时间、物理邻接或模型请求推断。实际作为补充应用的输入保留为原 Turn 的非根用户输入：精确 steer 由既有控制入口绑定，Composer 由后端消费队首时确定。

独立任务的首次 acceptance SHALL 将根、Turn、初始执行与队列项原子发布。可切换投递方式的 Composer 消息提交只持久冻结输入、接受身份和队列位置；成为合法队首且须开新轮时，才由同一 owner 在一次权威领取中提交任务 acceptance、根、Turn、初始执行、领取关系和有效上下文位置；失败时不得留下可单独派发的 Job 或半条开轮回执，不重新接受正文或附件。同一派发重试复用原 acceptance。确认完成或不可恢复的 Turn 后续再处理时使用新的任务身份和真实来源关系。

对话 Turn 的首次领取 MUST 在同一 owner 提交权威消费顺序并发布任务根的有效上下文位置。准入只保存原任务身份、冻结输入及已有因果关系，领取不枚举已处理通知或历史执行输出，也不保存旧通知排除选集。挂起、重排和未领取撤回沿既有队列合同。

已合法进入模型上下文的对话输入和其后按协议有效的输出 SHALL 在同一活动 lineage 继续保留，不因任务完成、下一次 acceptance 是用户／自动任务或隶属不同 execution 而删除。无真正重建时，后继请求复用原模型可见连续前缀，按实际领取及提交顺序补齐已完成的有效尾部，再追加新输入。真实压缩、回退、能力变化和内容授权边界继续按原合同。

#### Scenario: 普通用户消息开启新 Turn

- **WHEN** Composer 普通队首到达合法开轮边界并将进入 AgentLoop
- **THEN** 系统以 acceptance idempotency key 原子确定新的 `turn_id`、`turn_ordinal`、`root_input_item_id`、`source_branch_id` 和 `initial_execution_id`，再将用户 input item 纳入该 Turn；后续 assistant、tool 和持久化 runtime notice 通过明确关系加入，而不是重新猜测 Turn 起点

#### Scenario: 打断提醒不创建新 Turn

- **WHEN** AgentLoop 被打断，系统注入一个语义为 runtime notice 的 `system_reminder`，且下一条才是普通用户输入
- **THEN** 打断 owner 按原事件身份把提醒持久化为绑定旧 execution 的 `semantic_kind=runtime_notice`、`turn_scope=pending_next_turn` 的 canonical item。下一请求沿统一选集合同引用它，不重写旧 Turn、不创建新 Turn，不占用 `root_input_item_id`，不因 LangChain/wire role 为 user 改变业务归属；后续被接受的独立任务才创建新的根

#### Scenario: Provider 改变 wire role

- **WHEN** 同一个用户 input 或 runtime notice 被不同 Provider 编码为 user、system、developer 或其它等价角色
- **THEN** canonical item 的 `turn_id`、`root_input_item_id`、semantic kind 和 producer 保持不变，wire role 变化不影响 Turn 分组

#### Scenario: 无新用户输入的 resume

- **WHEN** 上一次 execution 被中断或执行丢失，但用户通过 continue/resume 继续同一个请求
- **THEN** 对符合 Turn.status 转移表的 `interrupted` 或 reason=`execution_lost` 的 `unknown` Turn，系统保留原 `turn_id` 和 `root_input_item_id`，创建新的 `execution_id`/model-call identity，并通过 `resumes_execution_id` 或等价关系连接两次执行；对 `cancelled` Turn 不适用 `resume_turn`，必须返回 `turn_not_resumable`

#### Scenario: 进程丢失后继续已暂停的任务

- **WHEN** 用户继续进程退出前已暂停且执行丢失的原 Turn
- **THEN** 新执行的队列准入和原恢复提示一起提交；模型同时得到原任务上下文与核实未确认工具结果的提示，提示不生成用户消息或第二个任务根

#### Scenario: Turn status 的显式恢复边界

- **WHEN** 用户对 `interrupted` Turn，或 reason=`execution_lost` 的 `unknown` Turn 发起显式 resume
- **THEN** Turn 才能转回 `active`，并创建新的 execution/model-call lineage；`completed`、`completed_empty`、`failed` 和 `cancelled`（包括 fork imported history）均返回 `turn_not_resumable`，不修改原终态

#### Scenario: 补充输入不改变原 acceptance

- **WHEN** 活动执行首次封存合格的队首补充输入，或采用绑定该执行的精确 steer
- **THEN** 每条补充保留独立非 root user_input，原 root、accepted ingress、acceptance 和 initial execution 保持不变；不因正文或 wire role 相同推断角色

#### Scenario: 重复派发同一项自动任务
- **WHEN** Goal 推进、自动化派发或委派携带同一业务身份重试
- **THEN** 目标 Thread 返回原 Turn、非用户任务根和初始执行；队列中只有一项任务，历史不生成用户消息

#### Scenario: 任务结果后继续用户对话

- **WHEN** U1 后实际执行一项内部触发的任务 Turn T，其完成正文和工具结果已提交，随后领取普通消息 U2
- **THEN** U2 的请求保留 T 的根及应保留的工具配对和结果；在模型投影与 ToolSet 不变且没有真实重建时，原前缀逐字节相同，后提交的有效响应先补齐再追加 U2，不创建通知消费 epoch

#### Scenario: 准入或封存回执丢失

- **WHEN** 原任务 acceptance 或可精确重试的请求 seal 已提交，调用方未收到回执后按原身份恢复
- **THEN** 复用各自已提交的 Turn／初始 execution 或原封存请求，不重选历史通知或补写新确认；模型结果未知时仍按既有安全重试边界处理，不据此重发

### Requirement: main thread 与 durable child thread 必须支持真实的多任务协作模型

系统 SHALL 将每个 Session 的 main thread 作为默认用户任务和长期用户上下文入口，并允许用户使用不同 Session 的 main thread分别承担 Git 管理、代码分析、实施或报告汇总等独立任务。需要独立上下文时，系统 SHALL 支持在同一 Session 内显式创建 durable child thread；自动委派按原 owner 接受独立任务；child thread MUST 复用与 main thread相同的消息、执行、checkpoint、历史和恢复合同，但使用显式、可审计的能力配置。当前 child thread MUST 禁用 Goal，Goal 的 Session 默认入口 MUST 只定位 main thread。

child thread MUST 拥有独立 Turn、item、history、active view和执行状态。系统不得为方便委派而把完整 main-thread history隐式复制到 child，也不得把 child原始历史合并回 main；委派输入只能包含明确选择的任务 seed、引用和能力信息，完成汇报必须保留 parent/child thread、delegation、source execution/item provenance。Composer 向 child 发送使用同一队首消费合同：开轮时创建 child-local 用户根，补充时只向该 child 的目标 Turn 追加非 root 输入。独立委派任务保存 child-local 任务根；精确 steer 保持原阶段和权限合同。上述操作保持 main history 与原 Goal 状态。

每个SessionThread MUST持久化独立`ThreadExecutionQueue`。其唯一控制存储为该 Thread rollout SQLite，禁止以 Session pending JSON 或内存 dequeue 作为第二权威。对话 queue entry 与任务 acceptance（初始）或原 Turn 的 execution_admission（恢复）MUST 使用同一事务和原 admission commit cursor，不再另分配平行的 admission journal。可切换的 Composer 待发项在同一 rollout owner 内只持久保存已接受输入和队列事实；没有预建的 Turn 或 execution。仅发布通知和独立派生不进入此队列。领取至任务启动期间保留 durable claim，backend 重启先证明旧 holder 不再持有执行权，再按原身份继续或按既有 execution-lost 合同收敛；不能在 create_task 前删除唯一待执行事实。对话任务的新 execution（包括用户发送、委派和业务触发）按实际任务准入或恢复在 owner 事务中分配不可重排的 thread-local`admission_ordinal`及幂等identity；独立任务 acceptance 立即持久化自己的 Turn/root/initial execution及不可重排的准入 Turn ordinal，busy thread 上的新 root/seed 使用 queued visibility；领取时才给有效 view 成员确定 view-local `logical_turn_ordinal`。每个active execution MUST冻结`ExecutionContextFence(admission_ordinal, logical_turn_ordinal, admitted_view_revision, execution_id)`及默认Turn级`ResourceActivationSnapshot`；后续model-call plan只能包含fence之前已可见history及当前execution因果产生的assistant/tool事实和按 execution-steering 合同已应用的非 root 用户输入；准备按原执行控制及用户队首合同临时纳入候选：精确 steer 的单条限制不限制 Composer 连续补充前缀。所有候选只在同一 seal 事务转为 applied 后成为可发送选集，有队列的执行必须按现有 `dispatch_order` 排除未领取或后领取的 root、entry-scoped seed/notice 和 execution，不得仅以 `causal_admission_ordinal` 判断其对活动历史的先后。fence不得让独立ambient source的新revision丢失：文件/Skill/team revision仍由ResourceRegistry异步发布，但默认`turn`边界只在execution取得active slot时冻结一次，当前Turn后续tool-loop不得漂移；只有resource kind显式配置`model_call`时，后续model-call preparation才可从Registry内存snapshot激活新revision。两条路径都不得在请求阶段读取源。当前execution在未来root之后物理append的item仍按Turn因果/plan ordinal排在未来Turn前，`item_sequence`不得作为model/history全局排序替代。

同一thread任意时刻至多一个active root execution，其余保持runnable/pending，按 session-fifo-message-delivery 的持久调度位置及普通用户消息优先规则准入；默认顺序沿各自既有入队顺序；显式重排不改原接受或已存在的 admission identity。workspace容量调度只能延迟、不能越过合法队首。前一execution终态后，owner MUST 按 session-fifo-message-delivery 的队首策略核验合法派发边界，再在同一事务激活下一entry、推进其visibility并冻结新fence，完成后才允许before-model和seal；不得让queued root提前进入旧execution。取消／失败保留原序号、终态队列事实和已经存在的 Turn record，不得删除后重排；未领取的 Composer 项不生成 cancelled Turn，已有独立任务 Turn 未开始即取消时按原合同保持可审计且不调用 Provider。属于现有execution的tool result、provider callback或resume signal必须绑定原execution并由generation fence提交，不能伪装成新queue entry；显式interrupt/cancel是控制操作，不是高优先级插队。不同thread拥有独立active slot，sibling child和其它Session可以并行。Session 查询只聚合已发布 Thread 的控制投影；主窗口主聊天与显式 thread 查询保持原精确范围，policy/取消继续核快照 precondition，不以 Session 聚合展示顺序改变各 Thread FIFO。fork 只保留来源历史事实，不复制或恢复来源 queue/claim/Job；目标后继输入建立自己的新 entry。

已明确要求独立运行、不能改为补充的任务入口 MUST 在返回 accepted/queued 回执前，经唯一 acceptance owner 提交 Turn、不可变 root 和 initial execution；Runner MUST 只核验并消费同一 acceptance，MUST NOT 将首次持久化延迟到执行启动。queued Turn MUST 立即可由 history API 读取，但 MUST NOT 提前占用 active slot、启动 checkpoint 或冻结资源激活 snapshot。Composer 入队回执只要求其提交、消息、队列和目标 Thread 身份；成功入队不生成历史 Turn。未领取时复用原策略、重排和撤回；正文、附件编辑 API、DTO 和 Web 入口 MUST 保持下线，不复活兼容接口或新增撤回再接受链路。修改方式或位置不改原 identity／入队序号、正文或附件。

pending queue 持久记录 MUST 只保必要调度字段、policy/原序号及已接受输入的引用，MUST NOT 保存 raw 正文、附件镜像或参与正文权威判定。独立任务根与原 Turn 恢复引用在入队前由各自 owner 冻结。Runtime MUST 只核验并消费已提交输入；Runtime、恢复与公开 queued DTO MUST 经原 canonical/admission input projection 读取正文和附件，不得保 user/internal 两套正文存储。队列引用与原 owner 已冻结的用户输入或已提交的独立 root／admission 共同满足内容持久化合同。旧开发期未受支持的队列格式不兼容、不回填；历史 pending v5 不因保留迁移入口就成为当前目标的受支持来源。只有已登记支持来源及目标的转换，才可由显式一次性入口逐 Thread 验证原 canonical/admission identity、顺序与 hash 后幂等导入，全部验证并提交成功后才删除原 JSON；未登记到当前目标的转换必须在写入前明确拒绝并保留原件，启动检查不能隐式执行离线导入，正常 runtime 不双读。任何缺失或冲突 MUST 保留原件并明确失败，不得用 raw 请求、猜测的顺序或空正文继续执行。

`ExecutionContextFence` 的准入身份 SHALL 复用同一 thread `storage_commits` owner 的唯一 `acceptance` / `execution_admission` 提交。owner MUST 按完整 admission identity 解析并冻结该提交的 `commit_id` 为可不连续的 admission cursor/ordinal；FIFO 准入与 canonical/checkpoint/closure/sealed assembly 选择 MUST 消费同一 typed fence。有调度队列的执行 MUST 以实际领取顺序排除未来执行，即使其准入编号较早；已有效的前序执行不得因准入编号较大而排除。当前 execution 随后产生的 tool/final 及按原 activation 合同生效的独立 ambient/resource revision 仍可选入。该 cursor MUST NOT 作为 context 的排序依据；缺失、重复或 identity 冲突 MUST 明确失败，不得从 item_sequence、时间戳或当前 view 推断，也不得新增平行 admission journal。

delegated child 的初始 execution 绑定 MUST 由生产提供真实 thread binder：worker MUST 只消费 `session-control.sqlite` 的持久状态索引，经 claim + `pending -> bound` CAS 幂等推进，并在 backend 重启后按同一 admission/claim identity 补齐全部未绑定 intent。缺少 binder 或 binder 无法绑定 identity 时，intent MUST NOT 永久停留 `pending`：系统 MUST 可观测地 fail-closed 报告 `unavailable`（含具体 admission identity 与原因），MUST NOT 静默停留、MUST NOT 把 intent 标成 `bound`、MUST NOT 以任何占位或伪造 execution 掩盖缺口。

#### Scenario: 多个 Session main thread 承担不同长期任务

- **WHEN** 用户分别在 Git 管理、代码分析和实施 Session中持续对话
- **THEN** 每个 Session默认消息、Goal、历史和执行只进入自己的 main thread；任一 Session的上下文、队列或状态不得隐式成为另一个 Session的上下文或协作状态

#### Scenario: 显式创建可恢复 child thread

- **WHEN** 用户通过现有产品入口创建需要多轮、可恢复、可查看的独立 child thread
- **THEN** 同一 Session 内产生独立 durable Thread，按明确初始化意图选择 seed 或引用，有独立任务 seed 时提交目标 child 的首个 Turn，不隐式复制 main 历史或创建 main Turn；没有独立任务输入时只创建 Thread

#### Scenario: 用户直接向 child thread 对话

- **WHEN** 用户打开一个 durable child thread并直接发送消息
- **THEN** 系统在该 child thread中创建正常 user Turn并按同一执行合同运行；该 thread保持 Goal disabled，main thread默认历史和当前执行不被替换或合并

#### Scenario: active child 收到用户新消息

- **WHEN**delegated child已有active execution，用户从右侧侧边栏向同一child发送真实消息，同时sibling child也有可运行工作
- **THEN**普通用户消息立即持久入队并取得原队列身份，DOM 显示 queued；前一 execution 的后续请求和历史不含该输入。只有前一执行终态、该项成为合法队首之后才原子确定 Turn／根／执行并启动。sibling child 不共享 active slot 且可并行

#### Scenario: queued root 之后提交的旧 execution 结果仍保持因果顺序

- **WHEN**已绑定的独立任务 Turn B 排队并已有较早的物理 item sequence，而 active Turn A 随后提交 tool result 和 final item
- **THEN**A的model context与历史仍按A root→A tool/final完整排序，B只在A终态后进入下一execution；storage sequence只作append坐标，不得使B正文泄露给A或把A结果显示到B之后

#### Scenario: queued 回执确认持久输入而非历史 Turn

- **WHEN** 真实 HTTP 消息入口在同一 child 的 active tool-loop 期间接受第二条用户消息，并返回 queued 回执
- **THEN** 按原操作可确认唯一持久队列输入；历史不出现尚未创建的 Turn，第一条 execution 的后续请求排除该普通输入。相同 key/payload 的重试返回原接受事实；只有合法开轮才分配 Turn 和 execution

#### Scenario: 排队控制不改写已接受输入

- **WHEN** 用户查看 queued 消息、修改其 policy 或删除尚未消费的消息
- **THEN** 产品不提供正文、附件编辑入口或旧编辑 API；方式修改保持 identity／入队序号；撤回尚未领取的用户消息保留可对账结果，不创建 Turn 或调用 Provider，其余消息顺序不变。撤回已绑定的未启动独立任务则保留该任务的 cancelled 历史

#### Scenario: queue admission 崩溃恢复不重排

- **WHEN**进程在queue entry提交后、active slot claim后或execution启动后退出
- **THEN**未领取的 Composer 输入以原输入及队列身份复现，不分配新执行；已领取的执行按原 admission、claim 和 generation 合同恢复或收敛，不越过按既有策略排在前面的合法队首。历史 callback 只能回到原 execution，不扩大外部操作重放保证

#### Scenario: 已加载调度器发现未派发的新 acceptance

- **WHEN** 同一 Thread 已有运行任务，后续用户消息提交入队后请求断开，尚未消费
- **THEN** 明确的启动恢复或只读 pending 查询从 SQLite 发现原 entry，保持其原 identity 和调度位置；查询只刷新镜像，不领取或启动，原运行 Job、claim 与 task 不被替换或重启

#### Scenario: 活 execution holder 阻止第二 runtime 就绪

- **WHEN** 启动恢复发现原进程仍持有 Thread execution 的 OS holder
- **THEN** 新 runtime 在服务就绪前明确失败，报告逻辑 owner 和 Job；不得跳过该 entry 后继续服务。原进程退出后，重启沿原 admission 和 generation fence 恢复

#### Scenario: 旧 active 缺冻结队列输入时拒绝升级运行

- **WHEN** 当前 owner 的未结算 execution 缺少持久执行队列输入，且受支持的显式旧 pending 导入不能提供该输入
- **THEN** 正常调度明确拒绝，要求在旧 runtime 先结算再升级；不得从 Trace 或当前配置猜补输入，也不得把旧 active 当成空队列。历史只读、显式迁移与 fork 历史的来源 owner 解析保持各自职责

#### Scenario: 删除排空覆盖已经接受但尚未启动的任务

- **WHEN** Session 已进入 deleting，存在活动执行、尚未装载的待发输入以及已接受但未启动的独立任务
- **THEN** 删除 owner 按精确 Session catalog 枚举全部 Thread 并结算原队列，不能借用隐藏 deleting 节点的全局列表；以权威持久队列逐项结算，包括尚无 Job 或 Turn 的用户输入。已在准备中的候选按生命周期准入与封存排序；删除先关闭准入则不能再应用候选。结算全部提交后才取消并等待活动执行；后续落盘失败时保持已提交项终态及剩余 FIFO 的可重试状态

#### Scenario: 缺 binder 时初始 execution 不得静默滞留 pending

- **WHEN**已发布的 durable child 拥有初始 execution intent，但生产未提供可用的真实 thread binder
- **THEN**worker 可观测地 fail-closed 报告 `unavailable` 并保留 intent 为可恢复的 `pending`，MUST NOT 将 intent 标成 `bound`、MUST NOT 启动占位/伪造 execution、MUST NOT 静默停留在 pending；后端重启后以同一 identity 重试，补齐 binder 时同一 intent 至多绑定一次

#### Scenario: 当前执行应用非 root 补充输入

- **WHEN** 当前 execution E 采用合格的队首补充前缀或精确 steer，并成功封存
- **THEN** E 原 fence、admission 和 Turn root 不变。候选必须在同一 seal 事务转为 applied，选集包含实际采用的独立 item 引用；后到普通输入及其它 pending／not_applied 输入仍被排除，不分配新 admission 或另一执行
