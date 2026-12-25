# rollout-checkpoint-storage Specification

2026-11-05 发布边界：本轮只发布已验收的通用上下文／存储、精确 Thread、来源激活、fork 和恢复合同。团队／成员／委派及跨 Session 协作的新设计和专项场景仅作延期参考，不构成本轮已实现能力；已有协作行为不在本次同步中删除或改变。

## Purpose
为每个 SessionThread 提供只追加的格式4 canonical Item rollout JSONL 与 SQLite 权威控制数据库，明确 checkpoint、assembly、冻结输入、目标归属和有界投影的提交与恢复合同，避免重复保存完整 messages 数组。
## Requirements

### Requirement: 相同的检查点 CSM 控制集合共享存储

检查点 SHALL 以所属 Thread、检查点身份和候选请求定位恢复边界。内容相同的 CSM 控制集合 SHALL 共享一份不可变记录，每个检查点只保存引用。恢复和 Fork MUST 保持原集合的字段、来源与归属，按目标检查点加载，不能读取当前控制态代替冻结值。完整请求的保留受 Thread 请求窗口约束。

#### Scenario: 相邻检查点使用同一控制集合
- **WHEN** 两个检查点的来源控制字段完全相同，随后进程重启或从其中一个检查点 Fork
- **THEN** SQLite 只存一份控制集合，按所选检查点读回对应的原来源和全部字段

### Requirement: Rollout JSONL 只保存不可变消息

系统 MUST 按本 requirement 的 Item、payload 和 compatibility matrix 合同读写当前格式4的 rollout JSONL 与 SQLite catalog；不满足的组合在提交前明确拒绝。未发布格式1／2的离线转换已退出支持，删除候选推断、synthetic identity、report／quarantine、staging 和旧 reader，不把旧原件解释成当前数据。

`CanonicalItemRecord.status` 完整枚举固定为 `completed | partial | incomplete | cancelled | failed | unknown`，全部是可写入 JSONL 的终态；`completed` 表示声明 payload 已完整收敛，`partial` 表示截至中断/停止边界已持久化但尚未达到正常 semantic boundary 的完整快照，二者都不可在 JSONL 中互相改写。`draft`、`open`、`active`、`running` 和 `completed_empty` 只能存在于内存 draft 或 SQLite assembly/Turn/control state。ItemDraft 只能从 `draft` 转移到一个终态，JSONL 行提交后不得改变 status/payload/hash，修正、retry、resume 必须追加新 item 并建立 relation；无稳定 payload 的 draft 不得补造 `status=unknown` item，provider 空输出使用 metadata-only terminal convergence。item status 只描述单个 item payload 的事实，不等价于 execution/control outcome；后者统一使用 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`，仅用于 ExecutionRecord、ModelCallRecord、assembly、storage commit 或控制记录。不得引入带 outcome 前缀的 unknown 状态别名；`tool_outcome=success|failure|cancelled|unknown` 只允许作为 tool_result typed payload marker。

`payload_kind` 完整枚举固定为 `text | structured_content | tool_call | tool_result | summary | attachment_ref | opaque | extension`。`opaque` 必须有非空 encoding/value、provider 或 wire type、schema version；`extension` 必须有非空字符串 `extension_schema` 与 `extension_version`，其中 schema 是稳定 namespaced identifier、version 是该 schema 的显式版本值，另有 value 和 protection/encoding metadata。未知 kind、未知 shape 或缺失 extension schema/version 必须进入 schema recovery error，不得静默按普通文本/空 payload/opaque 读取；不支持的已知 extension 只能保留为 immutable unsupported record，不能进入普通 context。

下表是 storage reader/writer 与 design/itemized spec 共用的唯一 semantic/payload/status compatibility matrix；未列出的组合在 JSONL durability barrier 前以 `item-schema-incompatible` 拒绝：

| `semantic_kind` | 允许的 `payload_kind` | 允许的 item `status` | 额外 marker/约束 |
|---|---|---|---|
| `user_input` | `text`, `structured_content` | `completed` | `turn_root` 必须是唯一 user root；不得有 `tool_outcome` |
| `task_input` | `structured_content` | `completed` | 非用户任务的唯一 Turn 根，携带冻结来源和安全展示内容 |
| `assistant_output` | `text`, `structured_content` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 只有 `completed` 可参与 finalization；不得有 `tool_outcome` |
| `reasoning` | `text`, `summary`, `opaque`, `extension` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | `opaque`/`extension` 必须有 protection/encoding metadata；不得作为 final item |
| `tool_call` | `tool_call`, `structured_content` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 必须有 tool invocation/call identity；不得用 `tool_outcome` 表示 call status |
| `tool_result` | `text`, `structured_content`, `tool_result`, `opaque`, `extension` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | text 的 call/result identity 与确认状态必须在 typed `tool_result_evidence`，其它 payload 按自身 typed schema 保存；未确认结果必须改用可承载 `tool_outcome=unknown` 的 typed payload，不能选 text；其它 status 只能省略 marker 或使用 `unknown`；只有 `status=completed` 且 `tool_outcome=success` 才可 replay |
| `runtime_notice` | `text`, `structured_content`, `opaque`, `extension` | `completed` | pending notice 必须使用 `pending_next_turn` 或 `ambient` scope；append 失败由 control outcome 记录，不补造 item；不得有 `tool_outcome` |
| `compaction_summary` | `summary`, `structured_content` | `completed` | 必须绑定 compaction/view revision；失败由 control outcome 记录，不补造 item；不得有 `tool_outcome` |
| `attachment` | `attachment_ref` | `completed` | payload 必须含稳定 ref、长度和 hash/availability；不得有 `tool_outcome` |
| `extension` | `extension`, `opaque` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 必须有非空 `extension_schema`/`extension_version` 和 protection metadata；自定义 outcome 只能是 namespaced 字段，核心不得解释 |

表外组合、其它 semantic kind、未知 payload kind、缺失 extension schema/version 或非 namespaced marker 均不得进入 JSONL；非法组合不写 catalog、不推进 offset，并返回 `item-schema-incompatible` 或 format/schema recovery error。execution、model call、assembly、storage commit 和控制记录的结果字段固定为 `outcome`，只能使用 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`；`tool_outcome=success|failure|cancelled|unknown` 只允许在 `tool_result` payload 内按表使用，不能与 item `status` 混用。

系统 SHALL 为每个生产 rollout 保存 UTF-8 当前格式4的 `rollout.jsonl`。当前格式4 item-line rollout 的每行是不可变 `CanonicalItemRecord`，是正常生产运行时唯一 canonical 事实源；格式1／2的原件保留，storage、history、Provider、checkpoint、fork 和 Turn runtime 在写入前明确拒绝；已授权的固定格式3来源仅经 `--task-turns` 离线转换。SQLite manifest/database metadata 的 `rollout_format_version` 与每个 envelope 的 `format_version` 必须一致。当前格式4顶层 envelope 的必填核心字段必须存在且非 null：`format_version=4`、`record_type=item`、`item_sequence`、`item_id`、`semantic_kind`、`payload_kind`、`status`、`producer_ref`、`payload`、`content_hash`、`created_at` 和 `extensions`；`turn_id`、`turn_scope`、`message_group_id`、`projection_group`、`projection_identity`、`tool_result_evidence`、`source_manifest` 和 `wire_role` 是按语义可空/可省略的 typed 关联字段，旧 v2 顶层 `metadata` 不合法。`turn_scope=turn_root` 必须有 `turn_id` 并且只能指向该 Turn 唯一的用户输入或任务输入根；普通 Turn item 必须是 `turn_member` 且有 `turn_id`；反向地，任何非空 `turn_id` 都必须配合 `turn_root` 或 `turn_member`，不得出现 `turn_id != NULL` 且 `turn_scope=NULL`；`ambient`/`pending_next_turn` 必须无 `turn_id` 且不属于普通 Turn member/root；持久化 pending runtime notice 必须使用 `semantic_kind=runtime_notice` 和 `turn_scope=pending_next_turn`，request-only notice 不生成 item。若 Turn 关联字段为空，reader 不得从物理顺序、wire role 或 message group 猜测 Turn。缺少版本字段不得默认推断为格式1，也不得即时转换。`assistant_text` 与 `final_response` 不得作为 canonical item kind。JSONL 不保存 checkpoint、branch、rewind、fork、compaction 等控制记录本身，但允许追加 `semantic_kind=compaction_summary` 的 canonical item；SQLite 与 JSONL 必须使用同一当前格式，不得混写或静默接受未知版本。

#### Scenario: 旧格式拒绝且保留原件

- **WHEN** 读取或初始化入口遇到旧版、未知版或缺失版本的 rollout
- **THEN** 明确报告格式错误，不调用旧 importer，不改写 canonical、catalog 或版本号，不清理原件

#### Scenario: 当前格式4 item-line 追加

- **WHEN** Agent 写入 user input、task input、assistant output、reasoning、tool call、tool result 或 runtime notice
- **THEN** 当前格式4 rollout 按 Item 顺序追加对应的 `CanonicalItemRecord`，不重复写入完整 LangChain messages 数组；历史 `assistant_text` 由 assistant_output Item projection 生成

#### Scenario: 不同格式不得混写

- **WHEN** manifest/envelope version 不一致，或同一个 JSONL 混入其它版本的 message／item
- **THEN** reader 返回明确 format mismatch/recovery 错误，不混合建立 context view

#### Scenario: 控制语义不进入 JSONL

- **WHEN** 系统执行 checkpoint、rewind、compaction、replay 或 fork
- **THEN** 控制状态仅由 SQLite 相应 owner 保存，不在 JSONL 追加控制记录；compaction 生成的摘要仅以符合当前格式4 schema 的不可变 `compaction_summary` item 追加，不把控制事件伪装为消息

### Requirement: 消息追加不得通过流式重复造成 O(n²)

系统 SHALL 在稳定的 canonical Item 完成后追加一次对应 canonical record。流式 assistant output、reasoning content part 和逐步组装的工具参数在完成前不得每个 chunk 追加一份完整 item；未提交的流式内容可以在崩溃时丢失，但已提交 item 不得被覆盖。应用唯一的格式4 writer。

#### Scenario: 流式 assistant output 完成

- **WHEN** 一个大型 assistant output 经历多个流式 delta 后完成
- **THEN** rollout 只追加一个终态 `assistant_output` item 及其有序 content part，不为每个 delta 追加完整正文

#### Scenario: 流式过程中崩溃

- **WHEN** 进程在 assistant output item finalization 前崩溃
- **THEN** 系统可以丢弃未提交的 draft，但此前已提交的 item、Turn 和 SQLite 控制状态不得被删除

### Requirement: SQLite 是上下文和版本的权威数据库

SQLite 中的 `Turn.status` 必须使用闭合集合 `open | active | completed | completed_empty | interrupted | cancelled | failed | unknown`；`open`/`active` 非终态，其他值是 terminal outcome。合法转移固定为：

| 当前 `Turn.status` | 允许的下一状态 | 条件 |
|---|---|---|
| `open` | `active`, `cancelled`, `failed`, `unknown` | acceptance 已提交后由执行启动或明确控制结果收敛 |
| `active` | `completed`, `completed_empty`, `interrupted`, `cancelled`, `failed`, `unknown` | terminal convergence 一次提交 |
| `interrupted` | `active` | 仅显式 resume；必须新建 `execution_id` |
| `unknown` | `active` | 仅 reason=`execution_lost` 的显式 resume；必须新建 `execution_id` |
| `completed` | 无 | terminal；`final_item_id` 非空 |
| `completed_empty` | 无 | terminal；`final_item_id=NULL` |
| `cancelled` | 无 | terminal；对原 Turn 的 `resume_turn` 或绑定原 `turn_id` 的 `dispatch_replay` 返回 `turn_not_resumable`；新执行只能调用独立的 `replay_as_new_turn` |
| `failed` | 无 | terminal；后续独立任务经新 acceptance 创建新 Turn |

`completed_empty` 是唯一无 canonical output 的正常终态名称。`cancelled` 是吸收态；普通 `cancelled` 与被快照归属策略标记不可恢复的 fork imported history 永久不可恢复，`resume_turn` 或绑定原 `turn_id` 的 `dispatch_replay` 不创建 execution/model-call、不改变 status，并返回 `turn_not_resumable`。`history_replay` 只能在相应 owner namespace 的 history view 中生成 projection；若调用方需要重新执行，必须明确调用独立的 `replay_as_new_turn`，由该新 Turn 创建操作在 active view 分配 target-local Turn、新的 root/acceptance/initial execution 和新的 `logical_turn_ordinal`，source history 可以作为上下文前缀，source Turn/root 不能成为新 Turn 的 root，并用 `replay_of_turn_id` 保存 lineage；它不是原 cancelled Turn 的 dispatch replay，不能在同一 API 语义中既返回错误又创建新 Turn。状态、execution/control outcome 和 final item 指针的变化必须由同一 SQLite terminal convergence 事务提交。

有值的真实用户 `accepted_ingress_id` 与 `acceptance_idempotency_key` 必须分别建立 `(session_id, thread_id, accepted_ingress_id)` 和 `(session_id, thread_id, acceptance_idempotency_key)` 唯一约束，并各自一对一指向 owner thread 中的 accepted Turn。相同 key、触发来源、稳定业务身份、可用 ingress、payload hash 和 source branch 的重试返回原 Turn/root/initial execution；key 与 ingress/payload/branch 任一冲突，或 ingress 被不同 key 重用，必须返回明确 acceptance idempotency conflict，不创建或修改 Turn。跨 session fork 或跨 thread materialization 生成的 copied 值也必须占用 target SessionThread 的本地唯一空间并标记其 identity origin，不能使用 source 裸值绕过约束。

系统 SHALL 使用单个 `index.sqlite` 保存冻结的当前格式4 `rollout_format_version` 和 SQLite schema version、canonical item catalog、权威 Turn/Execution/ModelCall lineage、工具投影、reasoning 投影、checkpoint、branch、context view、assembly outcome、fork 来源、retention、`storage_commits` 和提交状态；未发布 v1/v2 canonical 离线转换及专用 staging/report 已退出支持，旧 source coordinate/offset 不作为当前运行时输入。`TurnRecord` 至少保存 `turn_id`、owner-thread-global `turn_ordinal`、`accepted_ingress_id`、`acceptance_idempotency_key`、`root_input_item_id`、`initial_execution_id`、`last_execution_id?`、`final_item_id?`、status 和 origin `source_branch_id`。SQLite 不得被定义为可以仅从 JSONL 重建完整控制状态的缓存。

