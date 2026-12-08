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

系统 SHALL 在接受独立对话任务时创建或找回 `TurnRecord`，持久记录 `turn_id`、thread-local 不可重排的 `turn_ordinal`、acceptance 关系、`root_input_item_id` 与物理序号、`initial_execution_id`、可空的 `last_execution_id`、`final_item_id`、原 source branch 和状态。根为真实用户产生的 `user_input`，或原业务 owner 提交的 `task_input`。后者使用闭合的结构化 payload，保留 typed 触发来源、稳定来源引用和冻结输入；受保护正文只供有权的运行和封存读取，Web 仅取得安全来源摘要。来源和归属不从 wire role、内容、时间、物理邻接或模型请求推断。显式 steer 保留为原 Turn 的非根用户输入。

首次 acceptance SHALL 将根、Turn、初始执行与队列项原子发布。同一派发重试复用原 acceptance。确认完成或不可恢复的 Turn 后续再处理时使用新的任务身份和真实来源关系。

对话 Turn 的首次领取 MUST 在同一 owner 提交权威消费顺序并发布任务根的有效上下文位置。准入只保存原任务身份、冻结输入及已有因果关系，领取不枚举已处理通知或历史执行输出，也不保存旧通知排除选集。挂起、重排和未领取撤回沿既有队列合同。

已合法进入模型上下文的对话输入和其后按协议有效的输出 SHALL 在同一活动 lineage 继续保留，不因任务完成、下一次 acceptance 是用户／自动任务或隶属不同 execution 而删除。无真正重建时，后继请求复用原模型可见连续前缀，按实际领取及提交顺序补齐已完成的有效尾部，再追加新输入。真实压缩、回退、能力变化和内容授权边界继续按原合同。

#### Scenario: 普通用户消息开启新 Turn

- **WHEN** 一条普通用户消息经 acceptance 被接受并准备进入 AgentLoop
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

- **WHEN** 可 steer 的活动执行接受显式 steer
- **THEN** 保存独立非 root user_input，原 root、accepted ingress、acceptance 和 initial execution 保持不变；普通发送仍创建独立 Turn，不能因正文或 wire role 相同误判为 steer

#### Scenario: 重复派发同一项自动任务
- **WHEN** Goal 推进、自动化派发或委派携带同一业务身份重试
- **THEN** 目标 Thread 返回原 Turn、非用户任务根和初始执行；队列中只有一项任务，历史不生成用户消息

#### Scenario: 任务结果后继续用户对话

- **WHEN** U1 后实际执行一项内部触发的任务 Turn T，其完成正文和工具结果已提交，随后领取普通消息 U2
- **THEN** U2 的请求保留 T 的根及应保留的工具配对和结果；在模型投影与 ToolSet 不变且没有真实重建时，原前缀逐字节相同，后提交的有效响应先补齐再追加 U2，不创建通知消费 epoch

#### Scenario: 准入或封存回执丢失

- **WHEN** 原任务 acceptance 或可精确重试的请求 seal 已提交，调用方未收到回执后按原身份恢复
- **THEN** 复用各自已提交的 Turn／初始 execution 或原封存请求，不重选历史通知或补写新确认；模型结果未知时仍按既有安全重试边界处理，不据此重发

### Requirement: 执行准入按实际 Turn 与派生业务关系持久化

每次执行 SHALL 在目标 Thread 以独立 `execution_id` 和稳定准入 key 持久登记。对话执行使用 `turn` origin，引用该 owner 已接受的 Turn 与 acceptance；恢复按状态合同提交新 execution，沿用原根和 acceptance。不向来源对话提交输入／输出的独立派生使用 `internal` origin，`turn_id` 与用户 ingress 均为空，源 Turn 通过 provenance 引用。execution、Job、Turn、准入 key 或冻结 preimage 关系冲突时须明确失败。运行只消费原绑定，缺失时不启动 Provider。

