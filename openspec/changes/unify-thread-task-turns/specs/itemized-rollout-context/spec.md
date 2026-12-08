## MODIFIED Requirements

### Requirement: Canonical item 具有稳定身份和语义顺序

`CanonicalItemRecord.status` 完整枚举固定为 `completed | partial | incomplete | cancelled | failed | unknown`，六者在 JSONL 中都表示终态；`completed` 表示 semantic item 的声明 payload 已完整收敛并可按 schema 正常投影，`partial` 表示截至中断/停止边界已持久化的完整 payload 快照但尚未达到正常语义完成边界；二者都只能写成一个 immutable JSONL item，不能把已提交的 `partial` 原地改成 `completed`。`open`、`active`、`running`、`draft` 和 `completed_empty` 只允许出现在内存 draft 或 assembly/Turn/control state，不能写入 canonical item。ItemDraft 只能从内部 `draft` 转移到上述六个终态之一；item 写入后不得更新、删除、覆盖、插入重排或改变 status。retry、resume、纠错必须追加新的 item identity，并用 `retry_of`/`resumes`/`supersedes` 关系连接旧 item；没有稳定 payload 的崩溃 draft 只能通过 control outcome 记录 execution lost，不能补造 `status=unknown` item。非 `completed` item 不得作为正常 final response；tool result 的已提交 payload 如果外部执行结果未确认，必须在其 typed payload 内使用 `tool_outcome=unknown` marker，且不可作为成功 replay input。`tool_outcome` 不是 `CanonicalItemRecord.status`，执行/控制记录的 outcome 也不得引入带 outcome 前缀的 unknown 状态别名。

系统 SHALL 将用户输入、非用户任务输入、assistant 输出、reasoning、tool call、tool result、需要持久化的 runtime notice、压缩摘要和未知 Provider 扩展表达为带 schema version 的 `CanonicalItemRecord`。v4 的必填核心字段必须非空且同时存在：`format_version=4`、`record_type=item`、`item_sequence`、`item_id`、`semantic_kind`、`payload_kind`、`status`、`producer_ref`、`payload`、`content_hash`、`created_at` 和 `extensions`；其中 `extensions` 至少是空 object，`producer_ref` 是单一完整 payload producer，`payload` 必须与 `payload_kind` 匹配。`turn_id`、`turn_scope`、`message_group_id`、`projection_group`、`projection_identity`、`tool_result_evidence`、`source_manifest` 和 `wire_role` 是按语义可空/可省略的 typed 关联或投影字段，不得被 reader 当成隐含默认值；v4 item-line 禁止通用 `metadata` 顶层字段。`semantic_kind` MUST 使用固定枚举 `user_input | task_input | assistant_output | reasoning | tool_call | tool_result | runtime_notice | compaction_summary | attachment | extension`，`payload_kind` MUST 使用完整枚举 `text | structured_content | tool_call | tool_result | summary | attachment_ref | opaque | extension`。不得同时使用含义重叠的通用 `kind` 作为 canonical 语义字段。`assistant_text` 和 `final_response` 是 projection，不是 `semantic_kind` 枚举值。只对当前请求生效的静态或动态 system context 不得因为最终使用了 system/developer wire role 就自动成为 canonical item。

`ProjectionGroup(ordinal,size,content_form)` 的 `content_form` 只能为 `str|list`；它在明确 `message_group_id` 下记录真实消息，要求 `size>=1`；单成员在自身payload不能表达原 `str|list` 形态时同样用它保留（如一次纯工具调用的空数组正文），避免还原为空字符串；已有独立流式block不强制补成完整消息组。多成员的 ordinal 从0连续覆盖至size-1，整组 owner、Turn／execution、producer 和原消息来源一致。组末 anchor 可以是该真实消息的最后一个 assistant_output、reasoning 或 tool_call 等合法语义成员，不以“末项必须为 tool_call”限制普通 assistant 消息。分组仅为原消息协议还原，不是另一份展示／选择集合；消息级 usage、终止原因和 message identity 按唯一归属保存，不能复制到所有成员重复计量。

`ItemProjectionIdentity` 中确有用途的原消息、ModelCall、Provider block／part 来源、`ToolResultEvidence` 的调用／回执身份和确认状态、`ItemSourceManifest` 的修订与保护状态 MUST 按 typed schema 校验；Provider part 不成为通用历史、操作或阅读锚点。缺身份时不得按正文、时间、邻接、item_id 或扩展猜测。`extensions` 继续只接受 namespaced versioned envelope，核心归属、选择、配对、确认、恢复与安全决策不得读取自由扩展 value；需要新决策时先更新唯一 typed 核心合同。正常 reader 只处理当前格式；已支持来源的转换归原离线 owner，不增加 metadata 双读、Part 别名或自动修复。

`turn_scope=turn_root` 必须有非空 `turn_id`，且只能用于该 Turn 唯一的 `user_input` 或 `task_input` 根；根以外有非空 `turn_id` 的 Item 必须使用 `turn_scope=turn_member`。反向地，任何非空 `turn_id` 都必须配合 `turn_root` 或 `turn_member`，不得出现 `turn_id != NULL` 且 `turn_scope=NULL`。`turn_scope=ambient` 或 `turn_scope=pending_next_turn` 必须 `turn_id=NULL`，不得进入普通 Turn member/root 集合；持久化的 pending runtime notice 必须是 `semantic_kind=runtime_notice` 且 `turn_scope=pending_next_turn`，request-only notice 不产生 CanonicalItemRecord。若 `turn_id`、`turn_scope`、`message_group_id` 均为 null，item 不属于任何 Turn，reader 不得从相邻 item、wire role 或 message group 推断归属；`message_group_id` 非空也不能改变 root/member/ambient 约束。

`payload_kind` 的完整枚举固定为 `text`、`structured_content`、`tool_call`、`tool_result`、`summary`、`attachment_ref`、`opaque` 和 `extension`：分别表示精确 Unicode 文本、已知 schema 的 JSON object/array、规范化工具调用、规范化工具结果、摘要结构、稳定附件引用、显式编码的不可解释/受保护值和扩展 envelope。`opaque` 必须带非空 encoding、value、provider 或 wire type、schema version；`extension` 必须带非空字符串 `extension_schema` 与 `extension_version`，其中 schema 是稳定 namespaced identifier、version 是该 schema 的显式版本值，另有 value 和 protection/encoding metadata。`semantic_kind=extension` 只能使用 `extension|opaque`；其它 semantic/payload 组合必须经过固定 compatibility table。v4 reader 遇未知 payload kind、缺 schema/version、非法 shape 或不支持的组合必须返回 format/schema recovery error，不得静默降级为空 payload、普通文本或 opaque；已知 extension 但无 handler 时可以保留 immutable raw/hash/offset 并标记 unsupported，但不能进入普通 context，必要来源则返回 `extension-unsupported`。

下表就是本 change 的唯一 semantic/payload/status compatibility matrix；它不是示意列表。每个 `semantic_kind` 的允许 payload、status 和 marker 规则均以表为准，未列出的组合一律在 JSONL durability barrier 前以 `item-schema-incompatible` 拒绝：