本轮字段重构须把用于查找、排序、唯一性、恢复和安全判定的核心控制信息放入带 CHECK/FK/UNIQUE 约束的明确 SQLite 列或 typed projection/manifest，字段 owner 与 JSONL typed core/registry binding 对齐：例如 `projection_group` 的 ordinal/size/form、已确认工具结果身份、source revision、`ContextContribution.selection_role`/`replacement_policy`/typed source binding，以及只由 registry 分配的 `(session_id, thread_id, source_ordinal)`。普通 `extensions_json` 仅保存 namespaced/versioned opaque annotation，不建隐藏决策索引，不从它恢复核心缺失列；`payload_kind=extension` 的正文仍以 canonical JSONL payload 为事实源。SQLite 的 item catalog 与投影只复制/索引已提交 JSONL item 的必要核心字段，不能成为可与 JSONL 分歧的第二 payload 事实源；registry/assembly/control 的自身权威列继续留在 SQLite。schema writer、reader、fork快照、checkpoint codec、history/provider projector必须共用同一领域类型/序列化合同，拒绝旧实验 v2 `metadata_json` 决策路径。现有实验 v2 字段形态不要求兼容迁移或双写；正常打开不匹配新 schema 的数据要报告明确 schema-incompatible，保留原件供显式重建，不得以空扩展或默认值修补。SQLite 结构版本与 canonical 格式版本独立，由原 storage owner 分别登记。普通启动不自动迁移、清理或吸收未验收开发数据，测试数据只能按任务授权重建。

本轮不提供旧实验 v2 schema1/2/3 的兼容升级入口或旧 `metadata_json` artifact reader；这些开发数据与其升级专属接口、fixture 和测试不属于支持合同。现行 bootstrap/schema journal、事务执行与完整性校验仍归原 storage owner。未发布的 v1/v2 canonical 离线转换已退出支持，不冻结旧 writer／reader。其它已登记有序 SQLite 结构迁移仍由原 owner 显式执行，不因本次退出而删除，不授权改写真实 Home。

#### Scenario: SQLite schema 迁移

- **WHEN** 软件升级需要增加 item catalog、Turn root 或 assembly 表结构
- **THEN** 对本 capability 支持的已声明源版本，系统通过 `schema_migrations` 在事务中执行有序 migration，并更新 `database_meta.schema_version` 与 rollout format metadata；本轮明确不支持的旧实验 v2 通用 metadata 字段形态不得被自动转换或兼容读取

#### Scenario: 旧实验 v2 开发数据明确拒绝

- **WHEN** 正常启动、读取、fork 或恢复遇到旧实验 v2 schema1/2/3、旧 metadata 字段或缺少当前 typed owner 核心列的数据
- **THEN** 系统明确报告 schema-incompatible，不执行旧升级 parser、不猜补 owner/来源事实、不修改原 SQLite/JSONL/detail；开发者可按授权删除后由现行 writer 重建，普通请求不得隐式清库

#### Scenario: 扩展值不能修补缺失的核心索引

- **WHEN** item catalog 缺少投影归组或结果确认等必需 typed 字段，而 `extensions_json` 存在同名值
- **THEN** seal/read/recovery 报 schema 或 index integrity error，不从扩展推断核心事实、不推进 committed offset，也不改写 JSONL；只有结构合法的未知扩展可供审计原样保留

#### Scenario: SQLite 损坏

- **WHEN** `PRAGMA integrity_check` 或读取关键 item/Turn/view/assembly 控制表失败
- **THEN** 系统进入 `recovery_required` 并要求从 SQLite 备份恢复，不得仅扫描 JSONL 伪造 branch、checkpoint、Turn root 或 context view

#### Scenario: 核心字段集中定义

- **WHEN** 业务代码需要读写 item catalog、Turn、checkpoint、view、branch、assembly 或 storage commit
- **THEN** 操作通过统一数据库层和集中 schema/领域类型执行，必需核心字段及约束由其权威 owner 定义，不在业务模块散落另一套表名、SQL 参数或自由扩展字段决策

### Requirement: JSONL 与 SQLite 提交边界一致

`storage_commits` 的字段和组合固定为：`commit_kind`=`acceptance|execution_admission|assembly_sealed|item_convergence|terminal_convergence`，`commit_mode`=`item_bearing|metadata_only`。一个逻辑 SQLite 事务只写一条 storage commit；一个 item-bearing commit 可以包含多个 JSONL item，所有对应 item catalog 行引用同一 `commit_id`。`acceptance` 必须是 item-bearing，`assembly_sealed` 必须是 metadata-only，`item_convergence` 必须是 item-bearing，`terminal_convergence` 可以是 item-bearing 或 metadata-only；同一 terminal outcome 不得拆成两条不同 mode 的 terminal commit。真实用户首次 acceptance commit metadata MUST 在 root append 前随同一 `acceptance` item-bearing commit 冻结有序已处理 head-internal notice IDs、execution/admission/source cut 和 selection hash；相同 key 重放返回该原 metadata，不能从当前 catalog 重选。notice 元数据不属于 user payload/admission payload hash。`execution_admission` 只用于 internal execution 的首次准入：notice 形态使用 item-bearing 并原子保存真实 execution 关联与首个 runtime notice；初始 task-seed/reference 形态使用 metadata-only，原子保存冻结的 request identity/preimage 和 admission，零 item、JSONL offset 不变。两形态均不得创建用户 Turn、accepted ingress 或伪造 terminal outcome，`outcome` MUST 为 NULL；真实用户 initial execution 仍属于原 acceptance 事务，不额外写第二条 execution_admission commit。`(session_id, thread_id, commit_kind, subject_id, idempotency_key)` 是唯一幂等范围，重放时 payload、outcome、mode、record count 或 offset span 不一致必须失败。
系统 SHALL 将提交分为 sealed-before-dispatch 与 terminal convergence 两个阶段，并在 `storage_commits` 中记录 `commit_id`、`commit_kind`、subject identity、idempotency key、`jsonl_start_offset`、`jsonl_end_offset`、`jsonl_record_count` 和 outcome。`database_meta.committed_jsonl_offset` 是每个 SessionThread rollout 的单一权威 committed boundary；`storage_commits.jsonl_end_offset` 只是同一边界的不可脱离副本。每条已提交 commit 必须满足 `jsonl_start_offset` 等于事务开始时的 database meta offset、`jsonl_end_offset >= jsonl_start_offset`，并在同一 SQLite 事务成功后满足 `database_meta.committed_jsonl_offset == jsonl_end_offset`；下一条 commit 的 before 必须等于上一条 commit 的 after，metadata-only 的 before/after 相等。插入 storage commit、更新 database meta offset、item index/view/checkpoint/control outcome 必须在同一个 SQLite 事务内完成。消息投影通过 `messages.commit_id` 关联这次提交，提交以本库的 `commit_id` 定位。item-bearing commit 之前必须完成 JSONL durability barrier；reader 只能使用 database meta 这一个权威 boundary，并用 storage commit 副本作一致性校验。sealed 阶段必须先持久化不可变 `ContextAssemblySnapshot`、required detail references、plan/request hash 和 `dispatch_state=ready`，失败时不得发起 Provider request；terminal 阶段才将 canonical item、assembly terminal outcome、Turn/execution/model-call outcome、`final_item_id`、control、view、checkpoint、全部 `checkpoint_channels` 行和 database meta 收敛到 SQLite。item-bearing terminal commit 必须先将 canonical item 写入并 fsync 到该thread的`rollout.jsonl`；provider 空输出、失败或 execution lost 没有 JSONL item 时，必须使用 metadata-only/control commit，before/after offset 相等且 record count 为零。`put_writes` 可以针对已提交 checkpoint 使用独立 SQLite 事务追加 pending writes，但不得绕过上述 boundary。SQLite 提交的 JSONL offset 必须已经可靠写入文件；启动时若 database meta、storage commit chain、文件长度或 item index 不一致，必须停止并报告 commit-boundary conflict，不能自行选择另一 offset。

#### Scenario: 未提交 JSONL 尾部

- **WHEN** 进程在 JSONL 写入后、SQLite 提交前崩溃
- **THEN** 启动恢复根据 `database_meta.committed_jsonl_offset` 忽略或截断未提交尾部，并保留此前已提交的 item、Turn、assembly 和 checkpoint 状态

#### Scenario: 空输出或失败的 terminal metadata-only commit

- **WHEN** Provider 没有返回 canonical item，或执行以 failure/interrupted/execution_lost 结束
- **THEN** 系统仍以 `commit_kind=terminal_convergence`、`commit_mode=metadata_only` 原子保存 assembly、model-call、execution 和 Turn outcome，不推进 JSONL offset，不创建空 item；重复相同 commit idempotency key 只返回原结果

#### Scenario: 初始 seed/reference 内部准入不伪造 item

- **WHEN** 唯一 internal admission owner 接受没有 canonical 输入的独立派生执行
- **THEN** 同一 SQLite 事务以 `execution_admission`/`metadata_only` 保存真实 admission、execution 与冻结 request preimage，零 JSONL item且 offset 不变，不创建对话 Turn、accepted ingress 或 terminal outcome；同 subject/key 相同 preimage 返回原结果，不同 preimage 明确冲突，重启读取同一事实

#### Scenario: 内部 notice 与准入同事务

- **WHEN** 唯一 internal admission owner 接受携带首个 runtime notice 的 internal execution
- **THEN** 系统在单一 `execution_admission`/`item_bearing` commit 中保存真实 admission/execution 与首个 notice，遵守 JSONL durability barrier，不创建对话 Turn 或 terminal outcome；原 acceptance、assembly_sealed、item_convergence、terminal_convergence 的组合约束保持不变

#### Scenario: 恢复同一任务不重写任务根

- **WHEN** 可恢复 Turn 准入新的 execution
- **THEN** 原 owner 以一次 `execution_admission`/`metadata_only` 提交新执行、原 Turn 关联及队列位置，复用原任务根与冻结事实

#### Scenario: sealed 提交与终态提交分离

- **WHEN** sealed-before-dispatch 已提交但进程在 dispatch 前或 terminal convergence 前退出
- **THEN** 恢复保留原 sealed plan；`dispatch_state=ready` 表示尚未确认发出，可用相同 assembly/model-call identity 继续或显式终止；已开始 dispatch 且缺少已提交完整模型 carrier 与同 owner checkpoint 完成证明的 call 必须以 `terminal_convergence`/`metadata_only` 的 `unknown/execution_lost` 收敛，不得假设成功。只有满足 itemized identity requirement 的全部非终态 pending `send/read/wait` 证明条件时，才能续接原 checkpoint；不得仅凭 `unknown/dispatched` 字段推断模型完成或重新发出原 Provider request

#### Scenario: SQLite 提交后恢复

- **WHEN** SQLite 事务已经提交但进程随后崩溃
- **THEN** 系统根据已 fsync 的 JSONL 和 SQLite 提交记录恢复该批 canonical item，不得回退已提交的 Turn `final_item_id` 或 assembly outcome

#### Scenario: 任务接受事务中断
- **WHEN** 非用户任务根已追加而 acceptance 尚未提交，或已提交但生产者未收到回执
- **THEN** 前者只按原 committed offset 恢复；后者沿原幂等 key 取得同一个根、Turn、队列及初始执行，历史不出现半条任务

### Requirement: SQLite 能按 offset 快速定位消息

系统 SHALL 在当前格式4的 `item_catalog` 保存物理 sequence、稳定 identity、可选 `turn_id`、`semantic_kind`/`payload_kind`、status、JSONL offset/length、logical `payload_length`、`source_revision`、content hash 和 commit_id，并为 `(turn_id, item_sequence)`、Turn root、view logical ordinal、`wire_role`/`semantic_kind` 和 checkpoint view 建立索引。原 Item catalog／projection 与 view membership MUST 提供每个 `expandable_activity` 逻辑 Item 的 item_id、物理 sequence/offset reference、producer/tool relation、created time 和相邻计数成员 elapsed；不另建 turn_item_projection、Part 轮廓或第二索引；首项elapsed基于Turn acceptance/root，Turn duration基于terminal时间。`item_count`必须由同revision投影成员计数，不能由`last_item_sequence - first_item_sequence`、JSONL首尾区间、物理邻接或DOM容器数量推导；聚合tool summary与重复carrier不能建立额外成员，显式Turn-member compaction summary必须建立一个成员，时间缺失/倒退或revision不一致必须显式失败。busy thread的queued root可与旧execution后续item物理交错，因此Turn成员不要求形成连续sequence。旧 message-line 坐标不进入正常 history/Provider/checkpoint/runtime，不保留 staging/report 或兼容 fallback。当前 `messages` 的 checkpoint 消息组 locator 继续由原 writer 维护，不与旧 message-line artifact 混同。`payload_length` 是按 payload schema 编码的正文 bytes，不是 JSONL line length；`canonical_history` 的 `ContextRef.content_length` 只能来自该字段并经 payload/hash 复核，request-only/overlay 必须来自同一 assembly 的 sealed detail/contribution source manifest，`tool_set` 必须来自同一 plan/assembly 的 ToolSetSnapshot manifest；三者都不能使用 JSONL offset/length 或 wire message 长度替代。读取单个 Turn 或窗口时不得从 JSONL 文件头线性扫描到目标。

#### Scenario: 读取中间 Turn

- **WHEN** 调用方请求游标附近的 Turn
- **THEN** 系统先通过`context_view_turns`、`TurnRecord.root_input_item_id`和该Turn的显式逻辑membership/projection找到有序成员，再只读取这些成员命中的item offset/length；不得把first/last sequence之间的其它Turn或ambient item吸收进来

#### Scenario: 快速找到 Turn 开头

- **WHEN** 调用方需要加载或解析一个 `turn_id`
- **THEN** 系统直接读取 `TurnRecord.root_input_item_id`/sequence，不根据第一个 wire role、首个物理 item 或 `MIN(item_sequence)` 猜测 Turn root

#### Scenario: 读取大型工具结果摘要

- **WHEN** 调用方只请求工具名称和状态
- **THEN** 系统从 SQLite tool projection 返回摘要，不打开大型 tool result JSONL 正文

### Requirement: Context view 通过 SQLite 范围表达