带冻结 seed 的初始执行 SHALL 用 intent 已冻结的 execution ID、Job ID、creation identity 和 key 在目标 Thread 取得同一个 task acceptance，之后才登记 intent 已绑定。重复领取或回执丢失通过该 key 找回原绑定。seed 仍由原 owner 保存，Turn 保存其冻结引用及安全展示。Goal、自动化、协作和回报的业务幂等、能力与控制 revision 由原业务 owner 判定，接收 Thread 负责自己的 admission。

新对话执行不得以无 Turn 的 notice 作为根。仅通知走原发布 owner，不启任务；与原执行有明确关系的控制提示沿该执行的恢复或请求边界。回报作为通知、原任务恢复输入或独立任务根时各有一项精确的交付关系。只有明确等待的任务可以接收原关系的恢复输入。已结算 Turn 不因回执再次激活。

`generated_session_result` 作为通知时 MUST 使用原闭合 `RuntimeNoticePayload`；作为任务触发时保留等价的冻结输入、安全显示与 provenance 分离。私有 prompt 与分支原文只在有权的执行及封存入口使用，历史只读取安全 `display_part` 和允许的 typed source session/thread、delegation、execution、Item 引用。正文、附件顺序和展示均纳入内容完整性校验。

带附件的任务输入或通知 MUST 在同一冻结 payload 中保存成对非空的 `attachments` 与 `attachment_blocks`，并将它们纳入内容完整性校验；对话任务 acceptance 以该输入确定准入 preimage，纯发布按原来源提交冻结引用，不创建 execution 或准入 preimage。refs 只含逻辑附件 URI、可选名称和 MIME，生成块必须绑定同一引用的 manifest/preview，manifest 顺序与附件列表一致，preview 跟随所属 manifest。MUST NOT 复制原始 prompt 到附件块、保存裸附件 data_url/物理 locator/实时预览地址或从私有文字扫描引用。重复引用按有序使用保留。图片预览和视频帧复用既有用户消息的冻结规则，恢复与重入 MUST NOT 读取当前资源重新生成历史内容。隐藏内部 kind 可在有附件时省略 display_part，但 MUST 保持注册的隐藏策略；仅有 seed/reference 的派生准入 MUST 拒绝未在冻结计划中声明的额外附件。首次 canonical 提交 MUST 将这些引用登记到既有 item_resource_references，供 fork、view membership 与后续 pin 结算使用，不建立第二套正文或使用事实。

#### Scenario: 任务附件冷读与 Provider 编码保持一致

- **WHEN** 内部结果回报或隐藏会话通信需要目标 Thread 对话执行，经真实任务 acceptance 附带文本或图片附件，随后 checkpoint 消费、关闭重开 Saver 并封存请求
- **THEN** 原始 XML、附件身份/顺序、生成块及 content hash 保持不变；Chat Completions 与 Responses 分别按自己的普通用户内容协议编码；同 acceptance 重入不重建预览，正文或附件漂移明确冲突，canonical 使用索引包含任务根的精确 item identity；展示只返回安全文案及独立引用，不泄露私有正文或媒体块

#### Scenario: 内部生成结果绑定到目标 thread

- **WHEN** durable child 为其目标 thread 生成 `generated_session_result` 回报
- **THEN** 业务要求独立处理时，接收 Thread 在同一 acceptance 提交 task_input、Turn、队列及初始执行；仅通知时保留安全展示；继续未完成工作时只能交付到已登记的等待目标。三者都保留真实来源
- **AND** 发生模型执行时，Provider、checkpoint、输出和结算沿目标 execution 的真实绑定，来源只用于追溯

#### Scenario: 内部 execution 缺少显式 binding

- **WHEN** StepRunner 或 provider/checkpoint/failure-finalization 路径无法取得目标 `(session_id, thread_id)` 的 internal `ExecutionAdmission`
- **THEN** 系统显式 fail closed，不启动 Provider、不创建 placeholder Turn/root，也不从 source Turn、物理邻接或调用栈推断 admission

