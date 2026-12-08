## MODIFIED Requirements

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

本轮字段重构须把用于查找、排序、唯一性、恢复和安全判定的核心控制信息放入带 CHECK/FK/UNIQUE 约束的明确 SQLite 列或 typed projection/manifest，字段 owner 与 JSONL typed core/registry binding 对齐：例如 `projection_group` 的 ordinal/size/form、已确认工具结果身份、source revision、`ContextContribution.selection_role`/`replacement_policy`/typed source binding，以及只由 registry 分配的 `(session_id, thread_id, source_ordinal)`。普通 `extensions_json` 仅保存 namespaced/versioned opaque annotation，不建隐藏决策索引，不从它恢复核心缺失列；`payload_kind=extension` 的正文仍以 canonical JSONL payload 为事实源。SQLite 的 item catalog 与投影只复制/索引已提交 JSONL item 的必要核心字段，不能成为可与 JSONL 分歧的第二 payload 事实源；registry/assembly/control 的自身权威列继续留在 SQLite。schema writer、reader、fork快照、checkpoint codec、history/provider projector必须共用同一领域类型/序列化合同，拒绝旧实验 v2 `metadata_json` 决策路径。现有实验 v2 字段形态不要求兼容迁移或双写；正常打开不匹配新 schema 的数据要报告明确 schema-incompatible，保留原件供显式重建，不得以空扩展或默认值修补。当前 rollout SQLite 结构 SHALL 由原 storage owner 统一登记并校验；目标 SQLite 版本由原 owner 清单登记，canonical envelope 为格式4，读写、恢复、历史及 fork 不得各自冻结另一目标版本。普通启动不自动迁移、清理或吸收未验收开发数据，测试数据只能按任务授权重建。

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

`storage_commits` 的字段和组合固定为：`commit_kind`=`acceptance|execution_admission|assembly_sealed|item_convergence|terminal_convergence`，`commit_mode`=`item_bearing|metadata_only`。一个逻辑 SQLite 事务只写一条 storage commit；一个 item-bearing commit 可以包含多个 JSONL item，所有对应 item catalog 行引用同一 `commit_id`。`acceptance` 必须是 item-bearing，`assembly_sealed` 必须是 metadata-only，`item_convergence` 必须是 item-bearing，`terminal_convergence` 可以是 item-bearing 或 metadata-only；同一 terminal outcome 不得拆成两条不同 mode 的 terminal commit。对话任务首次 acceptance commit metadata MUST 在 root append 前随同一 `acceptance` item-bearing commit 冻结有序已处理 head-internal notice IDs、execution/admission/source cut 和 selection hash；相同 key 重放返回该原 metadata，不能从当前 catalog 重选。notice 元数据不属于 原任务 payload/admission payload hash。`execution_admission` 用于没有任务 Turn 的执行业务准入，以及既有 Turn 的恢复执行准入。无 Turn 的执行携带首个 runtime notice 时使用 item-bearing，原子保存执行关联和该 notice；没有 canonical 输入时使用 metadata-only，保存冻结 request identity/preimage。可恢复 Turn 的新 execution 使用 metadata-only，原子保存原 Turn/root 关系、前序执行及新准入，队列沿原 owner 提交。metadata-only 提交的 JSONL 记录数为零，offset 保持不变。所有 execution_admission 的 `outcome` MUST 为 NULL；初始对话 execution 属于原 acceptance 事务，恢复不得重复写入任务根或用户 ingress。`(session_id, thread_id, commit_kind, subject_id, idempotency_key)` 是唯一幂等范围，重放时 payload、outcome、mode、record count 或 offset span 不一致必须失败。
系统 SHALL 将提交分为 sealed-before-dispatch 与 terminal convergence 两个阶段，并在 `storage_commits` 中记录 `commit_id`、`commit_kind`、subject identity、idempotency key、`jsonl_offset_before`、`jsonl_offset_after`、`jsonl_record_count` 和 outcome。`database_meta.committed_jsonl_offset` 是每个 SessionThread rollout 的单一权威 committed boundary；`storage_commits.jsonl_offset_after` 只是同一边界的不可脱离副本。每条已提交 commit 必须满足 `jsonl_offset_before` 等于事务开始时的 database meta offset、`jsonl_offset_after >= jsonl_offset_before`，并在同一 SQLite 事务成功后满足 `database_meta.committed_jsonl_offset == jsonl_offset_after`；下一条 commit 的 before 必须等于上一条 commit 的 after，metadata-only 的 before/after 相等。插入 storage commit、更新 database meta offset、item index/view/checkpoint/control outcome 必须在同一个 SQLite 事务内完成，item-bearing commit 之前必须完成 JSONL durability barrier；reader 只能使用 database meta 这一个权威 boundary，并用 storage commit 副本作一致性校验。sealed 阶段必须先持久化不可变 `ContextAssemblySnapshot`、required detail references、plan/request hash 和 `dispatch_state=ready`，失败时不得发起 Provider request；terminal 阶段才将 canonical item、assembly terminal outcome、Turn/execution/model-call outcome、`final_item_id`、control、view、checkpoint、全部 `checkpoint_channels` 行和 database meta 收敛到 SQLite。item-bearing terminal commit 必须先将 canonical item 写入并 fsync 到该thread的`rollout.jsonl`；provider 空输出、失败或 execution lost 没有 JSONL item 时，必须使用 metadata-only/control commit，before/after offset 相等且 record count 为零。`put_writes` 可以针对已提交 checkpoint 使用独立 SQLite 事务追加 pending writes，但不得绕过上述 boundary。SQLite 提交的 JSONL offset 必须已经可靠写入文件；启动时若 database meta、storage commit chain、文件长度或 item index 不一致，必须停止并报告 commit-boundary conflict，不能自行选择另一 offset。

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