系统 SHALL 使用不可变 `context_views` 和持久逻辑membership segment/reference表达有效 canonical history context，不得复制完整messages/items正文数组。每个segment必须按`logical_item_ordinal`解析为显式item refs或对父view已验证segment的切片；只有底层物理sequence连续、区间内每个已提交item都属于该segment且无queued Turn/ambient/其它execution排除项时，才可压缩为JSONL range，并必须保存成员数、端点identity和membership hash。resolver必须验证hash和成员，不得把首尾sequence/offset之间的所有行视为当然可见。Turn membership MUST 支持按 view-local 唯一的 `logical_turn_ordinal` 分页，以及按 `turn_id` 定点读取原 `root_input_item_id`。本库内的关联可以使用不可变整数坐标。Fork 来源继续由原分支、view 和冻结操作记录提供；复制 Turn membership 不改变 `TurnRecord.turn_ordinal`、`source_branch_id` 或 root identity。request-only reference和source overlay reference不属于普通canonical history view membership；assembly在解析view后必须独立执行context reconciliation。同prefix epoch只允许精确复用overlay并尾部追加；rewind重建由新epoch从冻结的Registry activation snapshot恢复tracked published完整revision，不从被隐藏lineage重新注入cutoff后delta，也不读取当前源。pending runtime notice 不成为普通 Turn root 或普通 Turn 分页成员。internal admission 的 notice（若有）及自身 response items 的 display_only membership 和私有执行恢复，统一消费 checkpoint-history-loading requirement「内部 execution history 由持久 admission 独立加载」；初始 seed/reference 没有 notice，也必须保持自身输出的明确成员关系与 checkpoint 协议闭合。公开 internal canonical lane 的资格与分页则只消费该 capability 的「同一历史游标有界推进 Turn 与内部 execution」，没有唯一安全 display notice 的 seed/reference 不产生公开展示项。Provider canonical history 不吸收这些展示成员，当前 execution 私有输入与自身输出由 admission 执行请求恢复路径保持协议闭合。普通祖先定位 SHALL 使用每个 view 的单个跳点按深度跳转；原 parent 边保持权威，显式完整校验沿该链核对环和跳点。

普通分页与历史定位 SHALL 按 view 标识和现有有序成员、Turn 定位索引读请求窗口，读取成本为索引定位加返回窗口，禁止为分页展开祖先链或读取完整历史。消息频道选集使用同一组冻结成员。重复提交同一 checkpoint 的有序消息范围只以一条紧凑字段保留。 Fork 的前缀索引 SHALL 直接使用 view 的块引用及块内最早的 context 序位。用来定位可见回复的消息索引 SHALL 仅保存文本存在、截断和工具调用标志，展示正文继续从原 canonical Item 及其有界投影读取。

#### Scenario: queued Turn 与旧 execution 物理交错

- **WHEN**Turn B的queued user root先取得较大的physical sequence，Turn A随后追加tool result和final item，使A/B成员在JSONL中交错
- **THEN**A、B的`turn_item_projection`和view membership仍分别按逻辑ordinal返回正确成员、计数、计时与执行顺序；任何range优化都不得把B root计入A或让B在A terminal前进入旧execution context

#### Scenario: rewind 到历史前缀

- **WHEN** 用户将 active head rewind 到历史 checkpoint 或 canonical item anchor
- **THEN** 系统创建新 branch 和新 view，引用目标 view 的有效前缀并隐藏旧后缀，不修改旧 canonical item

#### Scenario: pending runtime notice 不拆分 Turn

- **WHEN** 被中断 execution 产生 pending runtime notice，随后用户提交新的 user input
- **THEN** 新 view 可以通过 ambient/assembly reference 使用该 notice，但 Turn 分页和 Turn root 从新的 `root_input_item_id` 开始

#### Scenario: compaction 保留摘要和后缀

- **WHEN** compaction 生成摘要并保留近期 canonical item
- **THEN** 系统追加不可变 `compaction_summary` item，创建精确引用摘要和所选后缀的有序 membership/segment，不复制旧正文，也不把 provenance 或被排除的物理中间行加入可见上下文

#### Scenario: view 引用非法

- **WHEN** view reference 指向不存在的 view、错误 owner/branch、无效 item、成员越界或形成循环，或成员数、端点 identity、membership hash 不匹配
- **THEN** projection、detail 和 full 读取均返回明确的 context view/integrity error，不返回部分历史、不按物理首尾区间猜补成员

### Requirement: SQLite 保存完整 LangGraph checkpoint envelope 和逐 channel 状态

创建运行态 checkpoint 时，系统 SHALL 在精确 SessionThread 的 `checkpoints` 保存 checkpoint_id、namespace、parent checkpoint、branch、view、commit、checkpoint version、timestamp、metadata、`versions_seen` 和 `pending_sends`。系统 SHALL 在 `checkpoint_channels` 为 `channel_values`、`channel_versions` 和 `updated_channels` 的并集保存每个 channel 一行。

`messages` channel 的行 SHALL 使用该 checkpoint 冻结的 canonical selection/view 指针，不保存完整 messages 数组；LangChain messages 仅由该 selection 投影生成，正常恢复不读取 v1 carrier；其它 channel SHALL 通过明确历史 owner、namespace、channel 与 version 的不可变正文引用保存序列化值、值状态、serializer、长度和 hash，checkpoint 保存完整逻辑快照所需的引用与 updated 顺序；仅新版本保存正文，未变化的大对象不重复序列化。checkpoint metadata、channel BLOB、`versions_seen` 和 `pending_sends` 都不得重复保存完整 messages 数组。

检查点使用各自的提交控制序号排序。只更新运行图且继承当前历史和消息选集时，检查点共享原冻结 view 和 messages 指针。结清且无活动引用的旧 checkpoint 可以由 checkpoint owner 退役运行态，继续保留历史坐标、固定消息选集和后续 Delta 恢复仍需的依赖。压缩前已退役的中间图节点与其父节点具有相同提交、历史选集、消息选集和上下文来源时，owner 可以在同一事务收拢父链。回退、Fork 和独立控制边界引用的节点以及其它 Delta 通道依赖继续保留。当前分支 head 与仍需恢复的运行态继续遵守完整 checkpoint 合同。

#### Scenario: 恢复最新 checkpoint 的全部 channel

- **WHEN** LangGraph 请求一个 thread 的最新 checkpoint，且 checkpoint 同时包含 messages、计数器、任务状态和 provider 状态 channel
- **THEN** saver 从 SQLite 恢复 checkpoint envelope、逐 channel version、`updated_channels`、所有非 messages channel 和 pending writes，并通过 messages channel 的 selection/view 指针投影可执行的 LangChain BaseMessage 列表

#### Scenario: messages channel 使用 checkpoint view

- **WHEN** `checkpoint_channels` 中存在 `channel_name=messages` 的 channel 行
- **THEN** 该行必须定位该 checkpoint 冻结的完整 messages selection view 与 canonical 正文，恢复时使用该选集作为本地基准，不读取当前 active view，不把 canonical 审计 view 混作有效消息选择，也不从 checkpoint BLOB 读取完整 messages 数组

#### Scenario: 区分缺失 channel 和 None channel

- **WHEN** 一个非 messages channel 没有出现在 `channel_values`，或明确保存了 Python `None`
- **THEN** 前者以 `value_state=absent` 恢复为缺失 channel，后者以 `value_state=present` 解码为 None，不得把两种状态混淆

#### Scenario: 未变化的非 messages channel 仍属于当前快照

- **WHEN** 新 checkpoint 中某个非 messages channel 的值与 parent checkpoint 相同
- **THEN** 当前 checkpoint 保存自己的 `checkpoint_channels` 行与同一不可变版本引用，不再次保存正文；恢复独立对象，不隐式读取 parent/latest channel 来代替当前快照的明确引用

#### Scenario: 恢复历史 checkpoint

- **WHEN** 调用方请求已经被后续消息覆盖的历史 checkpoint
- **THEN** 留存的 checkpoint 使用其固定 view 和 channel rows。已退役的运行态提供历史坐标和留存内容。已收拢的中间图节点按 ID 查询时明确报告不存在，用户可见的历史切点仍可用于回退和 Fork

#### Scenario: checkpoint namespace 隔离

- **WHEN** 同一 thread 在多个 `checkpoint_ns` 下保存 checkpoint，并分别调用最新、按 ID 和列表查询
- **THEN** 每次查询都必须把请求 namespace 作为 checkpoint 条件；不同 namespace 的 checkpoint、parent、channel 和 pending writes 不得互相命中
- **AND** namespace 不存在时返回该 namespace 的空结果或明确缺失错误，不得借用另一个 namespace 的 active head

#### Scenario: 恢复 checkpoint-level 状态

- **WHEN** checkpoint 包含 `versions_seen` 或 `pending_sends`
- **THEN** `get_tuple` 使用 checkpoint 保存的 serializer、长度和 hash 恢复原始结构；serializer 缺失或 hash 不匹配时返回明确 checkpoint 数据错误

#### Scenario: 版本引用冲突或缺失

- **WHEN** 同一历史 owner/namespace/channel/version 被提供不同内容，或引用的正文缺失、serializer/长度/hash不匹配
- **THEN** 明确报错且不发布当前checkpoint，不覆盖既有值，不静默继承parent或最新值

#### Scenario: 官方增量 channel

- **WHEN** LangGraph 提交 messages 增量，或同一 checkpoint 中另有需要祖先重放的 Delta channel
- **THEN** Saver 将已应用的 messages 冻结为完整选集，同步和异步直接读取该基准；其它 Delta channel 仍按官方版本、基准和父链顺序恢复，所需依赖缺失时报告错误

### Requirement: pending writes 可恢复

运行态未退役时，系统 SHALL 在精确 SessionThread 的 SQLite 保存 LangGraph pending writes 的 checkpoint、task_id、task_path、channel、写入顺序、serializer、值 BLOB、长度和 hash，并保持同步/异步 saver 的 parent checkpoint 契约。

#### Scenario: 恢复 pending writes

- **WHEN** checkpoint 存在尚未合并的 pending writes
- **THEN** `get_tuple` 和对应异步接口按 task path、task_id、channel 和 write_index 返回与 LangGraph 契约一致且顺序稳定的 pending writes

#### Scenario: 回收已应用的历史消息写入

- **WHEN** Thread 已结算且没有暂停或待采用的上下文切换，一条已发布的消息写入已有同 namespace 的已提交子 checkpoint，所属 checkpoint 已离开所有分支 head 且没有有效保留引用
- **THEN** 后台维护可删除该条历史增量，保留原 checkpoint 身份、冻结选集、当前运行恢复和历史分页所用的视图

### Requirement: Saver 内部读取入口区分 projection/detail/full

系统 SHALL 由 `RolloutCheckpointSaver` 提供唯一业务层读取入口，并在内部使用 `RolloutContextReader`。`projection` 只读取 SQLite 投影和命中的小型 canonical item，`detail` 读取指定 Turn/item 的 bounded JSONL 内容，`full` 才将精确 canonical selection 投影为完整 BaseMessage 列表。业务调用方不得直接依赖 Reader 或组合低层 SQLite 和 JSONL primitive；正常路径不打开 v1 carrier。

#### Scenario: Web summary 不 materialize full

- **WHEN** Web 请求默认 Turn summary 或固定窗口历史加载
- **THEN** Saver 通过内部 reader 只执行 projection，不构造完整 checkpoint messages 列表

#### Scenario: 工具详情 bounded 读取

- **WHEN** 用户请求当前 Turn 的 tool_call 和 tool_result
- **THEN** Saver 通过内部 reader 只读取该 Turn 显式逻辑成员命中的 item，并执行单项、Turn 和总响应预算，不吸收物理交错的其它 Turn 或 ambient item

#### Scenario: LangGraph full 恢复

- **WHEN** checkpoint saver 需要交给 LangGraph 可执行的消息列表
- **THEN** reader 显式使用 full 模式，按照该 checkpoint 的冻结 canonical selection 与工具关联生成顺序正确的 BaseMessage，不使用当前 active view 或旧 message carrier 替代

### Requirement: final response、tool summary 和 reasoning 由 SQLite 投影定位

系统 SHALL 在 SQLite 的 Turn、Item projections、tool relations 和 reasoning projections 中保存 final response pointer、工具摘要、reasoning 摘要和 encrypted reasoning 元数据。最终响应必须由 `TurnRecord.final_item_id` 指向 canonical `assistant_output` item；`assistant_text` 与 `final_response` 是 projection。以终态提交写入的 final item 为准，不从 provider phase 或正文内容推断。
`Turn.status=completed` 时 `final_item_id` 必须非空；`completed_empty`、`interrupted`、`cancelled`、`failed`、`unknown` 以及未成功 finalization 时必须为空。`cancelled` 只表示明确停止的不可运行历史状态，不得投影为成功 final response。

#### Scenario: 中间 assistant output 与最终响应并存

- **WHEN** 一个 Turn 包含中间 `assistant_output`、tool_call 和最终 `assistant_output`
- **THEN** `turn_finalize.final_item_id` 指向的 canonical item 才作为 `final_response`，其它可见文本只属于 `assistant_text` projection

#### Scenario: 没有 finalization

- **WHEN** Turn 只有 partial、failed 或 unknown assistant output，没有成功的 `turn_finalize`
- **THEN** `final_item_id` 保持为空，历史不得把最后一条 assistant item 猜测为 `final_response`

#### Scenario: encrypted reasoning 默认读取

- **WHEN** assistant output 包含 provider encrypted reasoning
- **THEN** Web 默认只返回 SQLite 中的安全摘要和存在标记，不返回或解密 encrypted payload

### Requirement: canonical carrier 与工具调用顺序必须可无损恢复

格式4以独立的语义 Item 保存 canonical 正文；保留 provider carrier 所需的类型、关联和顺序。不可变 payload 由 Item 的 `content_hash` 覆盖。SQLite 通过 Item locator 记录对应 JSONL 字节范围，按正文详情需求有界读取并校验记录，不另建通用 `item_parts` 索引。

格式4 SHALL 将标准化正文和 provider item identity 归一到 canonical `assistant_output`／`reasoning` Item，LangChain projector 按原顺序恢复相应 `AIMessage`。`AIMessage.tool_calls` 的执行语义由独立 `tool_call` Item 表达；`ToolMessage` 由 `tool_result` Item 和 `tool_call_id` 投影生成。 `tool_invocation_id`、`tool_call_id`、`tool_attempt_id` 在所属 SessionThread owner namespace 内唯一；一个 logical invocation 可以有多个 retry/resume call attempt，一个 call attempt 至多一个 tool attempt，一个 tool attempt 至多一个已提交 result，旧 attempt 通过 `retry_of`/`resumes` 保持不可变。只有 active lineage 中成功 completed 且未 superseded 的 result 可以作为 replay input。SQLite SHALL 通过稳定 Item identity 定位内容，沿 view 的逻辑序号恢复顺序。

#### Scenario: 一个 assistant 同时包含多种 content carrier 和工具调用

