## ADDED Requirements

### Requirement: Steer 输入必须作为原执行的非 root 用户输入留存

显式 steer 的用户输入 SHALL 由原 rollout owner 保存为原 Turn／execution 的非 root `user_input` 成员，带稳定操作身份与输入来源；root 与非 root 必须可明确区分，不按 wire role 推断，不新增 turn scope。原 Turn root、accepted ingress、initial execution、已封存 assembly 及 hash MUST 不变，不创建新 Turn 或伪造 runtime notice。接收／待应用记录只引用该输入，不持有第二份正文。第一次采用输入的成功封存 assembly SHALL 同事务保存可查询应用关系；相同操作重试不得重复追加或重置该关系。接收、封存复用已有提交类型和存储事务，不增加新的 acceptance 或独立恢复账本。

pending／not_applied 输入 SHALL 保留可读历史，但排除在可发送上下文之外，包括后续普通执行、显式恢复和 fork 投影；不能因其 user_input 类型或物理追加位置自动选入。准备阶段的候选只属于目标请求，不提前发布全局 context membership；原 seal 事务核对精确 execution、候选状态、有效 view 及最终 included 的输入引用后，才同时提交首次选集及 applied，停止与封存沿原执行 owner 排序。仅历史可见、backing-only 或 omission 不得作为首次采用证明，不能封存丢失本次补充要求的成功请求。

#### Scenario: 同一执行内追加补充要求
- **WHEN** 用户在 Turn T 的 execution E 中提交并应用 steer S
- **THEN** S 具有独立 item identity，关联 T／E 且不是 root；下一次封存请求按应用顺序包含 S，T 原 root 和旧请求字节不变

#### Scenario: 冷读和重连
- **WHEN** 重建历史投影或客户端重连读取 S
- **THEN** 得到原输入身份、非 root 归属及适用的首次应用引用，历史在原 Turn 内保留 S，不覆盖根用户消息，不生成新 Turn，也不重复首次采用 S

#### Scenario: 未应用输入不会在后续执行中泄漏
- **WHEN** S 在应用前因停止成为 not_applied，随后用户发送新消息、显式恢复或 fork 原历史
- **THEN** 历史仍可读取 S 及结果，新 Provider 请求不包含 S，除非用户以新操作明确重新提交；不按正文相同去重用户的新操作

### Requirement: Steer 截断输出不得破坏后续工具协议

被 steer 截断的模型输出 SHALL 按现有 partial item 规则收尾，保留可读历史，但不得进入后续 Provider 请求的有效上下文，包括显式恢复和 fork；不能只过滤紧邻下一次请求，随后从历史或 checkpoint 重新选入。排除沿原 view／assembly 选集保存，不另建过滤账本。已提交 item 的 status／payload／hash 不变，`interrupted` 只表达 model call outcome，不得成为 canonical item status。系统 SHALL 仅闭合旧调用及对应实时 draft，保持原 TurnStream 活动。未提交工具参数不得转成可执行调用，不制造 ToolExecution 或工具结果。完整响应的工具批次准入与 steer 接受 SHALL 有单一顺序：尚未准入时不能先提交后续无法配对的成功工具 carrier；已准入则保存本批结果配对后再应用输入。已提交 canonical item 不得覆盖或删除。

#### Scenario: 文本和半段工具参数被截断
- **WHEN** 旧响应有可见文字及未完成工具参数，steer 取得边界
- **THEN** 历史保留真实截断状态、前端停止旧 draft，新请求不包含该未完成 carrier，也没有伪造工具结果

#### Scenario: 批次已准入
- **WHEN** steer 到达前本批工具已经准入
- **THEN** 原工具调用及实际结果在合法 checkpoint／context 中配对，新请求在这些结果之后包含补充输入，旧工具不被重跑

#### Scenario: 截断输出在恢复后仍只供历史阅读
- **WHEN** 旧调用的部分文字及未准入工具 carrier 被 steer 截止，随后继续多次请求、显式恢复或 fork
- **THEN** 原历史仍可读，但这些被截断输出不会重新成为 Provider 有效输入，不补造工具结果、不重跑原工具

### Requirement: 当前队列记录必须使用 execution 调度语义

当前版本的输入调度持久记录 SHALL 使用 queue dispatch 命名及有效策略，不再写入旧 delivery 名称或工具结果回退标记。rollout owner 登记队列与 runtime wakeup 结构，SessionControlStore 登记通信 inbox／outbox 结构；各原 owner 在业务读写前统一校验各自的当前 schema，拒绝旧开发结构。历史迁移 SQL 及离线入口保持原来源／目标结构，不因引用当前 schema 常量而误标版本，不新增开发库自动迁移。补充输入引用与普通执行调度由原 owner 持有，不另建兼容表或第二事实源。原已封存请求、canonical payload 及其 hash MUST 保持不可变；支持范围内结构转换只能沿原 owner 版本化迁移完成，未验收开发残留不得由普通读取自动修复。

