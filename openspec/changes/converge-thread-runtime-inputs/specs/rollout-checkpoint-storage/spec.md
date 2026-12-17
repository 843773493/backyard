## MODIFIED Requirements

### Requirement: JSONL 与 SQLite 提交边界一致

`storage_commits` 的字段和组合固定为：`commit_kind`=`acceptance|execution_admission|assembly_sealed|item_convergence|terminal_convergence`，`commit_mode`=`item_bearing|metadata_only`。一个逻辑 SQLite 事务只写一条 storage commit；一个 item-bearing commit 可以包含多个 JSONL item，所有对应 item catalog 行引用同一 `commit_id`。`acceptance` 必须是 item-bearing，`assembly_sealed` 必须是 metadata-only，`item_convergence` 必须是 item-bearing，`terminal_convergence` 可以是 item-bearing 或 metadata-only；同一 terminal outcome 不得拆成两条不同 mode 的 terminal commit。对话任务 acceptance 与队列领取不再冻结旧通知或其私有输出、也不写消费占位字段。相同 key 按原任务身份和提交事实幂等重放，不能从当前 catalog 重选历史。新独立派生使用 metadata-only `execution_admission` 保存冻结引用；既有 Turn 的恢复准入同样使用 metadata-only，保存原 Turn/root、前序执行及新执行关系。仅通知由原发布 owner 持久化，不构造新的无 Turn 对话准入。metadata-only 的 JSONL 记录数为零，offset 保持不变。所有 `execution_admission` 的 outcome MUST 为 NULL；初始对话 execution 属原 acceptance 事务。`(session_id, thread_id, commit_kind, subject_id, idempotency_key)` 是唯一幂等范围，重放时 payload、outcome、mode、record count 或 offset span 不一致必须失败。

系统 SHALL 将提交分为 sealed-before-dispatch 与 terminal convergence 两个阶段，并在 `storage_commits` 中记录 `commit_id`、`commit_kind`、subject identity、idempotency key、`jsonl_offset_before`、`jsonl_offset_after`、`jsonl_record_count` 和 outcome。`database_meta.committed_jsonl_offset` 是每个 SessionThread rollout 的单一权威 committed boundary；`storage_commits.jsonl_offset_after` 只是同一边界的不可脱离副本。每条已提交 commit 必须满足 `jsonl_offset_before` 等于事务开始时的 database meta offset、`jsonl_offset_after >= jsonl_offset_before`，并在同一 SQLite 事务成功后满足 `database_meta.committed_jsonl_offset == jsonl_offset_after`；下一条 commit 的 before 必须等于上一条 commit 的 after，metadata-only 的 before/after 相等。插入 storage commit、更新 database meta offset、item index/view/checkpoint/control outcome 必须在同一个 SQLite 事务内完成，item-bearing commit 之前必须完成 JSONL durability barrier；reader 只能使用 database meta 这一个权威 boundary，并用 storage commit 副本作一致性校验。sealed 阶段必须先持久化不可变 `ContextAssemblySnapshot`、required detail references、plan/request hash 和 `dispatch_state=ready`，失败时不得发起 Provider request；terminal 阶段才将 canonical item、assembly terminal outcome、Turn/execution/model-call outcome、`final_item_id`、control、view、checkpoint、全部 `checkpoint_channels` 行和 database meta 收敛到 SQLite。item-bearing terminal commit 必须先将 canonical item 写入并 fsync 到该thread的`rollout.jsonl`；provider 空输出、失败或 execution lost 没有 JSONL item 时，必须使用 metadata-only/control commit，before/after offset 相等且 record count 为零。`put_writes` 可以针对已提交 checkpoint 使用独立 SQLite 事务追加 pending writes，但不得绕过上述 boundary。SQLite 提交的 JSONL offset 必须已经可靠写入文件；启动时若 database meta、storage commit chain、文件长度或 item index 不一致，必须停止并报告 commit-boundary conflict，不能自行选择另一 offset。

#### Scenario: 未提交 JSONL 尾部

- **WHEN** 进程在 JSONL 写入后、SQLite 提交前崩溃
- **THEN** 启动恢复根据 `database_meta.committed_jsonl_offset` 忽略或截断未提交尾部，并保留此前已提交的 item、Turn、assembly 和 checkpoint 状态

#### Scenario: 空输出或失败的 terminal metadata-only commit