- **WHEN** provider 返回 reasoning、summary、thinking、redacted thinking、text 和两个 tool call
- **THEN** canonical history 保留对应 Item 的来源顺序和 tool identity；LangChain full projection 可以生成合法的一个或多个 `AIMessage` 与关联 `ToolMessage`，但不把 `assistant_text` 当作 canonical item

#### Scenario: 工具卡片合并不改变 canonical 顺序

- **WHEN** 一个 tool_call item 与后续 tool_result item 通过相同 `tool_call_id` 关联
- **THEN** Web detail 可以把它们投影为一个工具卡片，但 canonical item 顺序和 LangChain 执行投影仍保留独立的调用/结果关系

#### Scenario: 一个 human 同时包含文本、附件和预览

- **WHEN** 用户输入依次包含文本、规范附件 URI 和模型实际使用的图片预览
- **THEN** 用户输入在当前格式4保存有序 canonical 内容及稳定附件关联，checkpoint/assembly 按原 immutable asset/version owner 保存的冻结输入恢复当时实际使用的版本与预览并核验 hash，不读当前附件文件补洞
- **AND** 文本、附件和预览的投影顺序保持；SQLite 只保存身份、版本、hash/length 和有界定位信息，不另建预览正文副本，也不要求正常 reader 读取旧 HumanMessage carrier

### Requirement: 历史和 live 必须共享语义响应模型

系统 SHALL 让历史 summary、历史 detail 和 live 流式事件适配到同一个有序 `TurnResponsePart` 语义模型。历史 summary 可以省略中间事件，历史 detail 必须通过 canonical Item identity、逻辑顺序及 tool relation 恢复这些事件；前端不得为历史和 live 维护两套独立排序或渲染模型。

#### Scenario: 历史 summary 与 live 使用同一渲染器

- **WHEN** live 流式事件包含 text/reasoning 增量，历史首次加载只包含 final text、tool summary 和 reasoning summary
- **THEN** 两者都能转换为带 `part_id`、`source`、`projection` 和 `status` 的统一 response part，前端使用同一个 renderer；历史 summary 缺少的中间 part 不得被伪造为 live delta

#### Scenario: 历史工具详情展开

- **WHEN** 用户点击某个 Turn 的工具详情
- **THEN** 前端通过 Saver detail API 获取该 Turn 的 canonical tool_call/tool_result 与中间 response parts，按稳定 identity 使用 detail projection 补齐或替换对应 summary projection，不直接读取 JSONL、不拼接伪事件、不改变 canonical 顺序

### Requirement: 跨 provider 恢复必须按能力过滤 reasoning

系统 SHALL 在 LangChain 与原生 Provider 请求投影中保留 canonical history 的可见文本、tool-call/result 关联和最终响应；encrypted reasoning 只有在目标 provider 与来源 provider 匹配且目标 provider 声明支持回放时才可进入请求 payload。跨 provider 切换必须过滤目标无法识别的 encrypted reasoning payload，不得因此丢失其它选中内容或破坏 canonical 顺序，且不得修改原 canonical item 或冻结输入。

#### Scenario: 从 reasoning provider 切换到不识别 encrypted reasoning 的 provider

- **WHEN** 历史 reasoning item 包含来源 provider 的 encrypted payload，当前模型使用另一个不支持该 payload 的 provider
- **THEN** 请求投影只保留选中的用户输入、可见 assistant 文本、tool_call/tool_result 和最终响应；encrypted payload 被过滤，历史 checkpoint、assembly 与 JSONL 不被修改

#### Scenario: 切回原 provider

- **WHEN** 当前 provider 与 encrypted reasoning 的来源 provider 相同，并声明 `reasoning_content_replay` 或 Responses reasoning 回放能力
- **THEN** 对应 projector 可以按原 canonical item/part 顺序回放该 payload，不把服务端 response item 的 id/state 原样带回下一次请求，也不读取旧 v1 carrier

### Requirement: 大型正文只保存在 JSONL

系统 SHALL 将大型 canonical assistant output、工具参数、工具结果和 encrypted reasoning 正文完整保存在对应 thread rollout JSONL。SQLite 只能保存类型、状态、长度、哈希、有界投影和 offset/length；`ContextPlanDetailStore` MUST 位于由 session catalog与thread catalog/resolver定位的真实thread node下的精确相对路径 `rollout/context-plan-details/<assembly_id>/<detail_id>`，不得写入全局 `${BACKYARD_HOME}`、workspace attachment blob store或按显示名定位。该物理 detail store 只服务已分配 assembly 的 sealed manifest；unsealed plan 不得创建或解析 assembly detail path。`detail_id` 是 assembly 内 target-local 的不可变物理叶名；sealed `detail_ref` 是不暴露物理路径、规范化为 `{session_id, thread_id, assembly_id, detail_id}` 的逻辑 typed reference，由 resolver 唯一映射到该路径，调用方不得自行拼接路径。它只允许保存 request-only prompt、middleware 输入和 assembly 诊断详情，必须绑定同一 `session_id`/`thread_id`/`assembly_id` 并受 visibility/protection、retention/GC 和显式 detail capability 控制；credential/token/secret 的存储归来源凭据 owner，attachment live 正文归原目录 owner，历史已用版本归原 immutable asset owner；detail owner 只保存其合同允许的单份精确上下文正文，sensitive 只约束访问和默认外部脱敏。detail store 不得保存可替代 canonical item正文或attachment blob的第二副本。

#### Scenario: 默认工具摘要

- **WHEN** 调用方只请求 tool_summary
- **THEN** 系统只访问 SQLite tool projection，不解析大型工具参数和结果正文

#### Scenario: 显式读取大型正文

- **WHEN** 调用方明确请求大型 tool_call 或 tool_result
- **THEN** 系统通过 SQLite offset 读取 JSONL，并在超过预算时返回明确的 truncated 状态

### Requirement: rollout storage 必须以 SessionThread 为物理与事务 owner

系统 SHALL使用`(session_id, thread_id)`解析一个唯一的rollout JSONL、SQLite index、checkpoint control state、detail store和ContextStore transaction node。Session node的`session-control.sqlite`内thread catalog表是Thread 位置、main pointer 与创建时 GraphBinding 的权威索引，并与collaboration ledger/fanout及publication journal共享Session级事务；`session.json`不得保存可变main pointer/catalog。storage resolver MUST先验证catalog再定位thread node，不能扫描磁盘吸收目录，也不能把session root、其它thread node或`checkpoint_ns`当作回退路径。每个thread的`committed_jsonl_offset`、item sequence、Turn ordinal、source revision、active view和ToolSet applied revision都相互独立；Session control数据库不得保存这些thread-local canonical事实。

storage resolver MUST 在读取catalog或构造路径前用共享canonical validator验证恰为36-byte ASCII的`ses_[0-9a-f]{32}`与`thr_[0-9a-f]{32}`外形，并按 `migrate-identifiers-to-uuidv7` 的 `uuidv7-identifier-profile` 校验payload位 profile；落盘前还须验证完整path预算。任何超长、Unicode、分隔符、`.`/`..`、百分号编码、不符合该 profile 的 payload、错误前缀或大小写必须显式失败且不产生目录；resolver不得清洗、截断或以hash leaf/旧ID alias绕开该约束。

正常 runtime MUST 仅采用 thread-qualified rollout 物理路径和含 `thread_id` 的 operational detail/plan/assembly locator，不保留 session-root `rollout/` 第二落点；旧字段只能作为一次性 migration lineage 读取，正常 runtime不得继续生成。

主thread的相对locator MUST是`threads/{main_thread_id}`；非主durable thread的相对locator MUST是`threads/YYYY/MM/DD/{thread_id}`，其中日期来自thread不可变UTC `created_at`，不得额外增加hash shard。两类目录叶名都必须严格等于`thread_id`，且locator一经提交不可因日期变化、重启、显示名或thread kind变化而重写。可预测的主路径也不得绕过catalog/resolver。

聚合入口 MUST NOT 通过继续追加 Mixin 承载新职责：`RolloutStorage`（`app/services/infrastructure/rollout_context/storage/service.py`）与 `RolloutCheckpointSaver`（`app/services/infrastructure/rollout_context/checkpoint/saver.py`）等聚合入口 MUST 收敛为 storage/checkpoint/assembly/operations/mapping 等聚焦职责边界下的薄 facade，新增职责 MUST 落到对应聚焦模块（storage/checkpoint/assembly/operations/mapping 等），聚合入口作为类定义直接基类的 Mixin 集合 MUST NOT 净增长；已存在的大文件拆分义务只增不减。

#### Scenario: 两个 thread 不能共享 offset 或上下文事实

- **WHEN** 同一 Session 的 main thread 与 delegated child thread 都提交 item 或 checkpoint
- **THEN** 各自只推进自己的 JSONL/SQLite transaction；任何一方失败、rewind、compaction 或 ToolSet rebase 均不得改变另一方的 offset、active view、source state 或 sealed assembly

### Requirement: rollout 定位必须收敛为 thread-qualified 的单一落点

系统 SHALL 把上一条「(session_id, thread_id) 为物理 owner」落到唯一一组可机械核对的落点上，禁止 session 级 `rollout/` 与 thread 级落点双轨并存：

- rollout 物理节点、`index.sqlite`、`rollout.jsonl` 与 thread 级 control state MUST 位于 `(session_id, thread_id)` 解析出的 thread node 下，相对 session node 的 locator 对 main thread 恰为 `threads/{main_thread_id}`、对非 main durable thread 恰为 `threads/YYYY/MM/DD/{thread_id}`；`RolloutStorage` 的 `root()`/`index_path()`/`jsonl_path()` MUST 接受 `(session_id, thread_id)` 并解析到 `<thread_node>/rollout`，MUST NOT 继续解析到 `<session_node>/rollout`，也 MUST NOT 把裸 `session_id` 或 `checkpoint_ns` 当作 thread identity 使用。
- 每个 thread MUST 拥有各自的 `index.sqlite` 与 `rollout.jsonl`；`database_meta` 的单行 `singleton_id=1` 语义只在该 thread 自己的 DB 内成立。不同 thread MUST NOT 共享同一 rollout DB、`committed_jsonl_offset`、`last_item_sequence`、`source_overlay_epoch` 或 `last_control_sequence`；线程级隔离 MUST 由「每 thread 独立数据库文件」实现，MUST NOT 退化为在单一 Session 级 DB 内用 `thread_id` 列区分同一份 control 状态的第二套形态；同一 Session 的 main/child 之间任一 control 状态的变化都不得被另一方观察到。
- detail store 与 context source control 的 rollout 根 MUST 来自唯一 thread node，MUST NOT 来自 session node；detail_relative_path 只解析原单份正文，不保留 protected_detail_relative_path、ContextDetailKeyStore、redaction key 或第二密文落点。
- `ThreadExecutionQueue` 的调度控制 MUST 位于精确 Thread 的 `<thread_node>/rollout/index.sqlite`，与该 entry 的 canonical acceptance/internal admission 及原 `storage_commits.commit_id` 在同一 SQLite 事务提交。Session pending API 只聚合权威已发布 Thread 的队列投影，不维护 Session 级 JSON、第二队列数据库或双写副本；正文和附件只通过原 canonical/admission 引用读取。跨 Thread 聚合顺序仅用于展示，不建立 Session 全局执行 FIFO。
- Session 级物理存储（message stream、trace、LLM request log）MUST 继续由 Session node 作为唯一物理 owner 并按 session 定位，MUST NOT 移动、拆分或复制为 thread node 下的独立物理存储。message stream 与 trace 为暴露和校验实际 thread 身份所需的 API/SSE/cursor/cache/index 逻辑引用 MUST 携带 `thread_id`；这类逻辑身份隔离不改变其 Session 物理路径和 owner。Trace 的 Job 归属复用已提交创建/启动索引事实，不新增可变归属表；缺失、冲突或跨 Session 的归属明确失败，不能默认分配给 main。thread 化物理范围以本条落点清单为界。

#### Scenario: 执行输入与待执行控制在同一 Thread 事务发布

- **WHEN** 真实用户或内部消息入口接受一个需要新 execution 的请求，或在 acceptance 提交、领取、创建 task、执行终态的任一边界进程退出
- **THEN** 未提交的输入和队列控制共同不可见，已提交 entry 按原 admission commit cursor/Job identity 恢复；领取尚未启动不能永久丢失，旧 generation 不得重复执行或误结算新 holder，且没有 Session pending JSON 正常读写

#### Scenario: main 与 child thread 的 rollout 落点互不重叠

- **WHEN** 同一 Session 的 main thread 与一个 delegated child thread 各自首次写入 rollout
- **THEN** 两者分别解析到 `threads/{main_thread_id}/rollout` 与 `threads/YYYY/MM/DD/{thread_id}/rollout`，持有各自的 `index.sqlite`/`rollout.jsonl` 与单行 `database_meta`；任一方推进 offset 或 reset 均不改变另一方的 `committed_jsonl_offset`、item sequence 或 control sequence

#### Scenario: session-only 定位不得冒充 thread 定位

- **WHEN** 调用方只提供 session_id 而要求 rollout/index/JSONL 落点，或提供 canonical `thr_` thread id / 裸 `main` 别名充当 session_id
- **THEN** resolver 显式失败并指明缺少或错误的 owner 维度，不得回退到 session 级 `rollout/`、不得以 session node 冒充 main thread node、也不得把 `checkpoint_ns` 升级为 owner

#### Scenario: 单份 detail 归入 thread node

- **WHEN** 为某个 assembly 写入或读取 request-only detail
- **THEN** 唯一正文位于该 thread 的 thread node 下的 `rollout/context-plan-details/<assembly_id>/<detail_id>`，同一 Session 的另一 thread 不能经 session node 读取或写入这些 detail；不创建本地密钥或第二密文落点

### Requirement: 附件目录与历史冻结输入必须由原 owner 分工保存

上传正文 SHALL 由 `managed-attachment-directories` 定义的工作区目录 owner 保存，每次独立上传拥有稳定目录身份、冻结 UTC 日期和受检 locator；相同 digest 只证明具体文件字节一致，MUST NOT 合并可变目录或复活已明确删除的身份；释放工作副本后按原身份重建不属于复活。目录 catalog 是原件版本／来源、工作副本、预览、精确 Thread 关联、ingest/fork claim、必要保留承诺及待处理／释放／重建可用性的唯一权威；canonical item、模型、API 和跨端传输中的资源关联 MUST 使用规范 URI；正文、展示和诊断按统一 URI owner 的字段职责保留原生信息，不建立第二定位关系。文件 child、访问授权和旧历史来源解析分别消费唯一 URI owner 及原附件 owner，不从 digest 猜测消费 Thread 或跨端 alias。