| `semantic_kind` | 允许的 `payload_kind` | 允许的 item `status` | 额外 marker/约束 |
|---|---|---|---|
| `user_input` | `text`, `structured_content` | `completed` | `turn_root` 必须是唯一 user root；不得有 `tool_outcome` |
| `task_input` | `structured_content` | `completed` | 仅作为非用户独立任务的唯一 `turn_root`；带冻结来源和安全展示部分 |
| `assistant_output` | `text`, `structured_content` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 只有 `completed` 可参与 finalization；不得有 `tool_outcome` |
| `reasoning` | `text`, `summary`, `opaque`, `extension` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | `opaque`/`extension` 必须有 protection/encoding metadata；不得作为 final item |
| `tool_call` | `tool_call`, `structured_content` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 必须有 tool invocation/call identity；不得用 `tool_outcome` 表示 call status |
| `tool_result` | `text`, `structured_content`, `tool_result`, `opaque`, `extension` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | text 的 call/result identity 与确认状态必须在 typed `tool_result_evidence`，其它 payload 按自身 typed schema 保存；未确认结果必须改用可承载 `tool_outcome=unknown` 的 typed payload，不能选 text；其它 status 只能省略 marker 或使用 `unknown`；只有 `status=completed` 且 `tool_outcome=success` 才可 replay |
| `runtime_notice` | `text`, `structured_content`, `opaque`, `extension` | `completed` | pending notice 必须使用 `pending_next_turn` 或 `ambient` scope；append 失败由 control outcome 记录，不补造 item；不得有 `tool_outcome` |
| `compaction_summary` | `summary`, `structured_content` | `completed` | 必须绑定 compaction/view revision；失败由 control outcome 记录，不补造 item；不得有 `tool_outcome` |
| `attachment` | `attachment_ref` | `completed` | payload 必须含稳定 ref、长度和 hash/availability；不得有 `tool_outcome` |
| `extension` | `extension`, `opaque` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 必须有非空 `extension_schema`/`extension_version` 和 protection metadata；自定义 outcome 只能是 namespaced 字段，核心不得解释 |