- **WHEN** Provider 没有返回 canonical item，或执行以 failure/interrupted/execution_lost 结束
- **THEN** 系统仍以 `commit_kind=terminal_convergence`、`commit_mode=metadata_only` 原子保存 assembly、model-call、execution 和 Turn outcome，不推进 JSONL offset，不创建空 item；重复相同 commit idempotency key 只返回原结果

#### Scenario: 独立派生准入不伪造 item

- **WHEN** 唯一 internal admission owner 接受没有 canonical 输入的独立派生执行
- **THEN** 同一 SQLite 事务以 `execution_admission`/`metadata_only` 保存真实 admission、execution 与冻结 request preimage，零 JSONL item且 offset 不变，不创建对话 Turn、accepted ingress 或 terminal outcome；同 subject/key 相同 preimage 返回原结果，不同 preimage 明确冲突，重启读取同一事实

#### Scenario: 仅发布通知不创建执行

- **WHEN** 业务只发布运行时事件或状态，不申请执行
- **THEN** 原 source owner 提交事件或状态及其引用，遵守原 durability 规则，不写 `execution_admission`，不分配对话 Turn、队列 entry 或执行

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

#### Scenario: 旧封存事实与新写入隔离

- **WHEN** 受支持的历史请求曾记录通知消费，而系统继续接受新的任务
- **THEN** 旧请求和关联历史事实保留原身份，仍留存的请求正文按原字节读取；当前 acceptance、领取和 seal 不写通知排除集合、确认或专用 transition，不使用旧事实作为新 Turn 的清理指令

### Requirement: 缓存保持型 overlay 的引用和物化必须可恢复

存储 SHALL将缓存保持型source overlay的base、delta、supersedes/materializes relation、`source_overlay_epoch`和物化结果作为可校验的assembly/overlay引用保存，并与`history_view_revision`、`prefix_epoch`/reason及唯一`PendingPrefixEpochTransition`/applied owner分开。同一 prefix epoch 内已有合格父 assembly 时，续聊按 `context-injection-lifecycle` 复用冻结前缀并只追加。精确重试，以及 checkpoint restore 或 Fork 中需要精确读取原请求的操作，依赖仍留存的封存正文。从完整请求已退役的旧切点继续执行时，按 `itemized-rollout-context` 的保留规则使用仍可验证的历史重建新请求。 首次组装、实际compaction、rewind重建和ToolSet hard rebase是source/root重建边界。已封存历史中的通知消费只读，不形成新请求的 source restore、overlay materialization 或 fork lineage 边界。rewind不得把cutoff后的delta从lineage直接复活：tracked registration从冻结Registry activation snapshot取得的published完整revision、首个新epochassembly和source transition消费必须同事务提交，snapshot/untracked不恢复且请求路径不读源。已物化的新完整source revision只能在合法source/root重建边界的context view/assembly中成为active；旧base/delta的JSONL item或request-only detail reference保持不可变并可按retention policy查询，不得物理覆盖。source diff如果需要跨checkpoint继续生效，必须有对应的canonical ambient`runtime_notice` item catalog/关系；request-only base/delta只能由sealed assembly/detail reference恢复。