上传 SHALL 先冻结消息 ID，在 topology shared → 单 Session gate 内核对 catalog、Thread 与 lifecycle generation 并建立原 durable attachment pin，再以稳定 operation identity 建立目录 ingest，冻结 pin/preimage、独立目录身份、staging 和最终 locator。正文写入与 durability 由原 holder 保护，在 Session gate 外完成；发布前重新取得短 gate，核对原 pin/fence/Thread，在同一附件 catalog 事务发布目录、文件版本、关联和 ingest。pin 与附件 catalog 是显式跨库 saga，MUST NOT 假设两个 SQLite 原子提交；同 operation 不同输入冲突，旧终态 intent 不重开，未登记文件不扫盘吸收。

正文发布 MUST NOT 提前结清 pin。普通用户或非用户任务 acceptance、Thread 引导的 canonical 接收、或有附件的纯通知来源提交后，才由相应 canonical owner 核对精确使用事实并结算原 pin。纯通知不创建对话准入。轮内引导依靠 canonical 接收及采用关系核验附件；作为新轮根消费时才产生本轮准入。普通执行列表缺项不能证明附件没有被接受。恢复先确认原上传 holder 已排空，定点核对原消息、ingest 与 fork 保活。未接受的失败消息只释放其精确关联，不释放同 Thread 其它已接受输入；已接受但 pin 未结算的窗口必须保留目录及相应已提交引用，旧 fencing token 不得再次结算。Session/Thread 删除关闭准入后，排空已有 writer，按冻结操作与 locator 收敛 pin/ingest，不能向已删除 owner 补挂引用。锁序仍为 topology → 至多一个 Session gate → 至多一个 SQLite 写事务，不能跨正文 I/O、网络或模型持有 Session gate。

fork SHALL 复用原 journal/claim/publication 与 copy operation holder：同工作区复用目录身份并建立目标关联，跨工作区只导入冻结 manifest 和已核验文件，经既有 files/chunk 传输。capture 后不得读取 live 目录补造过去版本；失败、取消与目标删除须等待原 writer 退出并只结算本次 claim/关联，迟到回执不能复活目标。旧 v2 snapshot、canonical 原始身份与 hash 保持原文，schema 3 仅作显式离线迁移输入，不保留线上 blob writer、owner-ref 双读或 digest claim 回退。

最后 Thread 关联实际解除后，原附件 owner SHALL 在无 queued 输入、有效 fork claim、经核实处理进程或其它有效占用时，对照初始可重建基线检查目录：用户新增、修改或删除的文件／处理结果存在时保留现有目录，不自动到期；未修改且目标端原件版本可靠时释放物理工作副本，保留原身份、URI、原件版本及历史依赖。自动预览和单纯读取不算修改，原有处理结果不因下次无新增写入而丢失，明确删除结果回到基线后可释放。runtime 关联包含 tracker 实例和 generation，旧代释放不能移除新代关联。关联、operation、释放与重建 SHALL 沿原目录锁及占用事实互斥结算；访问／Shell／fork 沿原 owner 按原 URI 重建，不访问当前源文件补原件。失败保留目录及原因，待处理和释放／重建中断由原 catalog 定点恢复，不增加队列、lease 或周期 GC。schema 4 和既有 schema 3 离线转换及旧明确保留承诺按附件 owner 的新版迁移合同处理。checkpoint/assembly 的精确输入版本仍归原 immutable asset/version owner，MUST 从冻结内容重建并核对 request_hash，释放工作副本不能删除其依赖或改变历史身份。

#### Scenario: 相同正文独立上传

- **WHEN** 两次独立上传的原件字节相同，或发生在 UTC 日期边界两侧
- **THEN** 两次上传分别冻结独立目录身份和自己的日期；同 operation 重试复用原目录，其它上传不共享可变派生区或合并关联

#### Scenario: 正文已发布但消息尚未接受时崩溃

- **WHEN** 目录与关联已发布，消息尚未接受，随后原上传进程退出
- **THEN** pin 保持非终态，恢复按原消息和 ingest 定点释放失败关联并结算 pin，不改变同 Thread 已接受输入或其它目录

#### Scenario: 消息已接受但 pin 尚未结算时崩溃

- **WHEN** canonical 接受事务已提交，进程在 pin active 或 settling 状态退出
- **THEN** 恢复核对原消息与附件使用事实后结算原 pin并保留 queued 目录；旧 fencing token 失效，正文/索引冲突明确拒绝

#### Scenario: 目录 durable 后、catalog 发布前崩溃

- **WHEN** 进程完成原 ingest 指定目录的原子发布和 durability，但尚未提交 catalog 可见性
- **THEN** reader 与 canonical writer 不得看见半成品；恢复确认 holder 已排空后沿冻结 locator 终止未发布 ingest，不扫描或改写其它上传

#### Scenario: 上传与 Session 删除竞态

- **WHEN** 上传取得原 pin 后，与 Session deleting 竞争同一短 gate
- **THEN** 删除先行则目录关联发布明确拒绝；上传先行则删除排空该操作并结算精确关联、ingest 与 pin后才隔离 Session，旧 writer 不能补挂关联

#### Scenario: 工作副本释放后重开与历史请求均保持原身份

- **WHEN** 无修改且无有效占用的附件工作副本已释放，用户按原 URI 重开，保留的 assembly/checkpoint 仍引用过去输入
- **THEN** 原附件 owner 从可靠原件版本重建相同目录身份和原字节；历史请求独立从当时冻结正文重建且 request_hash 不变。原件真实缺失或损坏明确失败，不读当前文件补洞，不将工作副本释放当成身份删除

#### Scenario: 引导已接受但附件 pin 尚未结算

- **WHEN** 带附件的引导已由原 canonical 接收事务提交，进程在结算上传 pin 前退出
- **THEN** 原恢复入口按精确消息和接收引用认定已接受并结算原 pin，保留历史及封存依赖；即使该输入随后为 not_applied，也仍按原输入的接受事实保留附件，不把结算 pin 当成创建普通 acceptance 或附件副本的入口

### Requirement: Sealed ContextAssemblySnapshot 与 canonical commit 具有明确边界

系统 SHALL 在 Provider dispatch 前通过 `RolloutCheckpointSaver` 持久化 sealed `ContextAssemblySnapshot`；其 plan、canonical/request-only refs、source/hash、tool-set snapshot、`hash_algorithm`、`plan_hash` 和 `request_hash` 不可变。采用缓存保持型 source overlay 时，snapshot 还必须保存 `history_view_revision`、`source_overlay_epoch`、base source revision/reference、按序 delta references、target/materialized revision、materialization reason 和 overlay hash；这些引用必须能在重启后恢复 base→delta 链，而不能依赖重新读取当前文件。`plan_hash` 使用固定 `context-plan-hash:v2` 的 provider-neutral JCS preimage，`request_hash` 使用具体 projector/provider profile 的规范化 request serialization；provider request ID、时间、认证、transport headers 和 retry identity 不得进入 hash。assembly 的 completed、completed_empty、failed、interrupted、unknown outcome 与 canonical item/Turn finalization 必须遵守 JSONL fsync 后 SQLite terminal convergence 的提交边界；detail store 缺失不得让 reader 伪造成功或阻塞已提交 canonical history 的恢复。业务层和 projector 只能消费 Saver 提供的已提交 plan/snapshot，不得直接扫描 RolloutStorage、AppendWriter 或内部 context reader。

本存储合同采用一个显式的 selection source union：`ContextRef.ref_type` 仍只允许 `canonical_item | request_only`，`ContextSelectionEntry.ref` 在非工具选择时恰为一个 `ContextRef`；`selection_kind=tool_set` 时恰为一个独立 `ToolSetRef`，不能把 `tool_set` 加入 `ContextRef` 的枚举。`ToolSetRef` 必须序列化为 `ref_type=tool_set`、`ref_id=tool_set_snapshot_id`、`plan_id`、seal 后非空的 `assembly_id`、非空 `source_revision`、`tool_set_schema`、`tool_set_schema_version`、`tool_policy_version`、逻辑 `content_length`、恰一个 `content_hash`、`protection=public|redacted|protected` 和 `availability=available|unavailable|forbidden|expired`；其 hash/length 覆盖 `{ "tool_set_schema":"tool-set-ref", "tool_set_schema_version":"v1", "tools":<按稳定 tool_id 排序的 schema/config entries>, "tool_policy":<规范 policy>, "tool_policy_version":"v1" }` 的 `sha256:jcs:v1` RFC 8785 JCS UTF-8 bytes，protected registry 保留内部 hash。manifest 的 `tool_policy` 和各版本字段必须与 ToolSetRef 逐字段绑定，不能由 projector 临时补入。unsealed plan 的 tool-set registry 允许 `assembly_id=NULL`，但不得生成 selection/`plan_ordinal`；seal 后 `ToolSetRef` 必须解析到同一 `(session_id, thread_id, plan_id)` 的 `tool_set_snapshot_id`，并以 `assembly_id` 绑定到冻结 selection。工具选择与其它 source 共用 assembly 内唯一 `plan_ordinal`，但不占 item catalog、Turn item sequence 或 `contribution_ordinal`。