item `status` 只描述单个 canonical payload 的持久化/语义完成事实；`ExecutionRecord`、`ModelCallRecord`、assembly、storage commit 和控制记录的结果字段固定命名为 `outcome`，其值只能是独立的 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`，不得把 `ControlOutcome` 值写入 item status，也不得把 item 的 `unknown` 推导成 execution lost。`tool_outcome=success|failure|cancelled|unknown` 仅是 `tool_result` typed payload 的额外结果 marker；它不能出现在其它 semantic kind，也不能替代控制记录的 `outcome`。非法的 semantic/payload/status/marker 组合不写 JSONL、不写 catalog、不推进 offset；未知 semantic/payload kind 或非 namespaced marker 进入 format/schema recovery error，不能降级成 `opaque`、`unknown` 或普通文本。

#### Scenario: 混合模型输出保持 item 顺序

- **WHEN** 一次模型输出依次产生 reasoning、assistant output text 和 tool call
- **THEN** canonical history 保留可定位的 `reasoning`、`assistant_output` 和 `tool_call` item 及其相对顺序，历史 `assistant_text` 只作为 assistant output 的文本 projection，tool call 不被压入文本，reasoning 不被拼接为普通文本

#### Scenario: 重试不会复用错误的 item 身份

- **WHEN** 同一个 Turn 因业务校验重新发起第二次 model call
- **THEN** 第二次 call 使用新的 source/model-call identity 和新的 item identity，旧 call 的 item 保持不可变并可被 projection 标记为 intermediate 或 superseded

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

首次 acceptance MUST 在唯一 owner 的 `BEGIN IMMEDIATE` 事务内、追加 `root_input_item_id` 前，冻结 source/admission cut 之前的 head view 中可见、`display_only` 且 `context_selected` 的 head-internal `runtime_notice`。每个 notice entry 按该 view 的 `context_ordinal` 排序，保存 notice item ID、execution/admission identity、source branch/view identity 与 ordinal；同一 canonical internal execution/admission 中经 typed provenance 关联的私有 `assistant_output` 只保存按同一 view ordinal 排序且依 typed carrier supersession 规则筛出的 survivor item IDs，不得从正文、物理邻接或时间推断归属。不可变的规范化选集、cut 与 `selection_hash` 写入同一 `acceptance` commit metadata，hash 绑定所有身份及归属，但不保存私有正文。该选集表示本次任务请求必须排除的旧 internal notice 及其私有 response，不是可由 Runner 或 preparation 重选的当前 pending 列表。

相同 acceptance key 重放 MUST 读回原冻结值，即使 catalog、view membership、队列或 notice 状态已变化也不得重选；同 key 不同 payload 仍按既有 acceptance conflict 处理。任务 payload digest 与 admission payload hash 不含 notice 集合、私有输出 IDs、cut 或 selection hash。每个任务 acceptance 的 seal binding MUST 使用 `RuntimeNoticeAcceptanceRef(acceptance_commit_id, selection_hash)` 精确引用该 acceptance 的冻结选集，不复制选集或建立第二 ledger；即使没有 notice wire ref 需要移除，也必须绑定当前 acceptance 自己的 ref。

execution preparation MUST 按 acceptance 冻结集合与已应用的 notice 及私有输出 wire refs 求差；该消费判断独立于 CSM source `applied_revision`，也不取代 canonical `pending_next_turn`/`include_pending_notices` 查询。集合相同则复用当前 applied epoch；仅当必须移除已处理 notice 或其私有输出的旧 wire refs 时，才通过唯一 `context_epoch_transitions`/prefix-epoch applied owner 登记并消费 `runtime_notice_consumed` transition。queued acceptance B 即使与已消费 acceptance A 的选集相同，也必须在自己的 seal binding 上引用 B 的 `RuntimeNoticeAcceptanceRef`，继承当前 applied epoch，不创建第二条 transition 或消费确认。纯 `runtime_notice_consumed` row 的 source checkpoint、control sequence 与 canonical source-cut 字段 MUST 为空；若消费与真实 rewind/compaction 同 seal，保留该 transition 原有 source reason 和真实 source boundary 字段，只另挂 acceptance ref。

该 transition 只改变新 request 的 wire refs，不 claim/delete canonical item、不改 history view、`display_only` membership、`pending_next_turn` scope、source overlay、ToolSet 或旧 sealed snapshot；现有 source restore、checkpoint capture、fork/copy lineage consumers MUST 明确排除纯 `runtime_notice_consumed`，不能把它当作 rewind/compaction source boundary。`runtime_notice_consumed` 与 rewind/compaction 同时待应用时必须由同一 transition owner 提交并分别保留 notice consumption 与 source rebuild 两类原因事实，不新增第二 ledger。首次成功 seal MUST 在同一 SQLite 事务原子提交 assembly snapshot、prefix epoch 及 consumption confirmation；若同 seal 执行合法 CSM source restore，source owner 的 applied revision、source transition、assembly 和 notice consumption 也必须原子可见，但仍由各自唯一 owner 维护各自事实。seal 前失败不消费，冷恢复沿用 acceptance 冻结集合，seal 后取消不回滚。可恢复 owner MUST 保留原 acceptance 和冻结集合。尚可重新领取的执行沿原执行身份推进；已结算为 `execution_lost` 的可恢复 Turn 通过显式恢复创建新 execution。只有 canonical terminal cancel/failure 可放弃该 owner 的未 seal 消费权，后续独立 acceptance MUST NOT 接管或重选其冻结集合。

#### Scenario: 普通用户消息开启新 Turn

- **WHEN** 一条普通用户消息经 acceptance 被接受并准备进入 AgentLoop
- **THEN** 系统以 acceptance idempotency key 原子确定新的 `turn_id`、`turn_ordinal`、`root_input_item_id`、`source_branch_id` 和 `initial_execution_id`，再将用户 input item 纳入该 Turn；后续 assistant、tool 和持久化 runtime notice 通过明确关系加入，而不是重新猜测 Turn 起点

#### Scenario: acceptance 重放复用已冻结的 notice cut

- **WHEN** acceptance commit 已提交但 HTTP 回执丢失，重试前又出现新的 internal notice 或队列状态变化
- **THEN** 同 key 重试返回原 Turn/root/initial execution，并复用原 ordered notice IDs、execution/admission/source cut 与 selection hash；不重新选择 notice，任务 payload digest 和 admission payload hash 保持原语义

#### Scenario: notice 消费与首次 assembly seal 原子提交

- **WHEN** preparation 发现 acceptance 冻结集合要求从旧 sealed wire refs 移除已处理 internal notice，并成功 seal 新 assembly
- **THEN** 唯一 transition/applied owner 在同一 SQLite 事务提交新 assembly、epoch 与 notice consumption；seal 前失败只保留 acceptance 冻结事实，冷恢复使用同一集合；`runtime_notice_consumed` 不改变历史 view/source overlay/ToolSet，也不触发 fork/source restore

#### Scenario: 可恢复 owner 不转移 notice consumption

- **WHEN** notice consumption owner 对应的 execution 为 `unknown`/可恢复并在 dispatch、Job 启动或 HTTP cancel 请求后重启
- **THEN** queue 按 canonical execution outcome 恢复同一 acceptance owner 及冻结集合。尚可重新领取的执行沿原身份推进，已结算为 `execution_lost` 且可恢复的 Turn 显式恢复时使用新 execution；后续独立 acceptance 不继承该冻结集合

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
- **THEN** reminder 可以作为 `semantic_kind=runtime_notice`、`turn_scope=pending_next_turn` 的 canonical item 或 request-only contribution 记录，但不得创建 normal Turn、占用 `root_input_item_id` 或因为其 LangChain/wire role 为 user 而改变 Turn 顺序；后续被接受的独立任务才创建新的根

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
- **THEN** 保存独立非 root user_input，原 root、accepted ingress、acceptance 冻结选集和 initial execution 保持不变；普通发送仍创建独立 Turn，不能因正文或 wire role 相同误判为 steer

#### Scenario: 重复派发同一项自动任务
- **WHEN** Goal 推进、自动化派发或委派携带同一业务身份重试
- **THEN** 目标 Thread 返回原 Turn、非用户任务根和初始执行；队列中只有一项任务，历史不生成用户消息

### Requirement: 执行准入按实际 Turn 与派生业务关系持久化

每次执行 SHALL 在目标 Thread 以独立 `execution_id` 和稳定准入 key 持久登记。对话执行使用 `turn` origin，引用该 owner 已接受的 Turn 与 acceptance；恢复按状态合同提交新 execution，沿用原根和 acceptance。独立派生或业务专有运行使用 `internal` origin，`turn_id` 与用户 ingress 均为空，源 Turn 通过 provenance 引用。execution、Job、Turn、准入 key 或冻结 preimage 关系冲突时须明确失败。运行只消费原绑定，缺失时不启动 Provider。

带冻结 seed 的初始执行 SHALL 用 intent 已冻结的 execution ID、Job ID、creation identity 和 key 在目标 Thread 取得同一个 task acceptance，之后才登记 intent 已绑定。重复领取或回执丢失通过该 key 找回原绑定。seed 仍由原 owner 保存，Turn 保存其冻结引用及安全展示。Goal、自动化、协作和回报的业务幂等、能力与控制 revision 由原业务 owner 判定，接收 Thread 负责自己的 admission。

业务执行携带持久通知时，通知和准入在同一 owner 事务提交。回报作为通知、原任务恢复输入或独立任务根时各有一项精确的交付关系。只有明确等待的任务可以接收原关系的恢复输入。已结算 Turn 不因回执再次激活。

`generated_session_result` 作为通知时 MUST 使用原闭合 `RuntimeNoticePayload`；作为任务触发时保留等价的冻结输入、安全显示与 provenance 分离。私有 prompt 与分支原文只在有权的执行及封存入口使用，历史只读取安全 `display_part` 和允许的 typed source session/thread、delegation、execution、Item 引用。正文、附件顺序和展示均纳入内容完整性校验。

带附件的内部 notice MUST 在同一 payload 中保存成对非空的 `attachments` 与 `attachment_blocks`，并将它们纳入 content hash 与 admission preimage；refs 只含逻辑附件 URI、可选名称和 MIME，生成块必须绑定同一引用的 manifest/preview，manifest 顺序与附件列表一致，preview 跟随所属 manifest。MUST NOT 复制原始 prompt 到附件块、保存裸附件 data_url/物理 locator/实时预览地址或从私有文字扫描引用。重复引用按有序使用保留。图片预览和视频帧复用既有用户消息的冻结规则，恢复与重入 MUST NOT 读取当前资源重新生成历史内容。隐藏内部 kind 可在有附件时省略 display_part，但 MUST 保持注册的隐藏策略；seed/reference admission MUST 拒绝额外附件。首次提交 MUST 将这些引用登记到既有 item_resource_references，供 fork、view membership 与后续 pin 结算使用，不建立第二套正文或使用事实。

#### Scenario: 内部附件准入、冷读与 Provider 编码保持一致

- **WHEN** 内部结果回报或隐藏会话通信通过真实消息准备与 Job 准入携带文本或图片附件，随后 checkpoint 消费、关闭重开 Saver 并封存请求
- **THEN** 原始 XML、附件身份/顺序、生成块及 content hash 保持不变；Chat Completions 与 Responses 分别按自己的普通用户内容协议编码；同 admission 重入不重建预览，正文或附件漂移明确冲突，canonical 使用索引包含该 notice 的精确 item identity；展示只返回安全文案及独立引用，不泄露私有正文或媒体块

#### Scenario: 内部生成结果绑定到目标 thread

- **WHEN** durable child 为其目标 thread 生成 `generated_session_result` 回报
- **THEN** 业务要求独立处理时，接收 Thread 在同一 acceptance 提交 task_input、Turn、队列及初始执行；仅通知时保留安全展示；继续未完成工作时只能交付到已登记的等待目标。三者都保留真实来源
- **AND** 发生模型执行时，Provider、checkpoint、输出和结算沿目标 execution 的真实绑定，来源只用于追溯

#### Scenario: 内部 execution 缺少显式 binding

- **WHEN** StepRunner 或 provider/checkpoint/failure-finalization 路径无法取得目标 `(session_id, thread_id)` 的 internal `ExecutionAdmission`
- **THEN** 系统显式 fail closed，不启动 Provider、不创建 placeholder Turn/root，也不从 source Turn、物理邻接或调用栈推断 admission

### Requirement: main thread 与 durable child thread 必须支持真实的多任务协作模型

系统 SHALL 将每个 Session 的 main thread 作为默认用户任务和长期用户上下文入口，并允许用户使用不同 Session 的 main thread分别承担 Git 管理、代码分析、实施或报告汇总等独立任务。需要独立上下文时，系统 SHALL 支持在同一 Session 内显式创建 durable child thread；自动委派按原 owner 接受独立任务；child thread MUST 复用与 main thread相同的消息、执行、checkpoint、历史和恢复合同，但使用显式、可审计的能力配置。当前 child thread MUST 禁用 Goal，Goal 的 Session 默认入口 MUST 只定位 main thread。

child thread MUST 拥有独立 Turn、item、history、active view和执行状态。系统不得为方便委派而把完整 main-thread history隐式复制到 child，也不得把 child原始历史合并回 main；委派输入只能包含明确选择的任务 seed、引用和能力信息，完成汇报必须保留 parent/child thread、delegation、source execution/item provenance。用户普通发送与独立委派任务都创建 child-local Turn，分别保存真实用户根和任务根；显式 steer 按同一任务 Turn、阶段和权限合同向该 child 的精确活动执行追加非 root 输入，保留 main history 与原 Goal 状态。

每个SessionThread MUST持久化独立`ThreadExecutionQueue`。其唯一控制存储为该 Thread rollout SQLite，禁止以 Session pending JSON 或内存 dequeue 作为第二权威。queue entry 与 canonical acceptance/internal admission MUST 使用同一事务和原 admission commit cursor，不再另分配平行的 admission journal。领取至任务启动期间保留 durable claim，backend 重启先证明旧 holder 不再持有执行权，再按原身份继续或按既有 execution-lost 合同收敛；不能在 create_task 前删除唯一待执行事实。需要新execution的可信用户acceptance、delegation admission和内部wakeup在owner事务中分配不可重排的thread-local`admission_ordinal`及幂等identity；独立任务 acceptance 立即持久化自己的 Turn/root/initial execution和`logical_turn_ordinal`，busy thread上的新root/seed使用queued visibility。每个active execution MUST冻结`ExecutionContextFence(admission_ordinal, logical_turn_ordinal, admitted_view_revision, execution_id)`及默认Turn级`ResourceActivationSnapshot`；后续model-call plan只能包含fence之前已可见history及当前execution因果产生的assistant/tool事实和按 execution-steering 合同已应用的非 root 用户输入；准备可临时加入一条同目标 pending 候选，但必须在同一 seal 事务转为 applied 后才成为可发送选集，必须按`causal_admission_ordinal`排除更晚未admit的root、entry-scoped seed/notice和execution。fence不得让独立ambient source的新revision丢失：文件/Skill/team revision仍由ResourceRegistry异步发布，但默认`turn`边界只在execution取得active slot时冻结一次，当前Turn后续tool-loop不得漂移；只有resource kind显式配置`model_call`时，后续model-call preparation才可从Registry内存snapshot激活新revision。两条路径都不得在请求阶段读取源。当前execution在未来root之后物理append的item仍按Turn因果/plan ordinal排在未来Turn前，`item_sequence`不得作为model/history全局排序替代。

同一thread任意时刻至多一个active root execution，其余保持runnable/pending，按 session-fifo-message-delivery 的持久调度位置及普通用户消息优先规则准入；默认顺序沿原 admission ordinal，显式重排不改 admission identity。workspace容量调度只能延迟、不能越过合法队首。前一execution终态后，owner MUST 按 session-fifo-message-delivery 的队首策略核验合法派发边界，再在同一事务激活下一entry、推进其visibility并冻结新fence，完成后才允许before-model和seal；不得让queued root提前进入旧execution。取消/失败保留ordinal及terminal queue/Turn record，不得删除后重排；未开始即取消的已接受任务 Turn保持可审计cancelled且不调用Provider。属于现有execution的tool result、provider callback或resume signal必须绑定原execution并由generation fence提交，不能伪装成新queue entry；显式interrupt/cancel是控制操作，不是高优先级插队。不同thread拥有独立active slot，sibling child和其它Session可以并行。Session 查询只聚合已发布 Thread 的控制投影；主窗口主聊天与显式 thread 查询保持原精确范围，policy/取消继续核快照 precondition，不以 Session 聚合展示顺序改变各 Thread FIFO。fork 只保留来源历史事实，不复制或恢复来源 queue/claim/Job；目标后继输入建立自己的新 entry。

独立任务入口 MUST 在返回 accepted/queued 回执前，经唯一 acceptance owner 提交 Turn、不可变 root 和 initial execution；Runner MUST 只核验并消费同一 acceptance，MUST NOT 将首次持久化延迟到执行启动。queued Turn MUST 立即可由 history API 读取，但 MUST NOT 提前占用 active slot、启动 checkpoint 或冻结资源激活 snapshot。排队消息 SHALL 只保留 policy 设置和删除；正文、附件编辑 API、DTO 和 Web 入口 MUST 物理下线，不保留兼容接口，也不新增撤回再接受链路。policy 更新 MUST 保持原 identity/ordinal；删除 MUST 保留原 Turn/root/ordinal 及 cancelled 终态，不修改已接受的正文和附件。

pending queue 持久记录 MUST 只保必要调度字段、policy/原序号及已接受输入的引用，MUST NOT 保存 raw 正文、附件镜像或参与正文权威判定。独立任务根与业务内部准入引用在入队前由各自 owner 冻结。Runtime MUST 只核验并消费已提交输入；Runtime、恢复与公开 queued DTO MUST 经原 canonical/admission input projection 读取正文和附件，不得保 user/internal 两套正文存储。队列引用与已提交 root/admission 共同满足内容持久化合同。旧开发期未受支持的队列格式不兼容、不回填；历史 pending v5 不因保留迁移入口就成为当前目标的受支持来源。只有已登记支持来源及目标的转换，才可由显式一次性入口逐 Thread 验证原 canonical/admission identity、顺序与 hash 后幂等导入，全部验证并提交成功后才删除原 JSON；未登记到当前目标的转换必须在写入前明确拒绝并保留原件，启动检查不能隐式执行离线导入，正常 runtime 不双读。任何缺失或冲突 MUST 保留原件并明确失败，不得用 raw 请求、猜测的顺序或空正文继续执行。

`ExecutionContextFence` 的 entry 顺序 SHALL 复用同一 thread `storage_commits` owner 的唯一 `acceptance` / `execution_admission` 提交。owner MUST 按完整 admission identity 解析并冻结该提交的 `commit_id` 为可不连续的 admission cursor/ordinal；FIFO 准入与 canonical/checkpoint/closure/sealed assembly 选择 MUST 消费同一 typed fence。系统 MUST 排除更晚 entry-scoped root、notice 及其 execution，但保留当前 execution 随后产生的 tool/final 和按原 activation 合同生效的独立 ambient/resource revision。该 cursor MUST NOT 作为全部 context 的排序依据；缺失、重复或 identity 冲突 MUST 明确失败，不得从 item_sequence、时间戳或当前 view 推断，也不得新增平行 admission journal。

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

### Requirement: Context plan 必须绑定精确资源激活快照和安全来源

LangChain、native、history 和 Provider 诊断投影 MUST 复用同一 authority read snapshot 中已校验的 assembly、activation 和选中正文，并通过唯一 mapper 产生安全资源摘要。Chat Completions 与 Responses 的同步、异步发送日志 SHALL 将同一摘要保存为 `upstream.attempts[].resource_refs`，与 `request` 并列；native 投影的摘要也 MUST 位于 `request` 外。prepare/seal 已取得的摘要 MUST 直接随 dispatch 传递，不能为记录日志重读当前 Registry 或来源。摘要 MUST NOT 进入 SDK payload、wire hash、selection、canonical item 或 Turn 活动统计。

每个`ContextRequestPlan`和`ContextAssemblySnapshot` SHALL引用一个由上下文生命周期owner冻结的`ResourceActivationSnapshotRef`，并为每个实际选择的管理型资源保存有序`ResourceProvenanceRef`。activation snapshot MUST记录`activation_snapshot_id`、`snapshot_kind=execution|model_call`、model-call snapshot的`parent_execution_snapshot_id`、activation policy revision/hash及完整规范化`activation_policy={default_boundary, overrides}`、Registry generation、owner SessionThread、真实execution identity、按admission kind可空的Turn及按kind要求的model-call identity、`bindings_hash`和`activation_provenance_hash`；resource provenance MUST记录内部resource identity、模型安全display URI、resource kind/scope/facet、已发布语义revision、effective boundary、captured Registry generation、语义payload content length、恰一个content hash或redacted stable digest、typed snapshot/detail reference、availability、activation ordinal，以及受保护typed `source_lineage_ref`和覆盖source_id/revision向量与derivation版本的`source_lineage_digest`。该lineage不得包含provider locator/credential，不得被用于当前源重读；原始来源revision与语义resource revision不得混用。

`ResourceProvenanceRef.display_uri` MUST为必填 nullable 字段，地址与内部聚合的选择及校验只引用统一寻址owner requirement「内部语义聚合资源不得伪造 URI」。serde、activation持久化、detail manifest、hash和restore/fork保持相同值；NULL不等于字段缺失或来源不可用，不能从当前catalog补造URI，也不能作为非法地址的fallback。

完整policy MUST包含default与全部kind overrides，包括本次没有binding的kind；持久化和恢复 MUST校验其规范化JCS hash及revision与snapshot记录一致。MUST NOT从选中binding重建policy、补默认值或读取当前配置。model-call snapshot MUST与parent保存相同完整policy；policy正文不进入bindings/plan hash，其完整性由既有policy hash及provenance校验保护。

真实execution取得active slot时 MUST按下述唯一冻结合同取得不可变的activation policy与`ExecutionResourceSnapshot`，其中固定turn-bound binding。若没有model-call-bound kind，该Turn全部model call复用同一snapshot；若存在override，每次安全model-call preparation MUST建立parent-linked`ModelCallResourceSnapshot`并绑定该model call，逐字节复用parent中的turn-bound binding，只重新冻结model-call-bound binding。同一assembly可以包含两类binding，必须由每个ResourceProvenanceRef的effective boundary区分，不能用单个assembly boundary覆盖。ResourceRegistry或activation配置后续变化不得改写已经sealed的plan、hash、selection或Provider bytes，policy变化只在下一个新任务 Turn或独立internal execution生效；同一 Turn retry/resume保持原冻结事实。

冻结归属 MUST 使用真实 admission 的 `(session_id, thread_id, execution_id)`，根为 `ExecutionResourceSnapshot(snapshot_kind=execution)`，model-call snapshot 使用 `parent_execution_snapshot_id` 并验证相同 owner、execution 与可空 `turn_id`。`turn` origin 的 `turn_id` 必须等于已接受的真实 Turn；`internal` 必须为 NULL，不创建或借用 source Turn/root，也不得把 execution ID 填入 Turn 字段。配置边界名称仍为 `turn|model_call`：默认 `turn` 对已接受的对话任务 Turn 在首次 active slot 冻结一次 policy/turn-bound binding；同 Turn 的 retry/resume execution 由唯一持久冻结 owner 取得原字节并建立自己的真实 execution 关联，不因当前 Registry/config 变化重新冻结。无 Turn 的 internal execution 在自己的 active slot 冻结一次，后续 call 复用；新独立 internal execution 可取得新 published revision。pending entry 不提前冻结。恢复缺失/冲突显式拒绝，不读取当前源回填。execution/Turn/model-call ID只参与 typed relation 与完整性约束，不进入内容 hash。

`bindings_hash` MUST只覆盖按activation ordinal排列的resource identity/kind/scope/facet/revision/integrity token/availability/display URI等实际选择语义，provider-neutral`plan_hash`只使用该bindings hash及其它实际context selection。独立`activation_provenance_hash` MUST覆盖snapshot kind、`parent_kind + parent_bindings_hash`关系描述、activation policy revision/hash、Registry generation及各binding effective boundary/captured generation；具体`parent_execution_snapshot_id`由typed relation/FK及turn-bound binding逐字节复用校验保护。`activation_snapshot_id`、Turn/model-call identity和captured_at只作typed relation，不进入内容hash。policy/effective boundary/generation不得进入bindings/plan hash；相同wire选择不能因为无关resource event、新Turn identity、policy发布或重启generation而改变hash。display URI只作provenance，不得替代resource identity、capability、dedupe或幂等key；URI不包含revision。恢复、replay、history、fork和Provider projection MUST使用已封存resource identity/revision/hash/snapshot ref，不得把display URI解析为当前资源，不得访问当前文件、network endpoint或ResourceRegistry补造历史。owner、parent/policy、ordinal、URI/resource binding、integrity或required snapshot任一缺失/冲突时必须显式失败。

模型可见或普通history projection只能返回策略允许的display URI、resource kind/scope/facet、revision安全标识、availability和typed provenance ref；provider locator、credential、内部 handle 和受保护正文 MUST NOT 作为公开资源引用进入 JSONL、普通 history、模型请求日志或工具结果；普通正文、展示和诊断中的原生路径按统一 URI owner 职责合同保留。Skill source URI属于resource/context envelope而不是Skill metadata。正常v2 runtime不得从旧`.boxteam/.../SKILL.md`、`read_file_path`、middleware location字符串或当前catalog反推resource provenance，也不得双写兼容字段。

assembly 检查响应 MUST在同一 authority read snapshot 内取得已校验 assembly、canonical history 和 sealed resource activation，不能另读当前 Registry 或重读来源补齐。`SessionContextItemDTO.resource_refs` 只在 assembly 记录按封存 binding 顺序返回安全资源摘要；每条包含 nullable `display_uri`、`resource_kind`、`owner_scope`、`facet`、`availability`、稳定展示 `revision` 和 typed `provenance_ref={kind:sealed_resource,token}`。展示 revision 固定为 `sha256_jcs({schema:resource-display-revision:v1,revision:<封存语义revision>})`，不直接回显任意格式的原 revision；provenance token 是 owner/snapshot/resource/revision 的固定 opaque 哈希，只用于比较来源身份，不能定位或授权当前资源。不得返回 activation snapshot ID、detail/snapshot/lineage reference、members、content hash、payload 或凭据。该摘要不生成 canonical item，也不影响 Turn统计。

额外的`source_lineage_digest/ref` MUST只进入`activation_provenance_hash`和受保护manifest完整性校验，不得进入`bindings_hash`、`plan_hash`、wire bytes或普通history字段；受保护来源manifest的正文与digest只覆盖有序resource/source lineage及派生版本，不包含operational activation snapshot、execution或model-call ID，归属由typed DetailRef和SQLite关联保护。raw来源变化但被选择的语义facet未变时，既有binding的语义revision、lineage ref与plan hash均保持不变。required lineage缺失、digest不符或derivation版本无法验证时 MUST fail closed，不得从当前来源或Registry回填。

`ToolSetRef` 与普通 `ContextRef` MUST NOT 被当作 `ResourceActivationSnapshotRef`/`ResourceProvenanceRef` 的替代物或回退来源：`ToolSetRef` 只承载 Provider 可见 tools/tool-config 投影，普通 `ContextRef` 只承载 canonical/request-only/overlay selection，二者都不携带 registry generation、activation policy revision/hash、resource semantic revision、source lineage 或 target-local resource identity。当 plan/assembly 需要资源激活上下文而缺失 typed `ResourceActivationSnapshotRef`/`ResourceProvenanceRef` 时，系统 MUST fail closed，MUST NOT 以 tools 快照或 canonical ref 冒充资源激活事实、MUST NOT 从当前 Registry 或文件补造 provenance。

#### Scenario: 默认Turn跨多个model call复用资源快照

- **WHEN** Turn取得active slot时冻结resource revision A，第一次call后Registry发布revision B且该Turn继续第二次call
- **THEN** 默认turn配置下两个plan引用同一activation snapshot和A；B只影响后续Turn，旧plan hash和Provider bytes不变化

#### Scenario: 无任务 Turn 的独立执行冻结与恢复

- **WHEN** internal admission 的 `turn_id=NULL` 取得 active slot，在 Registry 发布新 revision 后继续 tool loop 或由同一 execution 恢复
- **THEN** typed root/model-call snapshot 都绑定该真实 execution、保持 NULL Turn，不创建任务根或借用来源 Turn；默认 turn-bound binding 与 policy 保持原冻结字节，只有显式 model_call kind 按安全边界更新。重放沿持久 snapshot/ref 恢复，缺失时失败而不取当前 Registry

#### Scenario: 同一任务 Turn 的 retry/resume 保留冻结事实

- **WHEN** 任务 Turn 已冻结 policy/binding，Registry 或配置变化后该 Turn 以新 execution ID resume
- **THEN** 唯一冻结 owner 为新 execution 建立真实归属并保留同一真实 Turn，复用原 policy/turn-bound字节；model-call parent属于该 execution，不能伪造 identity、借其它 execution/Turn 的快照或读当前资源重造旧事实

#### Scenario: 未选中kind的冻结policy仍可恢复

- **WHEN** execution冻结了model_call默认值或某尚无binding的kind override，之后配置变化并从持久snapshot恢复或retry/resume
- **THEN** 恢复完整原default与override并校验policy hash/revision，不从现有bindings反推或用turn补默认；新增选中该kind的model-call preparation继续按原冻结policy执行，hash冲突时在seal/dispatch前失败

#### Scenario: 来源变化但选中语义facet不变

- **WHEN** `SKILL.md`只修改不参与metadata或activation的字段，或多层配置某来源修改后有效值未变化
- **THEN**来源revision可推进，但被选择的语义resource revision及既有source lineage ref不变；下一个assembly的bindings/plan hash及同epoch旧wire前缀不因此变化，history仍按原sealed ref恢复而不重读来源

#### Scenario: 来源lineage损坏

- **WHEN** required resource binding的source lineage manifest缺失、digest不符或derivation版本冲突
- **THEN** seal/restore/dispatch显式失败，不能按当前ResourceRegistry、display URI、文件或endpoint重建一个看似相同的历史binding

#### Scenario: full-copy后目标继续创建model-call快照

- **WHEN** full_rollout_copy保留activation snapshot及其detail的原身份、正文与digest，目标后继execution按既有activation合同引用目标本地可读的历史parent并保存新的model-call snapshot
- **THEN** 历史parent经目标本地冻结namespace binding核原scope，不改正文、身份或digest，不读source目录或当前Registry重造历史；新execution/model-call snapshot使用target owner的新身份，历史scope不用于新writer，也不恢复旧execution，parent读取与新快照保存/恢复均成功

#### Scenario: model_call边界产生新快照

- **WHEN** resource kind配置为model_call且Registry在两次安全call之间发布revision B
- **THEN** 第二次call保存引用原ExecutionResourceSnapshot的ModelCallResourceSnapshot并可以为该kind选择B；turn-bound binding逐字节复用，第一次assembly继续绑定A，两个snapshot和resource provenance的lineage可独立恢复

#### Scenario: 混合边界和policy revision可恢复

- **WHEN**同一assembly包含`agent_spec=turn`与`tracked_skill_activation=model_call`，且当前Turn执行期间activation配置又发布新revision
- **THEN**assembly的snapshot保存原policy revision/hash和parent execution snapshot；agent spec binding标记turn并复用parent，tracked Skill binding标记model_call并记录自己的captured generation。配置新revision不改变当前Turn，restore可逐字段验证而不猜测单一boundary

#### Scenario: 历史资源位置已经改变

- **WHEN** sealed assembly引用的资源后来移动物理路径、改变provider locator或更新同一display URI的revision
- **THEN** restore从原snapshot/detail ref验证并读取原字节；required detail不可用时返回明确错误，不解析URI、当前Registry或当前文件替代

#### Scenario: 旧路径型来源字段进入正常v2运行时

- **WHEN** 正常v2 plan、assembly或history记录只携带`.boxteam` Skill路径、`read_file_path`或middleware location而缺少typed resource provenance
- **THEN** 系统返回schema/provenance错误并停止seal/restore/dispatch，不创建兼容ResourceProvenanceRef、不双写也不回退猜测

#### Scenario: 模型只能看到安全虚拟来源

- **WHEN** Skill activation来自Gateway全局资源并进入history或工具结果
- **THEN** projection可以返回`boxteam://gateway/{gateway_id}/resources/skills/{skill_name}/SKILL.md`及安全revision标识，但不得返回`${BOXTEAM_HOME}`路径、provider handle、credential或完整受保护正文