历史 pending v5 的来源 DTO SHALL 冻结实际字段和枚举，不因继承当前 DTO 而改变同一版本含义；测试使用实际来源合同，不以当前控制投影伪造旧格式。原迁移入口及启动调用 SHALL 按已登记的支持来源／目标核验；保留入口不构成支持声明，启动检查不得隐式执行离线导入。未登记到当前目标的转换在写入前明确拒绝并保留原件，不猜测旧策略含义，不以字段别名进入普通业务链路。

#### Scenario: 新工作区写入和冷恢复
- **WHEN** 当前版本接收普通消息及 steer，随后冷加载原队列和历史
- **THEN** 当前记录及投影只使用有效调度字段，输入和应用关系一致；旧冻结事实不被重算或改写，不以兼容读取重新接受已删除策略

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
| `failed` | 无 | terminal；只能由新的真实用户输入创建新 Turn |

`completed_empty` 是唯一无 canonical output 的正常终态名称。`cancelled` 是吸收态；普通 `cancelled` 与被快照归属策略标记不可恢复的 fork imported history 永久不可恢复，`resume_turn` 或绑定原 `turn_id` 的 `dispatch_replay` 不创建 execution/model-call、不改变 status，并返回 `turn_not_resumable`。`history_replay` 只能在相应 owner namespace 的 history view 中生成 projection；若调用方需要重新执行，必须明确调用独立的 `replay_as_new_turn`，由该新 Turn 创建操作在 active view 分配 target-local Turn、新的 root/acceptance/initial execution 和新的 `logical_turn_ordinal`，source history 可以作为上下文前缀，source Turn/root 不能成为新 Turn 的 root，并用 `replay_of_turn_id` 保存 lineage；它不是原 cancelled Turn 的 dispatch replay，不能在同一 API 语义中既返回错误又创建新 Turn。状态、execution/control outcome 和 final item 指针的变化必须由同一 SQLite terminal convergence 事务提交。

`accepted_ingress_id` 与 `acceptance_idempotency_key` 必须分别建立 `(session_id, thread_id, accepted_ingress_id)` 和 `(session_id, thread_id, acceptance_idempotency_key)` 唯一约束，并各自一对一指向 owner thread 中的 accepted Turn。相同 key、ingress、payload hash 和 source branch 的重试返回原 Turn/root/initial execution；key 与 ingress/payload/branch 任一冲突，或 ingress 被不同 key 重用，必须返回明确 acceptance idempotency conflict，不创建或修改 Turn。跨 session fork 或跨 thread materialization 生成的 copied 值也必须占用 target SessionThread 的本地唯一空间并标记其 identity origin，不能使用 source 裸值绕过约束。

系统 SHALL 使用单个 `index.sqlite` 保存冻结的当前格式3 `rollout_format_version` 和 SQLite schema version、canonical item catalog、权威 Turn/Execution/ModelCall lineage、工具投影、reasoning 投影、checkpoint、branch、context view、assembly outcome、fork 来源、retention、`storage_commits` 和提交状态；未发布 v1/v2 canonical 离线转换及专用 staging/report 已退出支持，旧 source coordinate/offset 不作为当前运行时输入。`TurnRecord` 至少保存 `turn_id`、owner-thread-global `turn_ordinal`、`accepted_ingress_id`、`acceptance_idempotency_key`、`root_input_item_id`、`initial_execution_id`、`last_execution_id?`、`final_item_id?`、status 和 origin `source_branch_id`。SQLite 不得被定义为可以仅从 JSONL 重建完整控制状态的缓存。

本轮字段重构须把用于查找、排序、唯一性、恢复和安全判定的核心控制信息放入带 CHECK/FK/UNIQUE 约束的明确 SQLite 列或 typed projection/manifest，字段 owner 与 JSONL typed core/registry binding 对齐：例如 `projection_group` 的 ordinal/size/form、已确认工具结果身份、source revision、`ContextContribution.selection_role`/`replacement_policy`/typed source binding，以及只由 registry 分配的 `(session_id, thread_id, source_ordinal)`。普通 `extensions_json` 仅保存 namespaced/versioned opaque annotation，不建隐藏决策索引，不从它恢复核心缺失列；`payload_kind=extension` 的正文仍以 canonical JSONL payload 为事实源。SQLite 的 item catalog 与投影只复制/索引已提交 JSONL item 的必要核心字段，不能成为可与 JSONL 分歧的第二 payload 事实源；registry/assembly/control 的自身权威列继续留在 SQLite。schema writer、reader、fork快照、checkpoint codec、history/provider projector必须共用同一领域类型/序列化合同，拒绝旧实验 v2 `metadata_json` 决策路径。现有实验 v2 字段形态不要求兼容迁移或双写；正常打开不匹配新 schema 的数据要报告明确 schema-incompatible，保留原件供显式重建，不得以空扩展或默认值修补。当前 rollout SQLite 结构 SHALL 由原 storage owner 统一登记并校验；本变更的目标为 schema35，canonical 格式保持3，读写、恢复、历史及 fork 不得各自冻结另一目标版本。普通启动不自动迁移、清理或吸收未验收开发数据，测试数据只能按任务授权重建。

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