optional omission 的 selection `ref` 仍使用 `ref_type=tool_set`/`ref_id=tool_set_snapshot_id` 的 tagged identity stub，不要求在不可用时把完整 ToolSetRef manifest 字段补入 entry；它只保留 `plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 identity。只有 `included=true` 的 ToolSetRef 才必须完成 manifest 全字段校验并进入 hash preimage；omitted tool-set 不进入 Provider tools，也不以当前 registry 或空 tools 替代。

`plan_hash` 的 provider-neutral preimage 必须显式含有选自 `ContextRequestPlan.tool_set_refs[]` 的 `tool_set_refs[]`，按 `tool_set_snapshot_id` 做 registry 稳定排序，并在同一 preimage 中保留按 `plan_ordinal` 排序的 selection。每个 included 条目必须含 snapshot id、source revision、manifest `content_length`、恰一个 `content_hash`、`tool_set_schema`/`tool_set_schema_version`、`tool_policy_version` 和同一 manifest 的规范 `tool_policy`；manifest 内 tools 按稳定 `tool_id` 排序。工具 schema/config、policy、schema version 或 source revision 的变化必须改变 `plan_hash`，不得只比较笼统 logical tool contract hash。seal/restore/replay 必须先校验 included ToolSetRef 与 manifest，再比较 `plan_hash`；不可解析、不可用或逐字段不一致分别报告 `source-mismatch`/`detail-unavailable`，preimage 不一致报告 `plan-hash-mismatch`，均不得 fallback 到当前 registry 或空 tools。相同 manifest 在不同 provider 间保持相同 `plan_hash`，provider-specific tool encoding 只可导致不同 `request_hash`；同 projector 的 request hash mismatch 禁止 exact replay。

`ToolSetRef`的上述schema/config entries仅允许Provider可见直接工具和始终存在、名称/schema/description固定的`invoke_extension_tool`信封。扩展目标目录的name/schema/policy、MCP连接generation不得写入ToolSetRef，也不得因内层目录revision变化产生新的ToolSetRef。每次model-call assembly另存typed `ExtensionCatalogBindingRef`：精确owner/thread、Execution/ModelCall activation snapshot、catalog semantic revision/hash、对应MCP指引source revision、effective boundary、稳定target/schema identity、server generation验证ref、policy revision与受保护catalog snapshot/detail ref。该ref与同一次seal的指引选择原子绑定，不能只更新一侧；物理endpoint、credential与瞬时连接实例ID不得作为业务identity或模型可见字段。connection generation lease在实际调用期间由MCP owner持有，冷历史仅保留验证ref而不恢复连接。

ExtensionCatalogBindingRef使用独立的`extension_dispatch_binding_hash`（版本化RFC8785语义preimage）校验catalog revision、target/schema集合及绑定的指引revision，不混进既有`context-plan-hash:v2`或仅描述Provider wire bytes的`request_hash`。内层目录变化可产生新的assembly binding和独立hash，但只要Provider可见ToolSetRef和已提交wire context前缀未变化，就不能制造`toolset_changed` epoch；若指引delta确实进入plan，其selection自然改变既有plan hash。restore/retry必须同时校验plan/request hash及独立dispatch binding hash，缺失报`extension-catalog-unavailable`并拒绝dispatch/继续调用，不使用当前目录、当前同名target或空目录回退。fork生成target-local operational ref并保留source lineage/已sealed历史，不复制活连接句柄。request-only binding不计入Turn item统计；指引若实际作为canonical ambient item提交，则只按其唯一canonical identity计数规则处理，不从binding或DOM推断。

#### Scenario: 扩展目录变化只改变独立dispatch binding

- **WHEN** 两份相邻assembly的Provider可见直接工具/信封及已提交wire前缀相同，但后一份按激活边界选中了新的MCP目录
- **THEN** 两份ToolSetRef manifest和prefix epoch保持相同，后一份另存新的ExtensionCatalogBindingRef与`extension_dispatch_binding_hash`；若MCP指引产生delta，它只追加为独立user-role source item；restore分别校验当时的binding，不按当前目录回填

#### Scenario: assembly 写入失败

- **WHEN** sealed assembly 或必要 provenance metadata 无法持久化
- **THEN** 系统不发起 Provider request，并返回明确的 assembly persistence error

#### Scenario: Provider 调用后进程退出

- **WHEN** Provider 已收到 request，但没有已提交完整 canonical carrier 与精确 pending-tools checkpoint 的同 owner 完成证明
- **THEN** 重启将 model call/assembly 标记为 `unknown`/`execution_lost`，未提交 JSONL item 不对 reader 可见

#### Scenario: 跨 provider hash 可比

- **WHEN** 同一个 committed plan 使用相同的 active selection 和 ToolSetRef manifest 被不同 provider projector 编译
- **THEN** assembly 保持相同的 `plan_hash`，其 preimage 包含完整 `tool_set_refs[]` manifest identity；各自生成 projector/provider-specific `request_hash`，同一 projector 的 hash mismatch 必须阻止 exact replay

#### Scenario: 工具 manifest 变化阻止旧 plan replay

- **WHEN** tool schema/config、tool policy、manifest schema version 或工具 registry source revision 变化
- **THEN** 必须创建新的 ToolSetRef/plan 并得到新的 `plan_hash`；旧 plan restore/replay 返回 `plan-hash-mismatch` 或 `source-mismatch`，不得用当前 registry、空 tools 或旧 logical tool contract hash 继续 dispatch

#### Scenario: tool_set contribution 不代表工具定义

- **WHEN** storage 收到 `ContextContribution.contribution_kind=tool_set`
- **THEN** 返回 `contribution-kind-unsupported`，或在 legacy ingress 中仅写入 quarantine/report；不得产生 ToolSetSnapshot、ToolSetRef 或 Provider tool definitions

#### Scenario: storage hash 使用 RFC 8785

- **WHEN** storage 为 item content、ContextRequestPlan、request 或 migration identity 生成 `sha256:jcs:v1`
- **THEN** 使用真正 RFC 8785 JCS 的 UTF-16 code-unit key ordering、ECMAScript/IEEE-754 有限数字规范化和无空白 UTF-8 bytes；`json.dumps(sort_keys=True)`、语言默认 key ordering、NaN/Infinity 或 code-point-only ordering 不能作为实现
- **AND** content/plan/idempotency preimage schema/version 与跨语言 golden vectors 固定，provider request ID、时间、认证、transport header 和 retry identity 排除

#### Scenario: required detail 是 dispatch 硬门槛

- **WHEN** `required_detail=true` 但 detail 为 NULL、缺失、不可读、保护级别不满足，或 source revision/content hash/length 不匹配
- **THEN** sealed-before-dispatch 提交失败并返回 `detail-unavailable`、`source-mismatch` 或 security error，不产生 ready assembly，Provider request 不发出；只有 optional detail 才能带显式 loss seal

#### Scenario: optional omission 不占用正文完整性绑定

- **WHEN** optional request-only detail、canonical item 或 ToolSetRef 在 seal 时不可用、不可读、过期或完整性校验失败
- **THEN** storage 可以提交 `included=false` 的 sealed selection entry，并保留 tagged ref、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 source identity；`detail_ref`、`content_length`、hash token、`contribution_ordinal` 不分配或写为 NULL，已知 metadata 必须与对应 manifest 一致
- **AND** restore/history 保留 omission metadata 但不读取当前 source、canonical 正文或 detail；Provider 不生成对应的 message/tool definition/空 tools；required source 的同一情况必须拒绝 seal/dispatch

#### Scenario: snapshot 恢复校验正文和顺序

- **WHEN** 重启后从冻结清单恢复 canonical/request-only refs 与 source overlay
- **THEN** Saver 对 `included=true` 的 ref/contribution 重新校验 `source_revision`、逻辑 `content_length` 和恰一个 `content_hash`，request-only 再校验同 assembly 的 `detail_ref`，contribution-backed entry 再校验 `contribution_ordinal`，并按持久的 `selection.plan_ordinal` 恢复顺序；`included=false` 的 optional omission 只校验 tagged ref、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和已保存的 source identity（若有则必须与 manifest 一致），不分配/读取 detail、正文 hash/length 或 contribution ordinal。覆盖、缺失或错误 source 返回 `source-mismatch`/`detail-unavailable`，不得静默 loss 或发送错误正文

### Requirement: resource activation snapshot 与虚拟来源必须随 assembly 持久化

itemized storage SHALL 只持久化 ResourceActivationCoordinator 已冻结的 `ResourceActivationSnapshotRef`、逐资源 `ResourceProvenanceRef` 及其 assembly selection binding，不拥有 ResourceRegistry、monitor task、loader 或 activation policy。`ResourceActivationSnapshotRef` 至少包含 `activation_snapshot_id`、`snapshot_kind=execution|model_call`、model-call snapshot必需的`parent_execution_snapshot_id`、`activation_policy_revision`、`activation_policy_hash`、完整规范化`activation_policy={default_boundary, overrides}`、`registry_generation`、`owner_session_id`、`owner_thread_id`、必填`execution_id`、按admission kind可空的`turn_id`、按kind可空的`model_call_id`、`captured_at`、`bindings_hash`和`activation_provenance_hash`；`ResourceProvenanceRef` 至少包含稳定`resource_id`、模型可见`display_uri`、`resource_kind`、`owner_scope`、`facet`、`revision`、`effective_boundary=turn|model_call`、`captured_registry_generation`、`content_length`、恰一个`content_hash`、`snapshot_ref|detail_ref`、`availability`和snapshot内唯一`activation_ordinal`。两类记录必须以 `(session_id, thread_id)` 为owner，并通过外键或等价完整性约束绑定精确plan/assembly。`bindings_hash`只纳入按activation ordinal排列的实际resource选择语义，`plan_hash`使用bindings hash；独立`activation_provenance_hash`纳入snapshot kind、`parent_kind + parent_bindings_hash`关系描述、policy revision/hash、Registry generation及binding effective boundary/captured generation。具体`parent_execution_snapshot_id`另由外键和turn-bound binding逐字节复用校验保护；运行identity/captured_at不进入内容hash，policy/generation不进入bindings/plan hash。resource identity、revision、facet、availability、length或hash变化必须产生新plan hash，而仅effective boundary/policy/generation变化只改变provenance hash，不得造成相同wire选择的plan hash抖动。

execution/Turn 的合法性、默认冻结复用与 internal NULL 语义只引用`itemized-rollout-context` 的 requirement「Context plan 必须绑定精确资源激活快照和安全来源」合同；storage 以 owner/execution FK及可空Turn relation验证 root/model-call parent，唯一持久冻结记录保证同用户Turn的原policy/binding可恢复，不另立第二冻结owner。旧实验activation开发数据按用户授权清除，fresh库显式创建当前schema；正常运行遇到缺失/陈旧marker明确拒绝，不隐式升级/清库，也不新增旧activation版本读写或迁移兼容。独立v1显式importer不受本裁定撤销。

SQLite SHALL 保存 activation snapshot catalog、resource binding manifest、assembly binding 和按 owner/execution/非空turn/model-call/revision 的定点索引；资源正文仍按 protection policy 保存到 `ContextPlanDetailStore` 或受保护 snapshot body store，不能复制进 SQLite catalog。`display_uri` 只能使用经 统一资源寻址 校验的 `backyard://` URI，且不得含物理绝对路径、provider locator、网络 credential、memory key、query、fragment 或 userinfo；内部 `provider_locator` 只能留在 ResourceRegistry/provider 私有存储，禁止进入 rollout JSONL、SQLite history manifest、trace、hash preimage或客户端响应。虚拟 URI 是安全展示和解析入口，不是资源 identity、权限 token、dedupe key 或幂等键；所有 lookup 仍以稳定 `resource_id + revision` 和 owner/capability 为准。

seal 必须使用 activation coordinator 已冻结且仍完整的内存 snapshot，在 `assembly_sealed` metadata-only commit 中原子写入 resource snapshot/ref manifest 与 selection；Saver、storage、history 和 projector 均不得在 seal、restore、replay、rewind、compaction 或 fork 时重新读取当前文件、网络资源、内存源，或根据 `display_uri` 解析“最新版”内容。execution snapshot固定policy和turn-bound binding；存在model-call-bound kind时，后续model call绑定parent-linked新snapshot，只替换对应binding并复用parent其余binding。任何已sealed assembly及其前缀字节保持不变，policy热更新只影响后续新用户Turn或独立internal execution，同Turn retry/resume复用原冻结事实。跨 owner fork 保留历史 activation snapshot/ref local ID和原封存事实，由目标本地 snapshot binding 校验；新的非历史 materialization 仍创建目标当前身份。不得在线读取 source owner 或按 URI 重解最新版。

#### Scenario: 默认 Turn 内资源变化不改写后续 model call

- **WHEN** 一个 Turn 已冻结只含turn-bound binding的ExecutionResourceSnapshot，随后 ResourceRegistry 发布 Skill、AGENTS 或团队状态的新 revision，且该 Turn 继续执行工具循环并产生后续 model call
- **THEN** 该 Turn 的每个 assembly 都引用原 `activation_snapshot_id`、resource revisions 和相同 bindings hash；新 revision 只影响下一个取得 active execution slot 的 Turn，任何已提交 prefix、selection、plan hash 和 provider request bytes 都不被改写

#### Scenario: model_call 边界从内存快照激活新 revision

- **WHEN** workspace 配置显式选择 `model_call`，Registry 已在两个 model call 之间发布新 semantic snapshot
- **THEN** activation coordinator 为后一个 model call 冻结引用原execution snapshot的新`activation_snapshot_id`，逐字节复用turn-bound binding并只更新model-call-bound binding，再由Saver seal；该路径不执行`stat`、目录扫描、文件读取或网络拉取，旧assembly继续解析旧snapshot

#### Scenario: policy 热更新不改变已开始 Turn

- **WHEN** execution snapshot已保存policy revision P1，Turn内配置发布P2并改变某resource kind的effective boundary
- **THEN** 该Turn后续snapshot/assembly仍绑定P1，P2只由下一个Turn使用；storage不得重写parent、binding boundary、plan hash或已提交Provider bytes

#### Scenario: 重启和历史恢复不读取当前资源

- **WHEN** sealed assembly 引用的 Skill 文件已移动、删除或更新，或相同 `display_uri` 当前解析为另一 provider locator
- **THEN** restore/history 只按已持久化的 `resource_id + revision + snapshot_ref|detail_ref` 校验并恢复原内容或明确报告 `detail-unavailable`；不得读取当前 URI、用新 revision 替换旧正文或通过物理路径猜测来源

#### Scenario: 私有 locator 不得进入持久历史

- **WHEN** provider 使用绝对文件路径、认证网络 URL 或内存 key 取得资源
- **THEN** storage 只保存稳定 resource identity、安全 `backyard://` display URI、revision、hash/length、availability 和受保护正文引用；对 SQLite、JSONL、trace 和客户端响应的结构检查均不得发现原 locator 或 credential

#### Scenario: 旧路径 provenance 被拒绝

- **WHEN** writer、migration 以外的 runtime 或 projector 尝试写入 `/.bkyd/skills/...`、`/.bkyd/bundled-skills/...`、绝对 Skill 路径、`read_file_path` 或其它 path-based provenance 字段
- **THEN** schema validation 明确拒绝该记录且不 seal assembly；系统不提供字段别名、兼容 adapter、fallback lookup 或双写

### Requirement: Context plan selection 和 contribution ordinal 必须持久化

selection source 的逻辑唯一性必须由持久化约束表达：draft ContextRef registry 使用 `UNIQUE(session_id, thread_id, plan_id, ref_type, ref_id)`，其中 canonical item 可跨 plan 查询复用、request-only ref 不得跨 plan 复用；同一 sealed assembly 的 ContextRef selection 使用 `UNIQUE(session_id, thread_id, assembly_id, ref_type, ref_id)`，ToolSetRef 使用独立的 tagged identity 约束，plan registry 另有 `UNIQUE(session_id, thread_id, plan_id, tool_set_snapshot_id)`。`ContextRef` 本身不携带 assembly identity；`assembly_id` 只由 sealed selection/manifest 绑定，request-only 的最终 `detail_ref` 必须解析到同一 `(session_id, thread_id, assembly_id)`。`tool_set` selection 的 `ref_id` 只能解析到该 plan 的 ToolSetSnapshot，不能与 ContextRef 或 contribution 共用同一 typed identity。

`ContextRequestPlan` 与 `ContextAssemblySnapshot` 的 identity/lifecycle 必须一并持久化：创建 plan 时生成 thread-local `plan_id`，初始为 `plan_state=unsealed`、`assembly_id=NULL`、`selection=[]`；未 seal 的 plan 可以保存 registry，但不产生 assembly ref、`ContextSelectionEntry` 或 `plan_ordinal`。Saver 仅在 seal preflight 通过后于同一提交边界分配 thread-local `assembly_id`，生成 selection/ordinal 并持久化 snapshot；成功 seal 后 snapshot 的 `plan_id` 与 `assembly_id` 一对一且不可变，失败则不留下可 dispatch 的 assembly。plan 创建幂等使用 `(session_id, thread_id, plan_creation_idempotency_key)`，seal 幂等使用 `(session_id, thread_id, plan_id, seal_idempotency_key)`，两者冲突分别报告 `plan-idempotency-conflict`/`assembly-idempotency-conflict`。`ContextSelectionEntry` 只能存在于已分配的 assembly scope；无 source 的空 selection 可以 seal，但必须带该 assembly identity。

`ContextAssemblySnapshot` MUST 持久化 Saver 冻结的 `selection` 列表。每个 selection entry 都有唯一的 `plan_ordinal`、`selection_kind`、序列化的 tagged-union `ref`、visibility、protection、availability、`included`，以及 omission 时的 `omission_reason`/`loss[]`；只有 `included=true` 的 entry 才强制 source revision、逻辑 `content_length` 和恰一个 `content_hash`。`canonical_history|request_only|overlay_base|overlay_delta` 必须绑定一个 ContextRef，`tool_set` 必须绑定一个 ToolSetRef。ContextRef 的 `session_id`/`thread_id`/`ref_id` 在 draft 只按 `(session_id,thread_id,item_id)` 或 `(session_id,thread_id,plan_id,ref_id)` registry 解析，不携带 assembly binding；只有 sealed entry/`ref_manifest` 绑定 `assembly_id`，只有 included request-only entry 才能拥有解析为同一 `(session_id,thread_id,assembly_id)` 的最终 `detail_ref`。每个 included 且被 selection 绑定的 `ContextContribution` 都有 `source_revision`、`content_length`、同一 hash-token 规则及 assembly binding 内独立、单调、不可重写的 `contribution_ordinal`，unsealed registry contribution 和 omitted entry 不预分配该 ordinal，overlay 还必须保存 base/delta role 与 source overlay epoch；ToolSetRef 不绑定 contribution ordinal。完整引用、遗漏原因、overlay 修订和贡献序号保存在冻结清单。SQLite selection 索引保存历史、来源和资源读取所需的坐标；按 assembly 保持 plan ordinal、typed ref 和 contribution 绑定唯一，贡献 ordinal 由同一 assembly 的贡献关系保持唯一。每条 included selection 的 source revision/length/hash token、visibility/protection/availability、base/delta role 和 overlay epoch 必须逐字段等于对应 ContextRef/ToolSetRef/contribution/detail manifest；omitted entry 的已知 identity metadata 若存在也必须一致，但 null/未分配的 detail、正文 hash/length 和 contribution ordinal 不得被补造。缺项、重复 ref/contribution/tool-set snapshot、union 类型与 selection_kind 不匹配或顺序/绑定不一致报告 `plan-order-integrity`，canonical/tool-set source mismatch 报告 `source-mismatch`，request-only detail mismatch/unavailable 报告 `detail-unavailable`。`selection_kind=tool_set` 的正文只能来自同一 plan/assembly 的 ToolSetSnapshot schema/config manifest 及其 hash，不从 item catalog、canonical ContextRef 或普通 contribution 借用。restore、LangChain、native Provider 和 Web history 只能消费这份 selection；Provider 将 included ToolSetRef 投影到 tools/tool-config，history 只保留策略允许的 metadata，不得按 `created_at`、`contribution_id`、物理邻接或 dict insertion order 排序，也不得把 request-only refs 或 tool definitions 无条件 prepend 到 canonical messages；optional omitted canonical/request-only/tool_set entry 只保留 omission/loss metadata，分别跳过正文、detail 和工具定义，不从当前 source/registry 回退。selection/ordinal 冲突必须报告 plan-order-integrity error。