### Requirement: Rollout JSONL 是不可变 item 事实日志

当前格式4的 `rollout.jsonl` MUST be append-only：每行只能保存一个完整且已终态化的 `CanonicalItemRecord`，已提交行的 UTF-8 字节范围、`item_sequence`、payload、status 和 hash 不得更新、删除、覆盖、插入或重排。JSONL 行先完成 durability barrier，再由 SQLite `storage_commits`/`item_catalog` 宣布可见；只有 committed offset 内且有对应 catalog/commit 的行可被 reader 使用。已写但未提交的尾部只能回收或隔离，不能被 reader 推断为事实；修正、retry、resume 或 supersede 只能追加新的 item identity 和显式 relation。`ItemDraft` 的非终态不写 JSONL，不得为了补齐工具组、组大小或显示空层新造空占位 Item；已有真实空消息沿原写入合同保存，completed_empty 仍由控制状态表达，不创建合成 final。

新格式 rollout MUST 以一条 JSONL 记录表达一个已经终态化的语义 item，而不是以 raw provider chunk 或完整 LangChain message 作为唯一持久化单元。每条记录 MUST 包含 `item_id`、`item_sequence`、`semantic_kind`、`payload_kind`、status、payload、`producer_ref`、content hash 和可恢复的 format version；SQLite 只能保存 offset、索引、context view、checkpoint 和派生 projection，不得成为 item 正文的第二事实源。