#### Scenario: 老的内部执行不伪造对话根

- **WHEN** 读取已保存的无 Turn 执行或消费记录，或收到旧无 Turn 任务的继续请求
- **THEN** 历史仍归原 owner，已封存请求保持不变；既有任务／工具恢复规则能确定可继续的独立业务工作时只用正常任务准入、显式关联前序执行，不重新投递旧操作。独立派生不进入主队列恢复；缺少安全依据时明确报告，不补造旧 Turn 或重新选择私有输出

### Requirement: 缓存保持型 source overlay 必须保留稳定基线与增量

对于已经进入某次 sealed request 的 workspace instruction、skill metadata/body 或其它可变 runtime source，系统 SHALL 以 source revision/hash 建立缓存保持型 overlay。首次已应用的完整 revision 是 `base_ref`；后续 revision 只能追加有序 `delta_ref`，每个 delta 必须记录 `from_revision`、`to_revision`、diff algorithm/version、diff hash、source reference、`source_overlay_epoch` 和稳定幂等键。`ContextRequestPlan` MUST 分别携带 `history_view_revision` 与 `source_overlay_epoch`，并同时携带 base 与 delta refs；projector 先保留稳定 base、再按 revision 顺序编码 delta。middleware 不得通过编辑既有 LangChain message、system prompt 或 canonical base item 实现该行为。