矩阵明细见 `itemized-rollout-context` 的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」；本节不再复述。存储仍 SHALL 在 source lookup 之前按该权威矩阵校验，矩阵外组合返回 `plan-order-integrity`；omitted entry 不解析 source 时正文字段和 contribution/detail binding 可 NULL/未分配，但已知 role/identity 必须与已提交 manifest 一致，restore/history 对 omitted canonical/request-only/tool_set 分别跳过正文、detail、工具定义，overlay omission 不应用 base/delta，required omission 拒绝 seal/dispatch。

`selection.contribution_id` 是 selection 到 contribution manifest 的唯一映射列：included 且 contribution-backed 的 request-only/overlay entry 必须保存非空 `contribution_id`，它必须在同一 `(session_id, thread_id, plan_id)` registry 唯一解析一个 `ContextContribution`；字段归属见权威矩阵，本节不复述。`ContextRef.ref_id` 是 canonical `item_id` 或 request-only 的稳定逻辑 alias（普通 request-only 通常等于其 `contribution_id`，亦可为 producer 声明 source alias；overlay 为 overlay alias），但该列仍是唯一显式映射：restore、history 和两类 request projector 必须通过该列读取 manifest/body，禁止通过 detail_ref、hash 或 ordinal 反推 contribution，也不得把 overlay alias 当成 contribution_id。该列与 `UNIQUE(session_id, thread_id, assembly_id, contribution_id)`（NULL 不参与重复约束）共同防止多条 selection 隐式指向同一 contribution。

普通 `ContextContribution` 的持久化 `request_only` 字段必须存在且恒为 `true`，它是 contribution 本体语义，不是 `ContextRef`/selection 的 discriminator；后者只能使用 `ref_type=request_only`。其 `contribution_kind` 的闭合集合只有 `prompt | overlay_base | overlay_delta | notice`，其 `content_hash` 必须校验 `sha256:jcs:v1(JCS({"contribution_kind": <kind>, "body": <typed body> }))`；`tool_set` 不是 contribution kind，Provider tool definitions 只能由 ToolSetSnapshot/ToolSetRef manifest 提供。输入 `contribution_kind=tool_set` 必须返回 `contribution-kind-unsupported`，不得将其写入 contribution registry、转换为 ToolSetRef 或用于 Provider tools；不保留旧 migration reader／report／quarantine 例外。所有 included 正文统一保存并校验内部 content_hash；敏感正文及内部 hash 从默认外部投影隐藏，不使用 thread HMAC、redacted_stable_digest 或密钥。`content_length` 必须对应该 typed body 的 canonical encoded bytes，不能由 ref 字符串、JSONL line length 或 wire message 长度替代。`contribution_ordinal` 是 assembly binding：同一 contribution 进入另一 assembly 时重新绑定新的 ordinal，重启只能从已提交 冻结 selection 恢复，不能从 `created_at`/ID 重新排序。

#### Scenario: sealed selection 与 contribution ordinal 可恢复

- **WHEN** Saver 为一个已通过 preflight 的 plan 持久化 canonical/request-only/overlay/tool-set selection
- **THEN** storage 将其 `plan_ordinal`、适用的 `contribution_id`/`contribution_ordinal`、manifest 和 assembly identity 原子写入并可在重启后恢复；不适用字段保持 NULL

### Requirement: selection_kind 与 ref_type 的兼容矩阵必须唯一登记且被存储消费

本 requirement MUST NOT 登记第二份 `selection_kind` 与 tagged-union `ref` 兼容矩阵；唯一权威登记是 `itemized-rollout-context` 主规范的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」。存储 SHALL 在 source lookup、detail 解析和 restore/projector 之前按该权威矩阵校验 `ContextSelectionEntry.selection_kind` 与 tagged-union `ref`；included 与 omitted entry 都必须满足同一 tag/type 关系。矩阵外组合必须返回 `plan-order-integrity`，不能由存储根据 payload、wire role、`ref_id` 或 registry 猜测生命周期。

`ContextRef.ref_id` 仍是 canonical `item_id` 或 request-only 的稳定逻辑 alias（普通 request-only 通常等于其 `contribution_id`，亦可为 producer 声明 source alias；overlay 为 overlay alias）；普通 included request-only 若非 contribution-backed，只通过同 assembly 的 `detail_ref`/source manifest 读取正文并校验 source revision、length/hash；included 且 contribution-backed 的 request-only/overlay 才必须用非空 `selection.contribution_id` + `contribution_ordinal` 唯一读取同一 `(session_id, thread_id, plan_id)` 的 contribution manifest/body，再校验 detail、source revision、length/hash 与 ordinal，overlay 本身必须 contribution-backed。canonical/tool_set entry（包括 omitted）的 contribution_id/ordinal/detail_ref 必须 NULL；只有 omitted request-only/overlay entry 可保留已有且与同一 manifest 一致的 contribution_id，不得新分配 contribution_id/ordinal 或读取正文/detail，没有既有映射则为 NULL。omitted entry 仍必须保留矩阵规定的 tag/type，正文和 contribution/detail binding 可 NULL/未分配，已知 metadata 必须与 manifest 一致；required omission/detail failure 拒绝 seal/dispatch。restore、history 与 Provider/LangChain projector 对 omitted entry 只保留 omission/loss，并分别跳过正文、detail、overlay 应用或 tools。

#### Scenario: 重启保持 base 到 delta 顺序

- **WHEN** 一个 assembly 含 canonical history、request-only contribution 和 A base→B delta，进程在 dispatch 前后重启
- **THEN** 恢复的 `plan_ordinal`/`contribution_ordinal` 与原 snapshot 完全一致，三种 projector 产生相同的 source selection/order；history view 改变只重新选择 plan，不重写既有 ordinal

#### Scenario: detail 路径隔离与默认正文脱敏

- **WHEN** detail store 写入或读取敏感 detail，或请求路径的任一父组件是 symlink/realpath 越界
- **THEN** detail owner 只保存一份精确正文并校验 hash/length/source/typed owner，默认 history/API 脱敏；root/write/read 都拒绝父级 symlink 和 containment 越界，availability/loss 显式写入 assembly，不生成独立密文或密钥

### Requirement: 缓存保持型 overlay 的引用和物化必须可恢复

存储 SHALL将缓存保持型source overlay的base、delta、supersedes/materializes relation、`source_overlay_epoch`和物化结果作为可校验的assembly/overlay引用保存，并与`history_view_revision`、`prefix_epoch`/reason及唯一`PendingPrefixEpochTransition`/applied owner分开。同一 prefix epoch 内已有合格父 assembly 时，续聊按 `context-injection-lifecycle` 复用冻结前缀并只追加。精确重试，以及 checkpoint restore 或 Fork 中需要精确读取原请求的操作，依赖仍留存的封存正文。从完整请求已退役的旧切点继续执行时，按 `itemized-rollout-context` 的保留规则使用仍可验证的历史重建新请求。 首次组装、实际compaction、rewind重建和ToolSet hard rebase是source/root重建边界，`runtime_notice_consumed` 则只在必须从 wire refs 移除已处理 internal notice 时复用同一 transition owner 并在首个 assembly 成功 seal 时应用。后者不触发 overlay materialization、source restore 或 fork lineage；相关 restore/fork/copy consumers 必须显式按 reason 过滤。acceptance freeze、notice 求差与 assembly seal 通过同一 owner 和现有 storage commit 协调，不新增第二 transition/applied ledger。rewind不得把cutoff后的delta从lineage直接复活：tracked registration从冻结Registry activation snapshot取得的published完整revision、首个新epochassembly和source transition消费必须同事务提交，snapshot/untracked不恢复且请求路径不读源。notice consumption 与 rewind/compaction 同时待应用时同一 transition owner须保留两类原因事实并原子推进；seal 前失败不消费 notice，冷恢复复用 acceptance 冻结集合。已物化的新完整source revision只能在合法source/root重建边界的context view/assembly中成为active；旧base/delta的JSONL item或request-only detail reference保持不可变并可按retention policy查询，不得物理覆盖。source diff如果需要跨checkpoint继续生效，必须有对应的canonical ambient`runtime_notice` item catalog/关系；request-only base/delta只能由sealed assembly/detail reference恢复。

overlay 的 `base_ref` 和每个 `delta_ref` 若 `included=true`，必须在 冻结 selection 中保存完整 manifest：`source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、`contribution_id`、`contribution_ordinal`、`plan_ordinal`；`contribution_id` 必须唯一解析同一 plan 的 `ContextContribution`，不得从 base/delta ref 或 ordinal 猜测；delta 还保存 `from_revision`、`to_revision`、diff algorithm/version 和 `diff_hash`。若 optional overlay entry 为 `included=false`，冻结 selection 只保存 tagged ref、`plan_ordinal`、omission/loss 和可得 identity，不写 detail、正文 length/hash 或 `contribution_ordinal`，该 delta 不得被恢复为可应用正文。`content_length` 不得复用 JSONL line length，`diff_hash` 不得替代 included delta source body hash。恢复只允许使用该 manifest 与已提交 detail/canonical source；included entry 的任何字段缺失、chain 不相接或正文校验失败都必须返回 `source-mismatch`/`detail-unavailable`，omitted entry 只恢复 omission/loss metadata，不能仅凭 ref 字符串重建。

#### Scenario: 重启恢复 base 与增量

- **WHEN** 进程退出时，source A 已封存、A→B delta 已追加，续聊所需封存仍留存
- **THEN** Saver 通过已提交 snapshot、item catalog 和 relation 恢复 A base 与 A→B delta 的顺序，不读取当前 source 猜测 B，也不把 delta 当作普通 Turn member

#### Scenario: overlay 物化后 active view 不重复应用旧 overlay

- **WHEN** 首次组装、实际compaction、rewind重建或ToolSet hard rebase的合法新epoch判定必须将tracked source B物化为新的完整revision
- **THEN** 新active view/assembly只引用B的完整revision和新的`source_overlay_epoch`，旧A/A→B引用仍可审计但不再被projector发送；若合法边界选择复用，则精确引用A/A→B。其它source/cache/detail失效只返回错误，不得触发物化

#### Scenario: overlay 提交失败保持旧视图

- **WHEN** delta item、assembly metadata 或新的 materialized view 在提交前失败
- **THEN** 原 active view 和上一 sealed assembly 保持可读，新 overlay 不以半成品状态可见，恢复不得根据 JSONL 尾部自行启用它

#### Scenario: rewind 后恢复 tracked 完整 revision

- **WHEN** rewind使保存A→B delta的历史item不再属于active history view，且目标checkpoint仍保留tracked registration
- **THEN** 下一次model-call preparation从冻结Registry activation snapshot取得published完整revision B，并把它与首个新history-view/prefix-epoch assembly和pending transition消费原子提交；旧A→B不跨cutoff重新注入，snapshot/untracked也不自动恢复，失败不产生半assembly且不读取当前源

### Requirement: Fork 存储归属与历史执行事实必须分离

存储 SHALL 保留复制历史的 local ID、时间、owner scope、plan/request/content hash 和仍留存且属于复制范围的原正文，以目标 catalog/资源根和冻结的 namespace binding 确定当前读取归属。完整 rollout 按一致磁盘快照保留原字节和 committed offset；view 前缀按所选成员及必需正文依赖读取，布局变化只重建必要目标 offset 索引，不重写记录。新请求属于目标当前身份，历史请求仍属于当时执行事实。该合同不得通过跳过 typed owner、revision、hash、length 校验实现。

fork 的范围、历史 local ID 保留、当前存储归属与历史执行 scope 分离、目标 URI、资源处理及不可恢复历史策略 MUST 具名消费 `checkpoint-context-branching/spec.md` 的 fork requirements；本 capability 不另设逐实体 remap、全量 hash 重算或仅 main-thread 的复制合同。

正常 Fork 只接受格式4及当前 SQLite 结构。受支持旧 SQLite 的已冻结来源仅在未发布候选中由原 storage owner 升级，沿同一 Fork 恢复链发布。新目标 main/child 的当前执行状态为空，导入历史不可 resume；后续新输入或 replay_as_new_turn 新建目标 Turn/root/acceptance/execution。历史 local acceptance key 只用于历史核验，不接受其作为新目标请求准入。

#### Scenario: 磁盘快照不改写正文和业务 hash

- **WHEN** 完整复制 source thread 的 JSONL、SQLite 和仍留存的 detail/request snapshot
- **THEN** 历史原字节、local ID 和业务 hash 保持；读取按目标本地归属 binding 校验，不逐项分配新 ID、改写 sealed scope 或重新计算全部请求

#### Scenario: view 前缀的索引落在目标文件

- **WHEN** view_prefix_fork 只物化所选前缀与 view 外必要依赖
- **THEN** 原记录字节和 local ID 保持，目标索引记录自身文件的正确 offset；源 offset 不成为源文件读取入口，依赖不自动增加可见成员

#### Scenario: 导入历史与当前运行状态分离

- **WHEN** target 读取带原 active/interrupted 状态的 imported history，随后请求 resume 或提交新输入
- **THEN** 历史状态如实保留，resume 返回 turn_not_resumable；新输入正常创建新目标执行，不恢复来源 pending tool、Job 或准入

#### Scenario: 捕获到待采用引导后启动目标

- **WHEN** Fork 捕获的只读历史含待采用引导 S，目标发布后启动或重启
- **THEN** 历史保留 S 的捕获时状态，目标不应用、重新结算或调度 S，不将其放入活动 pending 快照；读取及幂等核验沿原历史 namespace 与目标当前准入边界，不复用源操作驱动目标执行

### Requirement: 集成验收复用统一模型协议且保留真实传输证明

普通业务集成和 Web 测试 MUST 复用现有 `model_stream` 的响应资产、协议编码及请求匹配，迁移完整调用链后删除各自重复的 SSE 实现。专门验证真实 HTTP、SDK 或同步/异步调用的测试 MAY 保留本地 HTTP 服务，但 MUST 共享相同资产和编码，MUST NOT 因异步 transport 回放已通过而删除同步或真实网络验收。

查询、历史投影和展示的局部测试 MAY 手工准备数据，但 MUST 限定其证明范围。执行、fork、恢复的完整验收 MUST 经相应产品入口产生关键业务状态；故障注入可以中断真实 durable 边界，MUST NOT 直接写入本应由产品生成的准入、封存、复制发布或恢复结果。验收记录 MUST 明确产品入口、模型替身与真实 HTTP/SDK 边界。

#### Scenario: 普通业务场景不维护独立 SSE 模型

- **WHEN** 普通业务集成或 Web 测试需要确定性模型响应
- **THEN** 使用现有 `model_stream` 资产、协议编码与请求匹配；同一响应不在测试文件中再实现一套 SSE 拼装

#### Scenario: 专用网络与同步调用验证保持独立证明

- **WHEN** 测试针对真实 HTTP、SDK 或同步/异步调用边界
- **THEN** 可以保留本地 HTTP 服务并复用共享响应定义，分别记录所经过的传输和调用方式；异步回放通过不能代替同步或网络通过

#### Scenario: 完整业务验收由产品创建关键状态

- **WHEN** 执行、fork 或恢复的验收声明完整链路通过
- **THEN** 准入、封存、复制发布与恢复等关键状态由相应产品入口生成；直接准备历史的测试仅证明其声明的局部查询或投影行为

### Requirement: Runtime notice 的生成结果 payload 闭合且完整参与内容哈希

持久化的 `generated_session_result` MUST 作为 `semantic_kind=runtime_notice`、`payload_kind=structured_content` 的 canonical item 写入既有格式4 envelope。其闭合 `RuntimeNoticePayload` 只包含既有私有模型输入 `prompt` 与 `display_part={kind: generated_session_result, text, provenance}`；`prompt` 可以包含完成 report-back 所需的 branch result，`display_part` 只包含 `kind`、安全固定文案 `text` 和 typed `provenance`，后者只允许可得的 `source_session_id`、`source_thread_id`、`delegation_id`、`source_execution_id`、`source_item_id`。branch 正文 MUST NOT 出现在 `display_part.text`、`provenance`、metadata、extensions 或 history/Web 展示字段。payload 不得扩展任意 key，不得把 display 内容复制到顶层、`metadata` 或 `extensions`，也不得保存 run/generator/control ID。

canonical item 的 `content_hash` MUST 继续按既有 `{payload_kind, payload}` JCS/SHA-256 preimage 计算，并完整覆盖私有 prompt（包括其中的 branch result）、display part 与 typed provenance。`ExecutionAdmission` 的 admission `payload_hash` 独立覆盖 `admit_internal_execution` request/preimage；`InitialExecutionIntent.binding_preimage_hash` 则覆盖该 intent 冻结的 admission key、owner Session、thread、creation key、initial state、execution binding ID 与 job ID；三者作用域不同、不得互相替代。JSONL canonical payload 保持完整且不可变；Provider request 与 checkpoint message codec 只能从它投影既有 `prompt`，不能把 display part 作为模型输入。schema 不闭合、provenance 字段越界或 hash 不匹配时，写入/读取必须显式失败，不能丢弃 display part 或退化成普通文本。

#### Scenario: display 文案和 prompt 共同受 canonical hash 保护

- **WHEN** `generated_session_result` 被追加到格式4 rollout，或恢复时重新校验其 canonical item
- **THEN** hash preimage 同时包含 `payload_kind=structured_content`、原有 `prompt`、安全 `display_part` 和 typed provenance；任何一部分变化都导致 hash 校验失败
- **AND** JSONL envelope 不新增顶层 display、metadata 或兼容副本字段

#### Scenario: checkpoint 与 Provider 投影不把 display 当模型内容

- **WHEN** Provider request 或 checkpoint message codec 从该 canonical runtime notice 构造模型消息
- **THEN** 只投影 `RuntimeNoticePayload.prompt`，不把 `display_part.text`、provenance ID 或控制字段加入模型消息

### Requirement: Rollout JSONL 只保存当前格式的不可变语义 Item

系统 MUST 按本 requirement 的 Item、payload 和 compatibility matrix 合同读写当前格式4的 rollout JSONL 与 SQLite catalog；不满足的组合在提交前明确拒绝。未发布格式1／2的离线转换已退出支持，删除候选推断、synthetic identity、report／quarantine、staging 和旧 reader，不把旧原件解释成当前数据。

`CanonicalItemRecord.status` 完整枚举固定为 `completed | partial | incomplete | cancelled | failed | unknown`，全部是可写入 JSONL 的终态；`completed` 表示声明 payload 已完整收敛，`partial` 表示截至中断/停止边界已持久化但尚未达到正常 semantic boundary 的完整快照，二者都不可在 JSONL 中互相改写。`draft`、`open`、`active`、`running` 和 `completed_empty` 只能存在于内存 draft 或 SQLite assembly/Turn/control state。ItemDraft 只能从 `draft` 转移到一个终态，JSONL 行提交后不得改变 status/payload/hash，修正、retry、resume 必须追加新 item 并建立 relation；无稳定 payload 的 draft 不得补造 `status=unknown` item，provider 空输出使用 metadata-only terminal convergence。item status 只描述单个 item payload 的事实，不等价于 execution/control outcome；后者统一使用 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`，仅用于 ExecutionRecord、ModelCallRecord、assembly、storage commit 或控制记录。不得引入带 outcome 前缀的 unknown 状态别名；`tool_outcome=success|failure|cancelled|unknown` 只允许作为 tool_result typed payload marker。