### Requirement: Fork 存储归属与历史执行事实必须分离

存储 SHALL 保留复制历史的 local ID、原正文、时间、owner scope 与 plan/request/content hash，以目标 catalog/资源根和冻结的 namespace binding 确定当前读取归属。完整 rollout 按一致磁盘快照保留原字节和 committed offset；view 前缀按所选成员及必需正文依赖读取，布局变化只重建必要目标 offset 索引，不重写记录。新请求属于目标当前身份，历史请求仍属于当时执行事实。该合同不得通过跳过 typed owner、revision、hash、length 校验实现。

fork 的范围、历史 local ID 保留、当前存储归属与历史执行 scope 分离、目标 URI、资源处理及不可恢复历史策略 MUST 具名消费 `checkpoint-context-branching/spec.md` 的 fork requirements；本 capability 不另设逐实体 remap、全量 hash 重算或仅 main-thread 的复制合同。

正常 fork SHALL 复用原 storage owner 的当前格式闸门，只接受格式4及其登记的当前 SQLite 结构；SQLite 结构版本由原 owner 登记。旧格式1／2、未知版本或不匹配的结构在目标发布前明确拒绝并保留原件，不要求或调用已退出支持的 importer，不在 fork 中即时转换。新目标 main/child 的当前执行状态为空，导入历史不可 resume；后续新输入或 replay_as_new_turn 新建目标 Turn/root/acceptance/execution。历史 local acceptance key 只用于历史核验，不接受其作为新目标请求准入。

导入的 steer 输入及回执 SHALL 沿原 namespace binding 保留捕获时的历史状态与适用的首次封存关系，不进入目标当前操作幂等空间、活动 pending 快照或请求候选。启动时将 pending 结为 not_applied 的规则只适用于当前可运行 owner，不得改写 imported history；导入的 pending 只表示捕获时未应用，按原只读来源标识展示，不新增状态或伪造结算。完整快照及 view 前缀复制 SHALL 保留所选历史需要的引用依赖，依赖存在不授予执行或发送资格。

#### Scenario: 磁盘快照不改写正文和业务 hash

- **WHEN** 完整复制 source thread 的 JSONL、SQLite 和已封存 detail/request snapshot
- **THEN** 历史原字节、local ID 和业务 hash 保持；读取按目标本地归属 binding 校验，不逐项分配新 ID、改写 sealed scope 或重新计算全部请求

#### Scenario: view 前缀的索引落在目标文件

- **WHEN** view_prefix_fork 只物化所选前缀与 view 外必要依赖
- **THEN** 原记录字节和 local ID 保持，目标索引记录自身文件的正确 offset；源 offset 不成为源文件读取入口，依赖不自动增加可见成员

#### Scenario: 导入历史与当前运行状态分离

- **WHEN** target 读取带原 active/interrupted 状态的 imported history，随后请求 resume 或提交新输入
- **THEN** 历史状态如实保留，resume 返回 turn_not_resumable；新输入正常创建新目标执行，不恢复来源 pending tool、Job 或准入

#### Scenario: 捕获到待应用补充输入后启动目标

- **WHEN** fork 捕获的只读历史含 pending steer S，目标发布后启动或重启
- **THEN** 历史保留 S 的捕获时状态，目标不应用、重新结算或调度 S，不将其放入活动 pending 快照；读取及幂等核验沿原历史 namespace 与目标当前准入边界，不复用源操作驱动目标执行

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

## ADDED Requirements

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

## REMOVED Requirements

### Requirement: Rollout JSONL 只保存不可变消息

**Reason**: 旧格式3合同不能表达非用户任务根。

**Migration**: 使用上面的格式4语义 Item 合同，受支持的数据沿原维护入口转换，保留原件及历史身份。