#### Scenario: 正常 item 提交

- **WHEN** 一个 `assistant_output` 或 `tool_result` item 完成并提交
- **THEN** rollout.jsonl 追加一条独立 item 记录，reader 可以仅凭该记录恢复其 payload 和 identity；历史需要的 `assistant_text` 从 assistant_output Item 派生

#### Scenario: partial 与 completed 的终态语义

- **WHEN** 一个 item 在正常 semantic boundary 前被用户中断，或在正常 boundary 收到完整 payload
- **THEN** 前者只追加一个 `status=partial` 的 immutable JSONL item，后者只追加一个 `status=completed` 的 immutable JSONL item；两者都不再更新旧行，只有 `completed` item 才能参与正常 finalization
- **AND** 后续继续生成、重试或纠错必须追加新 `item_id` 并通过 relation 连接，不能把 partial 行改写为 completed

#### Scenario: raw chunk 不直接成为历史 item

- **WHEN** Provider 将一个文本 block 分成多个网络 chunk
- **THEN** 网络 chunk 可以产生实时 delta，但 canonical rollout 只保存对应语义 item 的终态或明确 partial 终态，不为每个 chunk 追加一条历史 item

### Requirement: 当前语义 Item 格式使用唯一版本闸门

系统 SHALL 同时核验SQLite的rollout_format_version与JSONL的format_version，仅接受格式4。不受支持的旧版本、未知、混合版本、manifest／envelope不一致或结构不完整均明确拒绝；不得根据角色／字段猜格式，不使用旧reader、不自动改写或回退为空历史。已退出的v1→v2转换、专用staging及历史物化分支 MUST 删除，不冻结旧writer。