overlay 的 `base_ref` 和每个 `delta_ref` 若 `included=true`，必须在冻结 selection 中保存完整 manifest：`source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、`contribution_id`、`contribution_ordinal`、`plan_ordinal`；`contribution_id` 必须唯一解析同一 plan 的 `ContextContribution`，不得从 base/delta ref 或 ordinal 猜测；delta 还保存 `from_revision`、`to_revision`、diff algorithm/version 和 `diff_hash`。若 optional overlay entry 为 `included=false`，冻结 selection 只保存 tagged ref、`plan_ordinal`、omission/loss 和可得 identity，不写 detail、正文 length/hash 或 `contribution_ordinal`，该 delta 不得被恢复为可应用正文。`content_length` 不得复用 JSONL line length，`diff_hash` 不得替代 included delta source body hash。恢复只允许使用该 manifest 与已提交 detail/canonical source；included entry 的任何字段缺失、chain 不相接或正文校验失败都必须返回 `source-mismatch`/`detail-unavailable`，omitted entry 只恢复 omission/loss metadata，不能仅凭 ref 字符串重建。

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

### Requirement: 附件目录与历史冻结输入必须由原 owner 分工保存

上传正文 SHALL 由 `managed-attachment-directories` 定义的工作区目录 owner 保存，每次独立上传拥有稳定目录身份、冻结 UTC 日期和受检 locator；相同 digest 只证明具体文件字节一致，MUST NOT 合并可变目录或复活已明确删除的身份；释放工作副本后按原身份重建不属于复活。目录 catalog 是原件版本／来源、工作副本、预览、精确 Thread 关联、ingest/fork claim、必要保留承诺及待处理／释放／重建可用性的唯一权威；canonical item、模型、API 和跨端传输中的资源关联 MUST 使用规范 URI；正文、展示和诊断按统一 URI owner 的字段职责保留原生信息，不建立第二定位关系。文件 child、访问授权和旧历史来源解析分别消费唯一 URI owner 及原附件 owner，不从 digest 猜测消费 Thread 或跨端 alias。

上传 SHALL 先冻结消息 ID，在 topology shared → 单 Session gate 内核对 catalog、Thread 与 lifecycle generation 并建立原 durable attachment pin，再以稳定 operation identity 建立目录 ingest，冻结 pin/preimage、独立目录身份、staging 和最终 locator。正文写入与 durability 由原 holder 保护，在 Session gate 外完成；发布前重新取得短 gate，核对原 pin/fence/Thread，在同一附件 catalog 事务发布目录、文件版本、关联和 ingest。pin 与附件 catalog 是显式跨库 saga，MUST NOT 假设两个 SQLite 原子提交；同 operation 不同输入冲突，旧终态 intent 不重开，未登记文件不扫盘吸收。

正文发布 MUST NOT 提前结清 pin。普通用户或非用户任务 acceptance、显式 steer 的 canonical 接收、或有附件的纯通知来源提交后，才由相应 canonical owner 核对精确使用事实并结算原 pin；纯通知不创建对话准入；steer 不创建 acceptance，不能只查询普通执行队列来判断该消息是否已接受。恢复先确认原上传 holder 已排空，定点核对原消息、ingest 与 fork 保活。未接受的失败消息只释放其精确关联，不释放同 Thread 其它已接受输入；已接受但 pin 未结算的窗口必须保留目录及相应已提交引用，旧 fencing token 不得再次结算。Session/Thread 删除关闭准入后，排空已有 writer，按冻结操作与 locator 收敛 pin/ingest，不能向已删除 owner 补挂引用。锁序仍为 topology → 至多一个 Session gate → 至多一个 SQLite 写事务，不能跨正文 I/O、网络或模型持有 Session gate。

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

### Requirement: Context view 通过 SQLite 范围表达

系统 SHALL 使用不可变 `context_views` 和持久逻辑membership segment/reference表达有效 canonical history context，不得复制完整messages/items正文数组。每个segment必须按`logical_item_ordinal`解析为显式item refs或对父view已验证segment的切片；只有底层物理sequence连续、区间内每个已提交item都属于该segment且无queued Turn/ambient/其它execution排除项时，才可压缩为JSONL range，并必须保存成员数、端点identity和membership hash。resolver必须验证hash和成员，不得把首尾sequence/offset之间的所有行视为当然可见。`context_view_turns`必须保存view-local唯一的`logical_turn_ordinal`、`turn_id`、`root_input_item_id`和fork lineage；它不改变`TurnRecord.turn_ordinal`、`source_branch_id`或root identity。request-only reference和source overlay reference不属于普通canonical history view membership；assembly在解析view后必须独立执行context reconciliation。同prefix epoch只允许精确复用overlay并尾部追加；rewind重建由新epoch从冻结的Registry activation snapshot恢复tracked published完整revision，不从被隐藏lineage重新注入cutoff后delta，也不读取当前源。pending runtime notice 不成为普通 Turn root 或普通 Turn 分页成员。已有无 Turn 执行的 display-only 投影通过 checkpoint-history-loading「内部 execution history 由持久 admission 独立加载」按原可见 membership 读取；该 lane 的资格和分页沿「同一历史游标有界推进 Turn 与内部 execution」。主 Provider history 不吸收这些展示成员。独立派生的冻结输入和输出仅沿原派生 owner 保存和恢复，不登记为主 history membership。任务 Turn 的 canonical 根及其执行结果沿普通 Turn membership，不从任务根额外派生一份 display-only 执行记录。`context_view_jumps` SHALL支持长view链的快速跳转和cycle检查。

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