### Requirement: Fork 存储归属与历史执行事实必须分离

存储 SHALL 保留复制历史的 local ID、原正文、时间、owner scope 与 plan/request/content hash，以目标 catalog/资源根和冻结的 namespace binding 确定当前读取归属。完整 rollout 按一致磁盘快照保留原字节和 committed offset；view 前缀按所选成员及必需正文依赖读取，布局变化只重建必要目标 offset 索引，不重写记录。新请求属于目标当前身份，历史请求仍属于当时执行事实。该合同不得通过跳过 typed owner、revision、hash、length 校验实现。

fork 的范围、历史 local ID 保留、当前存储归属与历史执行 scope 分离、目标 URI、资源处理及不可恢复历史策略 MUST 具名消费 `checkpoint-context-branching/spec.md` 的 fork requirements；本 capability 不另设逐实体 remap、全量 hash 重算或仅 main-thread 的复制合同。

正常 fork SHALL 复用原 storage owner 的当前格式闸门，只接受格式3及其登记的当前 SQLite 结构；本变更的 rollout 目标为 schema35。旧格式1／2、未知版本或不匹配的结构在目标发布前明确拒绝并保留原件，不要求或调用已退出支持的 importer，不在 fork 中即时转换。新目标 main/child 的当前执行状态为空，导入历史不可 resume；后续新输入或 replay_as_new_turn 新建目标 Turn/root/acceptance/execution。历史 local acceptance key 只用于历史核验，不接受其作为新目标请求准入。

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

### Requirement: 附件目录与历史冻结输入必须由原 owner 分工保存

上传正文 SHALL 由 `managed-attachment-directories` 定义的工作区目录 owner 保存，每次独立上传拥有稳定目录身份、冻结 UTC 日期和受检 locator；相同 digest 只证明具体文件字节一致，MUST NOT 合并可变目录或复活已明确删除的身份；释放工作副本后按原身份重建不属于复活。目录 catalog 是原件版本／来源、工作副本、预览、精确 Thread 关联、ingest/fork claim、必要保留承诺及待处理／释放／重建可用性的唯一权威；canonical item、模型、API 和跨端传输中的资源关联 MUST 使用规范 URI；正文、展示和诊断按统一 URI owner 的字段职责保留原生信息，不建立第二定位关系。文件 child、访问授权和旧历史来源解析分别消费唯一 URI owner 及原附件 owner，不从 digest 猜测消费 Thread 或跨端 alias。

上传 SHALL 先冻结消息 ID，在 topology shared → 单 Session gate 内核对 catalog、Thread 与 lifecycle generation 并建立原 durable attachment pin，再以稳定 operation identity 建立目录 ingest，冻结 pin/preimage、独立目录身份、staging 和最终 locator。正文写入与 durability 由原 holder 保护，在 Session gate 外完成；发布前重新取得短 gate，核对原 pin/fence/Thread，在同一附件 catalog 事务发布目录、文件版本、关联和 ingest。pin 与附件 catalog 是显式跨库 saga，MUST NOT 假设两个 SQLite 原子提交；同 operation 不同输入冲突，旧终态 intent 不重开，未登记文件不扫盘吸收。

正文发布 MUST NOT 提前结清 pin。普通用户 acceptance、内部 notice admission 或显式 steer 的 canonical 接收提交后，由 canonical owner 核对精确消息使用事实并结算原 pin；steer 不创建 acceptance，不能只查询普通执行队列来判断该消息是否已接受。恢复先确认原上传 holder 已排空，定点核对原消息、ingest 与 fork 保活。未接受的失败消息只释放其精确关联，不释放同 Thread 其它已接受输入；已接受但 pin 未结算的窗口必须保留目录及普通 queued／steer 输入，旧 fencing token 不得再次结算。Session/Thread 删除关闭准入后，排空已有 writer，按冻结操作与 locator 收敛 pin/ingest，不能向已删除 owner 补挂引用。锁序仍为 topology → 至多一个 Session gate → 至多一个 SQLite 写事务，不能跨正文 I/O、网络或模型持有 Session gate。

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

#### Scenario: 补充输入已接受但附件 pin 尚未结算

- **WHEN** 带附件的 steer 已由原 canonical 接收事务提交，进程在结算上传 pin 前退出
- **THEN** 原恢复入口按精确消息和接收引用认定已接受并结算原 pin，保留历史及封存依赖；即使该输入随后为 not_applied，也不能把它当作未接受草稿误删，不创建普通 acceptance 或第二份附件关联