#### Scenario: 旧格式保留原件并明确拒绝
- **WHEN** history、checkpoint、Provider或 fork 打开未转换到当前格式的来源
- **THEN** 返回unsupported_rollout_format_version并说明实际与期望版本，原件不被覆盖、转换或清理，不引导用户运行已退出的命令

### Requirement: Turn、branch 和 view identity 必须避免隐式复制

系统 SHALL 将 `turn_id` 作为owner thread内独立对话任务的全局不可变local identity，将`turn_ordinal`作为首次acceptance分配的thread-global ordinal，将`source_branch_id`作为首次接受该Turn的origin branch。在同一`(session_id, thread_id)`内，派生branch/view只能复制对既有Turn/item的引用，不得复制或重新编号`TurnRecord`；`resume_turn`仅按Turn.status转移表复用同一Turn并创建新的execution/model-call lineage；`history_replay`是唯一可以在同一owner thread的历史view中复用source Turn/root的回放操作，且不创建execution；`replay_as_new_turn`必须创建新的Turn/root/acceptance/initial execution并以`replay_of_turn_id`关联，不能把该操作解释为原Turn的`dispatch_replay`。跨 owner fork 保留历史 local ID并按目标归属与冻结binding解析，具体合同具名消费 checkpoint-context-branching。fork 后新接受的独立对话任务或显式`replay_as_new_turn`才在target main thread创建新的`turn_id`、`turn_ordinal`和origin`source_branch_id`；`context_view_turns.logical_turn_ordinal`是view-local顺序，必须与thread-global`turn_ordinal`分开存储和解释。