每个 `included=true` 的 `base_ref`/`delta_ref` 都必须展开为完整的 source integrity manifest，而不是只保存 ref 字符串：至少包括 `source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、assembly-bound `contribution_id`/`contribution_ordinal` 和 plan-bound `plan_ordinal`。`contribution_id` 必须唯一解析对应的 `ContextContribution`，不能由 overlay ref、detail_ref 或 ordinal 推断。optional overlay omission 仍保留 tagged ref、plan ordinal、omission/loss、availability 和可得 source identity，但 contribution_id、detail、正文 length/hash 与 contribution ordinal 可以 null/未分配，且不得被应用为 delta；若 omitted entry 保留 contribution_id，必须与 manifest 一致。base 的 hash/length 覆盖完整 source body；included delta 的 `diff_hash` 覆盖规范化 diff body，同时另有其 source body `content_hash`/length，`from_revision`/`to_revision` 必须与 source revision chain 相接。included manifest 缺失或与 sealed snapshot 不一致，恢复必须返回 `source-mismatch`/`detail-unavailable`；omitted entry 只恢复 omission/loss metadata，均不得读取当前文件猜测 overlay。

需要跨 checkpoint 或后续请求恢复的 delta MUST 追加为 `semantic_kind=runtime_notice`、`turn_scope=ambient`、`payload_kind=structured_content` 的 canonical item，并通过 `supersedes`/`materializes` relation 连接 source revision；只对当前 request 有效的 delta 可以保持 request-only，不能因此伪造 canonical item。overlay item 不得成为 Turn root/member，也不能因 wire role 为 `user` 而改变 Turn 顺序。多次 source change 必须形成 `A(base) -> B(delta) -> C(delta)` 的可恢复链，不得把 C 的 diff 错当作 A 的完整内容。

同一`prefix_epoch`内的replay、branch/view读取、checkpoint restore和普通source edit MUST完整继承按 context-injection-lifecycle 选定的合格父 assembly 连续前缀的 wire bytes，并且只能在尾部追加新的canonical/source item。source/root重建边界仍为首次组装、实际compaction、rewind重建和Provider可见ToolSet hard rebase；真实路由选择不同Provider profile可建立`provider_changed` epoch，仅重投影既有冻结root/frame，保留正文、role、source身份/revision和顺序，不构成source/root重建或restore边界；未授权profile漂移仍须拒绝。所有新请求的前缀变更由原 applied owner 管理。新的领取、完成或通知不单独触发源重建；仅把真实 rewind／compaction 识别为 source restore boundary，不以历史通知消费事实代替 source cut。`overlay_materialized`只允许发生在source/root重建边界。rewind/compaction可先提交view和`PendingPrefixEpochTransition`，但pending记录没有wire bytes且不是applied epoch。rewind目标checkpoint若仍保留tracked registration但最新已注入revision已被移出active view，下一次真正model-call preparation必须从activation coordinator冻结的ResourceRegistry内存snapshot取得当前published revision，持久化完整恢复事实并与首个新epochassembly和source transition消费原子提交；只有source owner typed `root_placement=root_eligible`且实际重建新epoch时才能把有效状态合并新root，`tail_only`仍为独立user-role item。snapshot不可用时保留view/transition但不产生半item或dispatch，且不得读文件、网络或其它provider。snapshot/untracked不自动恢复。普通source edit只追加delta。source base/detail不可恢复、source删除或source detail读取授权变化、revision/hash mismatch、Provider/projector profile不兼容或required detail缺失必须返回invalid/mismatch并阻止dispatch，不能用当前source静默重建旧request或以显式refresh暗中改写前缀。Gateway federation operation policy不属于source读取授权，也不参加该reconciliation。

每次会改变运行时上下文的操作都必须比较 history view 与 source overlay 两类状态，并形成 reconciliation outcome：`history_view_changed`、`overlay_reused`、`delta_appended`、`overlay_materialized` 或 `overlay_invalid`，同时记录 `prefix_epoch_reason`。只有合法 source/root 重建边界内的 `overlay_materialized` 才能改变 source base。source 不可读、source detail读取授权改变、revision/hash mismatch 或 detail 缺失时，系统必须显式返回 source-mismatch/detail-unavailable，不能用当前 source 静默重建旧 request。

#### Scenario: `AGENTS.md` 变化不破坏稳定缓存前缀

- **WHEN** request A 已使用并 seal 了 `AGENTS.md` 的 revision A，随后文件变为 revision B
- **THEN** 下一次普通 request 继续引用 A 作为 base，并追加带 A→B provenance 的 delta；不得直接把 system base 替换为 B，也不得把未标注来源的 `HumanMessage` 当作 delta

#### Scenario: rewind 到 diff 之前恢复 tracked source 的当前完整 revision

- **WHEN** source overlay 已有 `A(base) + A→B(delta)`，用户 rewind 到不包含最新已注入 revision 的较早 history view，且目标 checkpoint仍保留tracked registration
- **THEN** rewind先提交view/pending transition；下一次真正model-call preparation从冻结的Registry activation snapshot取得published revision B，并把恢复事实、新source overlay epoch、首个rewind prefix epoch assembly与transition消费原子提交；`root_eligible`可在新epoch合并新root，`tail_only`仍是独立user-role item；不得读取当前文件、越过rewind cutoff重新注入旧A→B delta，snapshot/untracked也不得自动恢复

#### Scenario: 非 rewind 的只读 history view 不物化 source base

- **WHEN** history projection、history-prefix read或checkpoint restore只读取既有canonical history选择，且未执行compaction、rewind重建或ToolSet hard rebase
- **THEN** 系统不得新建prefix epoch或物化source；若需要继续dispatch，只能精确复用已提交source overlay与wire prefix

#### Scenario: source overlay 失效必须失败关闭

- **WHEN** source base/detail 缺失、source 不可读、revision/hash 不匹配，或 Provider/projector profile 与既有 prefix 不兼容且既无实际路由选择授权也无合法重建边界
- **THEN** reconciliation返回`overlay_invalid`或明确的source/detail/stable-prefix错误并阻止dispatch；不得读取当前文件后返回`overlay_materialized`

#### Scenario: 多次变化保留有序 delta 链

- **WHEN** 在物化前 source 依次从 A 变为 B、再变为 C
- **THEN** plan 保留 A base、A→B 和 B→C 两个有序 delta，使用每个 delta 的稳定幂等键；重启后可以按引用恢复到 C，而不要求重新读取当前文件

#### Scenario: source overlay 只在合法新 prefix epoch 物化

- **WHEN** 首次组装、实际compaction、rewind重建或ToolSet hard rebase已建立合法新prefix epoch，并且该边界的reconciliation决定以activation snapshot中已发布的tracked revision C替代可见base+delta链
- **THEN** 系统创建以C为完整base的新`source_overlay_epoch`；`root_eligible`可按owner声明合并到唯一新root，`tail_only`保留独立user-role item。旧A base与增量只作为不可变审计记录，不在新active plan中重复应用，也不修复或伪造旧sealed assembly

#### Scenario: source 未进入 request 时不制造 diff

- **WHEN** workspace skill 的 `SKILL.md` 在当前 request 中从未被加载或使用，随后只发生 body 变化
- **THEN** 系统不为该未使用 source 额外注入 delta；只有已进入 request 的 skill metadata/body 才建立 base/delta lineage

#### Scenario: source 详情不可用时显式失败

- **WHEN** overlay 需要的 source revision/detail 被删除、越权或 hash 校验失败
- **THEN** 普通历史仍可读取已提交 canonical item 和安全 provenance，但 exact replay/依赖该 overlay 的新 assembly 返回明确的 source-mismatch 或 detail-unavailable，不静默使用当前 source

### Requirement: 历史 view 变化与运行时 source 变化必须独立重协调

系统 SHALL 将一次运行时上下文表示为相互独立的 `history_view_revision`、`source_overlay_epoch`、source revision set、`ToolSetSnapshot`/Provider-projector assembly policy snapshot、`prefix_epoch`/reason 和 assembly identity。rewind、replay、fork、checkpoint restore、compaction、source edit、skill/environment 变化、tool schema/可见性/执行policy变化以及附件上下文可用性变化等会影响有效上下文的操作，必须在下一次 Provider dispatch 前通过统一的 `ContextReconciliation` 比较上一份已提交 snapshot 与当前状态，并生成明确 outcome：`history_view_changed`、`overlay_reused`、`delta_appended`、`overlay_materialized` 或 `overlay_invalid`。首次组装、实际 compaction、rewind 重建和 ToolSet hard rebase 可建立来源/root 重建 epoch；实际模型路由选择不同 profile 时可建立 `provider_changed` epoch，仅重投影仍合格的冻结内容，不刷新来源或重编 root。其它变化 MUST 保留合格父前缀的既有 wire bytes 并尾部追加或按既有协议／权限边界显式失败；新 Turn、任务结束或内部通知已经用过不构成重建理由。source/ToolSet/Provider-projector assembly policy变化不得伪装成普通history message或隐式创建Turn。Gateway federation operation policy明确排除在该表示与reconciliation之外：它不修改ToolSet、assembly或prefix，只在discovery/send/read/wait/transit等实际操作边界读取最新revision。reconciliation未完成或返回invalid时不得发起Provider request。

#### Scenario: rewind 创建显式重建 epoch

- **WHEN** rewind 隐藏canonical history尾部并重建active view
- **THEN** rewind事务推进`history_view_revision`并登记pending rewind transition；下一次model-call preparation才从冻结的Registry activation snapshot取得published revision并原子seal首个`epoch_reason=rewind`assembly，保留tracked registration但最新source revision已移出view时在同一事务持久化恢复事实；`root_eligible`可合并新root，`tail_only`仍独立user-role；snapshot/untracked不恢复且不读当前源

#### Scenario: 被 rewind 隐藏的 delta 不跨 cutoff 复活

- **WHEN** rewind 后A→B ambient delta不再属于active view，而registration仍为tracked
- **THEN** reconciliation用冻结的Registry activation snapshot中published revision恢复有效source状态；仅合法新epoch中`root_eligible`可合并新root，`tail_only`为独立user-role item；旧A→B只保留lineage/audit且不重新进入active plan。snapshot/untracked不恢复，不得读取当前文件补造revision

#### Scenario: 非文本上下文变化使用同一重协调边界

- **WHEN** Provider直接工具/信封schema、内部扩展target目录、环境状态、附件权限或 provider/projector capability 发生变化
- **THEN** 普通source与扩展工具指引变化只追加独立user-role delta；仅Provider可见ToolSet有效变化在safe boundary执行hard rebase，内部target目录变动不改变ToolSetRef/epoch；实际路由选择不同 Provider profile 时仅重投影冻结内容并封存 `provider_changed` epoch；其它会破坏已提交 wire prefix 的未授权 policy/profile 变化显式失败。assembly记录变化原因和hash，不把这些变化追加为真实用户/assistant history，也不在非法边界物化overlay

#### Scenario: 重协调失败阻止请求

- **WHEN** history view 已切换但 source revision、ToolSet assembly policy 或所需 detail 无法与上一份 snapshot 对齐
- **THEN** 系统返回 `overlay_invalid` 或对应 mismatch/detail-unavailable，保留旧 assembly 和 canonical history，不使用未重协调的混合上下文发起 Provider request

### Requirement: main thread 与 durable child thread 必须支持真实的多任务协作模型

系统 SHALL 将每个 Session 的 main thread 作为默认用户任务和长期用户上下文入口，并允许用户使用不同 Session 的 main thread分别承担 Git 管理、代码分析、实施或报告汇总等独立任务。需要独立上下文时，系统 SHALL 支持在同一 Session 内显式创建 durable child thread；自动委派按原 owner 接受独立任务；child thread MUST 复用与 main thread相同的消息、执行、checkpoint、历史和恢复合同，但使用显式、可审计的能力配置。当前 child thread MUST 禁用 Goal，Goal 的 Session 默认入口 MUST 只定位 main thread。

child thread MUST 拥有独立 Turn、item、history、active view和执行状态。系统不得为方便委派而把完整 main-thread history隐式复制到 child，也不得把 child原始历史合并回 main；委派输入只能包含明确选择的任务 seed、引用和能力信息，完成汇报必须保留 parent/child thread、delegation、source execution/item provenance。用户普通发送与独立委派任务都创建 child-local Turn，分别保存真实用户根和任务根；显式 steer 按同一任务 Turn、阶段和权限合同向该 child 的精确活动执行追加非 root 输入，保留 main history 与原 Goal 状态。

每个SessionThread MUST持久化独立`ThreadExecutionQueue`。其唯一控制存储为该 Thread rollout SQLite，禁止以 Session pending JSON 或内存 dequeue 作为第二权威。对话 queue entry 与任务 acceptance（初始）或原 Turn 的 execution_admission（恢复）MUST 使用同一事务和原 admission commit cursor，不再另分配平行的 admission journal。仅发布通知和独立派生不进入此队列。领取至任务启动期间保留 durable claim，backend 重启先证明旧 holder 不再持有执行权，再按原身份继续或按既有 execution-lost 合同收敛；不能在 create_task 前删除唯一待执行事实。对话任务的新 execution（包括用户发送、委派和业务触发）按实际任务准入或恢复在 owner 事务中分配不可重排的 thread-local`admission_ordinal`及幂等identity；独立任务 acceptance 立即持久化自己的 Turn/root/initial execution及不可重排的准入 Turn ordinal，busy thread 上的新 root/seed 使用 queued visibility；领取时才给有效 view 成员确定 view-local `logical_turn_ordinal`。每个active execution MUST冻结`ExecutionContextFence(admission_ordinal, logical_turn_ordinal, admitted_view_revision, execution_id)`及默认Turn级`ResourceActivationSnapshot`；后续model-call plan只能包含fence之前已可见history及当前execution因果产生的assistant/tool事实和按 execution-steering 合同已应用的非 root 用户输入；准备可临时加入一条同目标 pending 候选，但必须在同一 seal 事务转为 applied 后才成为可发送选集，有队列的执行必须按现有 `dispatch_order` 排除未领取或后领取的 root、entry-scoped seed/notice 和 execution，不得仅以 `causal_admission_ordinal` 判断其对活动历史的先后。fence不得让独立ambient source的新revision丢失：文件/Skill/team revision仍由ResourceRegistry异步发布，但默认`turn`边界只在execution取得active slot时冻结一次，当前Turn后续tool-loop不得漂移；只有resource kind显式配置`model_call`时，后续model-call preparation才可从Registry内存snapshot激活新revision。两条路径都不得在请求阶段读取源。当前execution在未来root之后物理append的item仍按Turn因果/plan ordinal排在未来Turn前，`item_sequence`不得作为model/history全局排序替代。

同一thread任意时刻至多一个active root execution，其余保持runnable/pending，按 session-fifo-message-delivery 的持久调度位置及普通用户消息优先规则准入；默认顺序沿原 admission ordinal，显式重排不改 admission identity。workspace容量调度只能延迟、不能越过合法队首。前一execution终态后，owner MUST 按 session-fifo-message-delivery 的队首策略核验合法派发边界，再在同一事务激活下一entry、推进其visibility并冻结新fence，完成后才允许before-model和seal；不得让queued root提前进入旧execution。取消/失败保留ordinal及terminal queue/Turn record，不得删除后重排；未开始即取消的已接受任务 Turn保持可审计cancelled且不调用Provider。属于现有execution的tool result、provider callback或resume signal必须绑定原execution并由generation fence提交，不能伪装成新queue entry；显式interrupt/cancel是控制操作，不是高优先级插队。不同thread拥有独立active slot，sibling child和其它Session可以并行。Session 查询只聚合已发布 Thread 的控制投影；主窗口主聊天与显式 thread 查询保持原精确范围，policy/取消继续核快照 precondition，不以 Session 聚合展示顺序改变各 Thread FIFO。fork 只保留来源历史事实，不复制或恢复来源 queue/claim/Job；目标后继输入建立自己的新 entry。

独立任务入口 MUST 在返回 accepted/queued 回执前，经唯一 acceptance owner 提交 Turn、不可变 root 和 initial execution；Runner MUST 只核验并消费同一 acceptance，MUST NOT 将首次持久化延迟到执行启动。queued Turn MUST 立即可由 history API 读取，但 MUST NOT 提前占用 active slot、启动 checkpoint 或冻结资源激活 snapshot。排队消息 SHALL 只保留 policy 设置和删除；正文、附件编辑 API、DTO 和 Web 入口 MUST 物理下线，不保留兼容接口，也不新增撤回再接受链路。policy 更新 MUST 保持原 identity/ordinal；删除 MUST 保留原 Turn/root/ordinal 及 cancelled 终态，不修改已接受的正文和附件。

pending queue 持久记录 MUST 只保必要调度字段、policy/原序号及已接受输入的引用，MUST NOT 保存 raw 正文、附件镜像或参与正文权威判定。独立任务根与原 Turn 恢复引用在入队前由各自 owner 冻结。Runtime MUST 只核验并消费已提交输入；Runtime、恢复与公开 queued DTO MUST 经原 canonical/admission input projection 读取正文和附件，不得保 user/internal 两套正文存储。队列引用与已提交 root/admission 共同满足内容持久化合同。旧开发期未受支持的队列格式不兼容、不回填；历史 pending v5 不因保留迁移入口就成为当前目标的受支持来源。只有已登记支持来源及目标的转换，才可由显式一次性入口逐 Thread 验证原 canonical/admission identity、顺序与 hash 后幂等导入，全部验证并提交成功后才删除原 JSON；未登记到当前目标的转换必须在写入前明确拒绝并保留原件，启动检查不能隐式执行离线导入，正常 runtime 不双读。任何缺失或冲突 MUST 保留原件并明确失败，不得用 raw 请求、猜测的顺序或空正文继续执行。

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
- **THEN**恢复按同一admission幂等identity和ordinal找回pending/active execution，至多启动一次且不越过按既有策略排在前面的合法队首；历史callback只能回到原execution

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