`payload_kind` 完整枚举固定为 `text | structured_content | tool_call | tool_result | summary | attachment_ref | opaque | extension`。`opaque` 必须有非空 encoding/value、provider 或 wire type、schema version；`extension` 必须有非空字符串 `extension_schema` 与 `extension_version`，其中 schema 是稳定 namespaced identifier、version 是该 schema 的显式版本值，另有 value 和 protection/encoding metadata。未知 kind、未知 shape 或缺失 extension schema/version 必须进入 schema recovery error，不得静默按普通文本/空 payload/opaque 读取；不支持的已知 extension 只能保留为 immutable unsupported record，不能进入普通 context。

下表是 storage reader/writer 与 design/itemized spec 共用的唯一 semantic/payload/status compatibility matrix；未列出的组合在 JSONL durability barrier 前以 `item-schema-incompatible` 拒绝：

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

表外组合、其它 semantic kind、未知 payload kind、缺失 extension schema/version 或非 namespaced marker 均不得进入 JSONL；非法组合不写 catalog、不推进 offset，并返回 `item-schema-incompatible` 或 format/schema recovery error。execution、model call、assembly、storage commit 和控制记录的结果字段固定为 `outcome`，只能使用 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`；`tool_outcome=success|failure|cancelled|unknown` 只允许在 `tool_result` payload 内按表使用，不能与 item `status` 混用。

系统 SHALL 为每个生产 rollout 保存 UTF-8 当前格式4的 `rollout.jsonl`。当前格式4 item-line rollout 的每行是不可变 `CanonicalItemRecord`，是正常生产运行时唯一 canonical 事实源；格式1／2的原件保留，storage、history、Provider、checkpoint、fork 和 Turn runtime 在写入前明确拒绝；已支持的来源只在原维护入口转换。SQLite manifest/database metadata 的 `rollout_format_version` 与每个 envelope 的 `format_version` 必须一致。当前格式4顶层 envelope 的必填核心字段必须存在且非 null：`format_version=4`、`record_type=item`、`item_sequence`、`item_id`、`semantic_kind`、`payload_kind`、`status`、`producer_ref`、`payload`、`content_hash`、`created_at` 和 `extensions`；`turn_id`、`turn_scope`、`message_group_id`、`projection_group`、`projection_identity`、`tool_result_evidence`、`source_manifest` 和 `wire_role` 是按语义可空/可省略的 typed 关联字段，旧 v2 顶层 `metadata` 不合法。`turn_scope=turn_root` 必须有 `turn_id` 并且只能指向该 Turn 唯一的 `user_input` 或 `task_input` 根；非根 Turn item 必须是 `turn_member` 且有 `turn_id`；反向地，任何非空 `turn_id` 都必须配合 `turn_root` 或 `turn_member`，不得出现 `turn_id != NULL` 且 `turn_scope=NULL`；`ambient`/`pending_next_turn` 必须无 `turn_id` 且不属于普通 Turn member/root；持久化 pending runtime notice 必须使用 `semantic_kind=runtime_notice` 和 `turn_scope=pending_next_turn`，request-only notice 不生成 item。若 Turn 关联字段为空，reader 不得从物理顺序、wire role 或 message group 猜测 Turn。缺少版本字段不得默认推断为格式1，也不得即时转换。`assistant_text` 与 `final_response` 不得作为 canonical item kind。JSONL 不保存 checkpoint、branch、rewind、fork、compaction 等控制记录本身，但允许追加 `semantic_kind=compaction_summary` 的 canonical item；SQLite 与 JSONL 必须使用同一当前格式，不得混写或静默接受未知版本。

#### Scenario: 旧格式拒绝且保留原件

- **WHEN** 读取或初始化入口遇到旧版、未知版或缺失版本的 rollout
- **THEN** 明确报告格式错误，不调用旧 importer，不改写 canonical、catalog 或版本号，不清理原件

#### Scenario: 当前格式4 item-line 追加

- **WHEN** Agent 写入 user input、task input、assistant output、reasoning、tool call、tool result 或 runtime notice
- **THEN** 当前格式4 rollout 按 Item 顺序追加对应的 `CanonicalItemRecord`，不重复写入完整 LangChain messages 数组；历史 `assistant_text` 由 assistant_output Item projection 生成

#### Scenario: 不同格式不得混写

- **WHEN** manifest/envelope version 不一致，或同一个 JSONL 混入其它版本的 message／item
- **THEN** reader 返回明确 format mismatch/recovery 错误，不混合建立 context view

#### Scenario: 控制语义不进入 JSONL

- **WHEN** 系统执行 checkpoint、rewind、compaction、replay 或 fork
- **THEN** 控制状态仅由 SQLite 相应 owner 保存，不在 JSONL 追加控制记录；compaction 生成的摘要仅以符合当前格式4 schema 的不可变 `compaction_summary` item 追加，不把控制事件伪装为消息

#### Scenario: v1 window 中的非 user role 迁移
- **WHEN** 请求将旧 v1 window 的非 user role 数据导入当前格式
- **THEN** 旧转换已退出支持，明确拒绝且保留原件，不凭 role 猜 root/Turn 或自动迁移。

#### Scenario: v1/v2 不得混写
- **WHEN** 在当前 rollout 追加旧格式1／2 envelope
- **THEN** 版本边界拒绝混写，原已提交内容和索引保持不变。

#### Scenario: v2 item-line 追加
- **WHEN** 调用方尝试追加旧格式2 item-line
- **THEN** 当前 writer 只接受格式4语义 Item，明确拒绝旧输入而不双写或兼容解码。

#### Scenario: 一次性 migration 读取 v1 message-line
- **WHEN** 调用方尝试使用已退出支持的 v1→v2 导入入口
- **THEN** 该入口及 staging/report 已删除，正常 reader 不提供替代转换；保留旧原件并报告不支持。

### Requirement: 引导输入按实际采用关系留存

同轮采用的用户引导 SHALL 各自成为目标 Turn／execution 的非 root `user_input`，保留原消息／操作、真实作用域、有序附件和应用关系；作为新轮启动时则沿同一输入身份成为该轮 root，不复制正文或伪造旧轮成员。旧版已核实的首次采用证据保留原来源、目标、封存字节和历史权限。Turn 原 root、原已封存 assembly、历史 item 和 hash 不因后来输入改变。

候选准备不得把未应用输入提前发布进有效选集；尚未应用、撤回或失败的引导不得泄漏到后续请求、显式恢复或 fork。成功封存 SHALL 对实际使用的每条引导保存精确关系、独立 Item 和消费次序；校验目标、选中前缀及有效选集，不以物理写入顺序、仅历史可见、预算省略或 backing-only 冒充应用。多个有序输入可关联同一次模型请求，但不能用拼接后的单条指针替代。首次应用和队列结算沿同一原持久事实对账；只有权威 seal 提交后才具有应用关系。应用已提交但外部派发未知或失败时，单独保留真实模型结果，不回滚队列、不重复创建 Item，也不改投后继执行。

#### Scenario: 首次封存保存多条独立应用关系
- **WHEN** B 开启新轮，独立引导 C/D 在合法边界进入第一次封存
- **THEN** B 仍是唯一 root，C/D 为独立用户 Item 并各指向首次采用它们的同一个 assembly；有序选集与历史均为 B/C/D

#### Scenario: 接收或封存后立即重启
- **WHEN** 重启前 C 已作为独立引导受理但未采用，或 C 已在封存中成功采用但客户端尚未看到回执
- **THEN** 前者按原引导顺序恢复并按真实边界消费；后者按原封存关系对账，不重新入队、不生成重复 Item、不改绑下一轮

#### Scenario: 原请求被废弃后重取候选
- **WHEN** 引导候选 C 在封存前被撤回，合法的其它成员仍匹配
- **THEN** 未发候选计划失效，重新准备只使用仍合法且顺序正确的输入；C 不进入新 Provider 请求或后续 fork

#### Scenario: 请求已封存未派发，或用户从此前历史派生
- **WHEN** C 首次采用后后端在 Provider 派发前退出，或另一客户端从 C 生效前的历史切点 fork／replay
- **THEN** 恢复只按原封存事实和派发状态对账，同一输入不再作为待采用。较早切点不会带入尚未采用的引导；包含 C 的历史可继承原 Item 和采用证据，不复制源 Thread 活动队列或 claim

### Requirement: 引导及历史部分输出遵守已记录的工具边界

引导 MUST 保持已准入的工具批次。模型调用被显式用户引导结束时，截断输出 SHALL 保留 partial item、权限、状态、载荷和 hash，后续 Provider 请求、显式恢复和 Fork 沿原 view／assembly 排除边界读取。真正的停止、取消和请求失败按各自规则结算；未完成的工具参数不能成为可执行调用或伪造结果，已准入的批次按原规则结算成对记录。

#### Scenario: 模型流进行中接收 Thread 引导
- **WHEN** 用户引导被受理，而当前请求仍在流式输出
- **THEN** 显式用户引导结束原调用，并在当前 Turn 的替换请求中按合法前缀采用；已经观察到的部分输出只供历史展示

#### Scenario: 历史含旧版截断或真实停止
- **WHEN** 读取已核实的旧版已提交截断输出，或现行独立停止终止一个未闭合的模型调用
- **THEN** 按原边界保留真实历史结果，后续发送不复用被排除的部分输出或未完成调用