#### Scenario: history_replay 复用历史 Turn

- **WHEN** 从已有 Turn 的历史 anchor 在同一 owner thread 内创建 history view 并执行 `history_replay`
- **THEN** 新 history view 复用原 `turn_id`、`turn_ordinal`、`source_branch_id` 和 `root_input_item_id`，只为该 view 登记对应的 `logical_turn_ordinal`；不创建 execution，且 source Turn/root 仍是被投影的历史实体

#### Scenario: replay_as_new_turn 创建独立 active Turn

- **WHEN** 调用方明确选择 `replay_as_new_turn`，并从 source Turn、view 或 anchor 取得重放所需历史
- **THEN** active view 可以复制或引用 source history 作为上下文前缀，但必须另登记新的 target-local `TurnRecord`、新的任务根、存在时的真实用户 ingress、acceptance、initial execution 和新的 `logical_turn_ordinal`；即使 root payload 与 source root 相同，新的 root item identity 也不能复用 source `root_input_item_id`
- **AND** source Turn/root 只能作为上下文前缀或 `replay_of_turn_id` lineage，Provider dispatch 绑定新 Turn；该操作不是原 Turn 的 `history_replay`、`resume_turn` 或 `dispatch_replay`

#### Scenario: fork 后接受新输入

- **WHEN** 用户在 fork 后提交一条新的真实输入
- **THEN** 系统创建新的 TurnRecord、全局递增的 `turn_ordinal`、新的 root item 和以新 branch 为 origin 的 `source_branch_id`，不重排旧 Turn 的全局 ordinal

#### Scenario: view-local Turn 顺序

- **WHEN** 同一个 Turn 出现在两个具有不同 fork lineage 的 context view 中
- **THEN** 两个 view 可以拥有不同的 `logical_turn_ordinal`，但 root lookup 都解析到同一个全局 `root_input_item_id`，不得用物理 sequence 或 wire role 产生第二个 Turn

跨 owner fork SHALL 保留历史 local ID、Turn/root/acceptance、tool/execution/assembly 与原 hash，并以目标当前归属和冻结来源 namespace binding 区分全局身份；其唯一合同为本 change 的 checkpoint-context-branching fork requirements。来源和目标为不同 thread，可以在同一 Session，也可以在独立/远端 Session。历史数据在目标本地可读，不能直接读取 source 真实路径、以来源 URI 补齐内容或对任意 URI 作重定向。

fork imported history SHALL 只读不可恢复，不重写原运行状态、准入 preimage 或历史请求；新用户输入和显式 replay_as_new_turn 才创建新的 target Turn/root/acceptance/execution。正常当前 owner 内的 resume/replay 仍遵守原状态表；复制不是恢复旧执行的另一入口。pinned/capture/资源 claim 及跨端授权由同一 fork owner 定义，本 capability 不重复复制协议。

#### Scenario: 相同 local ID 在不同归属下不串读

- **WHEN** source 与 target 历史保留相同 item/Turn/detail local ID
- **THEN** 查找限定完整 owner 与冻结 binding，只读取各自资源根；两个 sibling 或不同 Workspace 的同名 local ID 不互相覆盖

#### Scenario: fork 新输入与历史执行分离

- **WHEN** target 对 imported Turn 请求 resume，或发送新的用户输入
- **THEN** resume 明确拒绝且不改写原历史；新输入只在选定 target thread 创建新身份和执行，不回到 source owner

#### Scenario: overlay 和 detail 在目标本地验证

- **WHEN** 选中历史依赖 base/delta 或 sealed detail
- **THEN** 按原 local ID、epoch、scope、revision/hash/length 与冻结 binding 验证目标本地正文，不逐项 remap；缺必需正文明确失败，来源清理不破坏已物化正文

### Requirement: Canonical item、request-only context 和 wire role 必须分离

系统 SHALL 将 context plan 中的引用区分为 canonical item reference 和 request-only reference。静态 system prompt、动态 skill 说明、workspace/environment snapshot 以及 tool definition 默认 MUST 以 request-only contribution 或 tool-set snapshot 参与本次请求；只有显式声明为后续上下文事实时，才允许追加对应的 canonical item。Provider wire role 只是编码投影，不得改变引用的生命周期、来源或关系。

已被某次 sealed request 使用的 source revision 可以作为 request-only overlay 的稳定 base；后续 source revision 不得静默替换该 base。需要跨 checkpoint 延续的 source diff 必须通过结构化 `PersistItemIntent` 追加为 ambient `runtime_notice` item，或明确标记为只对下一次 request 有效的 request-only delta；二者都必须带 source revision、base/delta 关系和 hash，不得退化为无 provenance 的普通 message。

#### Scenario: 首次 root 的多个上下文合并到一个 system wire item

- **WHEN** 首个任务输入尚未进入模型选集，首次 assembly 把当时已启用的静态 system prompt、skill metadata/activation 和环境状态选为 initial-root contribution
- **THEN** ContextRequestPlan 保留各自独立的 request-only reference、来源和顺序，root compiler可以将它们编译为唯一的system/developer/instructions wire item，但历史不会把合并结果视为一条canonical message；任务输入后的完整 source、delta、runtime notice或恢复item不适用该合并规则

#### Scenario: 动态提示提升为持久事实

- **WHEN** 某个环境通知或运行时提醒必须在后续 context view 中继续存在
- **THEN** 系统通过显式 append intent 创建新的 `runtime_notice` canonical item，并保留其来源关系；不能仅因为它曾经出现在 system wire role 中就推断其已经持久化

#### Scenario: 工具定义保持 request-only

- **WHEN** ContextRequestPlan 为本次请求选择工具及其 schema
- **THEN** tool-set snapshot 通过 Provider 的 tools/tool-config 投影发送，不进入 canonical item 序列，也不被编码为普通历史 message

### Requirement: Canonical item 必须可编译为多种请求投影

系统 SHALL 从 active context view 和 request-only contribution 先形成有序、可审计的 context request plan，再按目标能力编译为 LangChain message 或 Provider 原生 item/request。编译过程 MUST 保留 canonical/request-only reference、`semantic_kind`/`payload_kind`、可表达的顺序、tool-call/result 关联、附件和 reasoning 保护状态。唯一顶层system root只在首次assembly及实际compaction、rewind、Provider可见ToolSet hard rebase或fork目标首次assembly中编译；合法新epoch只可合并source owner typed `root_placement=root_eligible`的有效完整状态。其它同epoch新增source及`tail_only`source均按plan ordinal成为独立user item，不得提升、前插或按相邻role合并；compaction summary和tool事实保留原语义与因果位置。无法表达时必须显式reject，不得静默改role或拼接文本；Anthropic部分官方模型的mid-context system能力仅保留关闭TODO。`assistant_text` 只能作为 `assistant_output` Item payload 的 projection，不能在 plan 中作为 canonical item kind。

#### Scenario: 编译为 LangChain 执行消息

- **WHEN** 当前 Agent 选择 LangChain adapter 执行请求
- **THEN** adapter 生成临时的 `list[BaseMessage]`，可将同一 `message_group_id` 下的 item 聚合为一个 `AIMessage`，并把 tool calls 放入 `AIMessage.tool_calls`、结果放入关联的 `ToolMessage`

#### Scenario: 编译为原生 Responses 请求

- **WHEN** Provider adapter 能直接接受 item 化请求
- **THEN** 系统可以从 context request plan 直接生成 Provider item/request，不要求先构造 LangChain message，也不把 LangChain 对象作为 canonical history

#### Scenario: request-only prompt 的 wire 投影

- **WHEN** ContextRequestPlan 包含静态 system prompt、skill contribution 和 workspace/environment contribution
- **THEN** 只有initial root中的启用贡献可编译进唯一system/developer/instructions item；第一个任务输入后的 Skill/workspace/environment full、delta或恢复内容保持独立user item并保留reference/source identity/request-only生命周期，不能从wire role反向创建历史item或为适配Provider合并相邻user item

#### Scenario: 无工具的多模态 assistant 消息往返
- **WHEN** 一条真实消息包含独立 thinking、text 和 image 块，且不含工具调用
- **THEN** 写入独立有序 Item，沿同一消息组恢复其原角色、块顺序、str/list 形状、媒体引用、签名与必要 wire 属性；不能因没有工具而保留一个复合 assistant Item，也不能恢复成多条无关 assistant message

#### Scenario: 不可拆协议边界
- **WHEN** 现有 adapter 无法合法表达所选 Item 边界或保留受保护 carrier
- **THEN** 返回明确的能力／协议错误，不静默合并无关消息、移除签名、改变角色或补造合法文本

#### Scenario: 非用户任务首次进入 Provider 选集
- **WHEN** 自动化或初始任务有已冻结的 `task_input` 根并实际开始执行
- **THEN** canonical plan 包含该任务根与准确冻结引用，授权范围内的正文按原输入编码合同封存；后续 source 继续受原 prefix 边界约束，Provider wire role 不改变根的业务来源

## RENAMED Requirements

- FROM: `### Requirement: Turn 起点必须由真实用户输入显式确定`
- TO: `### Requirement: Turn 起点由已接受的独立任务输入确定`

- FROM: `### Requirement: 内部 execution 与生成结果回报使用独立 admission，不伪造 Turn`
- TO: `### Requirement: 执行准入按实际 Turn 与派生业务关系持久化`
