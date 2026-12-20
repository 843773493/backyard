# itemized-rollout-context Specification

2026-11-04 范围说明：团队／成员／委派与跨 Session 通信的新设计和专项验收已移至本 change design 的延期参考，不属于本轮发布合同。以下 main/child、FIFO、来源及 owner 隔离仍约束现有通用执行链；出现 team／delegation 类型不授权扩展该功能。归档按 tasks 当前本轮 checklist 与实际证据，不能发布延期设计为已实现能力。

## Purpose

为会话 rollout 建立独立于 LangChain 和具体 Provider 的不可变语义 item 层，使上下文、历史、恢复和 Provider 请求都能从同一份有序事实重建。

附件目录后继修订见 `add-managed-attachment-directories`：本 change 的 proposal/design、附件存储 requirement 和 fork 验收已同步独立目录、目录级关联、按修改保留／释放与原件重建，旧库仅经显式离线迁移。canonical 原历史身份、冻结输入、请求 hash、fork journal/claim 和 publication 约束继续保留；目录完整验收及未完成边界以该 change 为准，历史任务收据不构成旧 blob writer/owner-ref 生产链的保留依据。
## Requirements

### Requirement: 产品 Session、durable Thread 与 LangGraph namespace 必须严格分层

Workspace navigation SQLite MUST是Session/Folder关系的唯一权威，MUST启用foreign key、node/locator唯一约束、schema version和启动完整性检查。切换旧树前 MUST保留可校验的旧索引/目录/SQLite一致性备份；新catalog的受控备份 MUST使用SQLite online backup或等价一致性快照并记录generation/checksum，不得直接复制活动WAL文件。catalog损坏或备份generation落后时 MUST进入维护/人工核对状态，保留未登记目录与原数据供审计，不得扫描日期桶重建父子关系、自动吸收Session、默认标active或把未知目录交给GC删除。

Session物理节点 MUST位于`${workspace_abs_path}/.boxteam/sessions/YYYY/MM/DD/{session_id}/`，日期从创建intent冻结的UTC`created_at`取得；叶名严格等于canonical ID，正常移动/重命名不得改变locator，不得以当前日期、显示名或导航父链猜路径。Workspace `navigation/session-catalog.sqlite` MUST以唯一node表保存Session/Folder的stable ID、kind、parent_node_id、显示名、状态及revision；Session行额外保存不可变created_at、受检相对locator及唯一main_thread_id，Folder不对应任何物理目录/manifest。SQLite父链 MUST拒绝缺失parent、跨workspace引用、自环/循环和deleting节点下新建/移动；最近祖先Session和breadcrumb只从该父链派生，`parent_session_id`若投影到DTO不得再作为`session.json`里的第二可变事实。fork/delegation/context source等业务lineage MUST与导航父链分离，移动Folder/Session不改变Session kind、来源、已封存context或ThreadRuntimeBinding。Gateway仅经Workspace受控catalog API同步索引，不得直接读取该业务SQLite或依据物理路径定位Session。

系统 SHALL以`workspace_id → session_id → SessionThread`表达产品运行层级。Workspace `.boxteam/navigation/session-catalog.sqlite`是Session/Folder导航节点、父子关系、Session locator和不可变`main_thread_id`的唯一权威；Session节点的`session-control.sqlite`保存thread catalog、collaboration ledger/fanout及child/migration publication journal，其唯一kind=main row MUST与workspace catalog pointer一致，不得维护可独立变动的第二main pointer。`session.json`仅保存不可变创建metadata，不保存可变父节点/当前显示名。canonical item、Turn、execution、model call、context view、assembly、source registration及ToolSet applied binding以`(session_id, thread_id)`为owner；Session control不得成为跨thread canonical context或第二ContextStore writer。

持久化 `session_id` 外形 MUST 匹配 `ses_[0-9a-f]{32}`，`thread_id` 外形 MUST 匹配 `thr_[0-9a-f]{32}`，并各自恰为36个ASCII byte；其32位hex payload的位 profile MUST 由 `migrate-identifiers-to-uuidv7` 的 `uuidv7-identifier-profile` 规定（本change不重复取值）。API、Proto、catalog、Session link/URI、typed ref、生产/测试IdentifierFactory和path resolver MUST 使用同一完整validator并拒绝斜杠、反斜杠、百分号编码、Unicode、`.`、`..`、不合该 profile 的 payload及任何错误前缀、大小写或长度；不得清洗、截断、hash替代目录叶名或在正常runtime提供旧ID path alias。历史非规范ID只能经显式migration staging取得新的canonical target ID并保留source lineage/report。resolver在落盘前还 MUST 校验完整path预算。

LangGraph 的 `configurable.thread_id` MUST 等于 product `thread_id`。`checkpoint_ns` 仅用于该 product thread 内的 root graph/subgraph checkpoint namespace，MUST NOT 被当作、编码为或反向推断为 product thread identity。跨 owner 引用 MUST 使用 `(session_id, thread_id, entity_type, local_id)`，不得以裸 `session_id` 或 `checkpoint_ns` 访问其它 thread 的 item、checkpoint、source 或 active view。

Session创建 MUST先在workspace `.boxteam/navigation/session-catalog.sqlite`同库`SessionCreationRecord`以软件生成的idempotency key一次分配canonical session/main-thread ID、冻结UTC创建时间、`sessions/YYYY/MM/DD/{session_id}`最终locator、父node/generation、GraphBinding/capability preimage及ID/locator reservation；record未published时普通reader不可见。先在同文件系统`.boxteam/sessions/.staging/{session_id}/`以creation record冻结的canonical session_id定位，完成session metadata、唯一active fence、main storage/index/ContextStore和durability barrier，再原子rename到冻结日期目标；copy target所需`CopyAttachmentSettlementRecord`仍先置于staging control DB。最后重取topology exclusive、在workspace catalog同一SQLite事务CAS父node仍active/generation未漂移并发布node/locator/main pointer、终结record，该commit是唯一可见性提交点；不同preimage冲突，rename后/commit前orphan只按record定点恢复/隔离，不扫盘吸收。普通reader不得观察缺main、双main、非法初始fence或`thread_id=session_id` fallback，Gateway不参与业务事务。

`session-control.sqlite` MUST为每个Session保存唯一`SessionLifecycleFence(state=active|deleting|tombstoned, lifecycle_generation, deletion_record_id?)`。所有会产生新持久副作用的Session入口 MUST先取得workspace跨进程`NavigationTopologyGate` shared、再取得该Session的`SessionLifecycleGate` exclusive，在fresh SQLite catalog查询目标active/locator并确认local fence active generation，于至多一个session-control事务建立durable lease/等价record后立即释放两锁；已存在execution/runtime lease可覆盖其内部callback。最终可见性publication重取topology shared→Session gate并fresh验证catalog active及fencing token；catalog已deleting时新可见性发布必须取消，仅允许先前准入的冻结operation收敛，不得新派生root/wakeup/child。导航parent/name变更只写workspace SQLite且不产生context；lock顺序固定为topology→至多一个Session gate→至多一个SQLite写事务，禁止反向等待、持两个Session gate/两个DB写事务或持锁跨模型/网络等待。

`SessionOperationLease` MUST至少包含`lease_id`、`operation_kind=thread_creation|collaboration_fanout|runtime_owner|execution|context_control|debug_control|communication_source|communication_target|federated_call|remote_observation|attachment|fork_retention|session_catalog_mutation`、稳定`operation_identity`与preimage hash、捕获的`lifecycle_generation`、`holder_generation/fencing_token`、`state=active|settling|completed|cancelled|failed`、revision和可选`recovery_ref`；同generation/operation identity唯一且非终态可索引。独立Web/API调试mutation以`debug_control`准入，Agent内部可由既有execution lease覆盖；该短期准入与跨Turn外部调试进程lease分工明确。专用record承担lease时 MUST提供同等字段/约束，并以显式`lease_state`或版本化全映射把自己的preparing/routing/published/aborted等状态归入上述非终态/terminal集合，不得按状态名称猜测。lease MUST NOT按墙钟自动到期。恢复owner只有在验证旧holder generation失效并CAS新token后才能继续原operation或进入settling；fence deleting后不得建新lease，旧lease只可完成/取消冻结operation且不得派生新root/wakeup/child。跨库主体先durable commit、lease后terminal；中间崩溃按稳定identity/recovery ref核对同一结果。删除方请求settling后仍必须等待原writer确认或幂等恢复核对，terminal前不能隔离节点；terminal后旧token callback必须失败。同一Session的catalog locator/lifecycle/归档等目标条目mutation MUST以`session_catalog_mutation`竞争gate，旁路写入fail closed。

`SessionLifecycleGate` MUST按`(workspace_id, canonical_session_id)`使用navigation控制根中不随Session日期node改变的跨进程OS shared/exclusive锁，打开前执行ID/path/no-symlink校验；`NavigationTopologyGate`另在workspace导航根提供跨进程shared/exclusive短锁。cold history/detail read在topology shared下取得fresh catalog locator和Session shared `SessionReadGuard`后释放topology锁，保持Session guard直到全部node/SQLite handles关闭并复核catalog/fence；已开始reader可完成，catalog deleting后新reader返回`session_deletion_pending`。删除owner逐Session关闭local fence前须等待read guard；锁对象生命周期内不得unlink/recreate，仅进程mutex或不能验证的锁语义必须fail closed。

普通单child创建 MUST在owner Session内以`thread_creation_idempotency_key`去重，delegated child还必须把`delegation_id`纳入preimage及唯一约束。在创建staging目录前，系统 MUST先按生命周期准入协议于`session-control.sqlite` create-or-get不进入thread catalog且承担operation lease的`ThreadCreationRecord(state=preparing)`，冻结request preimage hash、canonical child ID、最终relative locator、内部staging locator、GraphBinding/capability/seed/admission identity、预期artifact manifest/hash及owner Session lifecycle generation、thread catalog、collaboration/delegation precondition revision；同key不同preimage MUST冲突。delegated child MUST 同时在该SQLite中的唯一`collaboration_members` ledger按`delegation_id` create-or-get隐藏`registering` member，并冻结child ID、membership preimage与ledger revision；该member是唯一delegation admission、fanout和binder readiness事实，不得新增Team JSON membership intent或为旧开发期JSON member数据保留兼容读写。child node、GraphBinding、capability、task seed/reference、初始ContextStore和持久execution admission intent再按记录完整staging并通过durability barrier，原子rename到记录指定且尚未被catalog引用的最终locator；最后重取topology shared/Session gate，由thread catalog、collaboration_members与该record在同一SQLite事务中CAS验证workspace catalog active及fence仍为记录捕获的active generation、delegation/parent/member未取消且precondition未漂移，再插入child并把member从`registering`推进为`published`；这是child和member的单一可见性提交点。CAS失败 MUST不发布、不重基到当前状态，只可定点清理record列出的staging/final orphan，并把record置为`aborted`、registering member置为`cancelled`；显式重试使用新operation。rename后、发布前崩溃的orphan MUST从预先存在的record定点校验、继续或清理，不得扫盘、猜测或吸收无记录目录；发布后、terminal response前恢复同一结果。发布后worker按creation/delegation identity幂等且重新通过生命周期准入create-or-get初始execution；binder readiness只检查同库member已`published`，不得等待Team JSON激活。不得留下可见空child、重复child或重复Job。手动child只有显式`initial_state=idle`时可无seed，且该值必须进入preimage。

Session删除（含其逻辑后代）与`recursive=true` Folder删除 MUST统一使用workspace `session-catalog.sqlite`的`NavigationSubtreeDeleteRecord`；不再打开独立`session-deletion-journal.sqlite`。删除持topology exclusive，以递归CTE冻结精确node/Session集合、各Session最后/隔离locator和parent/revision preimage；逐Session短时取得一个Session gate预检active/preparing `ForkRetentionClaim`，有blocker即不发布删除。随后同一workspace SQLite事务create-or-get幂等batch record并CAS全部target active，一次标记整棵子树deleting；此commit是逻辑可见性和新操作准入的线性化关闭点。同key同preimage恢复原batch，不同preimage冲突；任一目标preimage漂移明确abort且不部分标记。

#### Scenario: pinned retention 与整棵子树删除抢占准入

- **WHEN** pinned fork与包含source的Session/Folder递归删除并发
- **THEN** topology gate确定顺序：claim先建立时删除在catalog deleting提交前返回retention blocker且整棵子树仍active；删除先提交整树deleting时新claim被拒绝且无target副作用，不存在“journal已提交但局部fence未关、仍可补pin”的旧窗口

catalog批量deleting commit之后，即使部分Session local fence尚active，新的thread history/detail或mutation仍 MUST因fresh catalog检查返回`session_deletion_pending`，不能新建lease或回退active。删除owner不持topology gate、按冻结batch逐Session取得exclusive Session gate并CAS local fence到deleting、等待既有guard和所有旧generation lease/child/board/copy attachment/communication/pin收敛；旧writer仅能按原lease和删除record许可完成/取消冻结operation。只有目标零非终态lease、外部写入已停止且必要owner ref/tombstone durable，才可将该日期Session目录单独rename到batch冻结的`.boxteam/sessions/.deleting/<operation_id>/<session_id>/`并在workspace catalog记录进度。全部目标完成后一个workspace SQLite事务将整棵逻辑子树推进不可复用tombstone；中途崩溃保持全树deleting，恢复只按batch manifest定点继续，不扫盘、不向普通reader暴露部分成功。全程不得持gate等待reader、worker、网络或旧lease terminal。

#### Scenario: Session 默认入口只定位 main thread

- **WHEN** 产品 API 或 Web 未指定 thread 而请求一个 Session 的普通聊天、历史或执行
- **THEN** 服务从权威 Session catalog 解析 `main_thread_id` 并只访问该 thread；响应包含实际 `thread_id`，不得扫描或合并 child thread 的历史

#### Scenario: Session 创建在发布前后崩溃

- **WHEN**进程分别在同库create record提交后、staging/durability barrier前、日期目录rename后但catalog publish事务前、catalog publish后但响应前退出，并以同一session creation key恢复
- **THEN**正常reader只能看到不存在或恰好一个带完整main thread的Session；恢复通过journal和catalog返回同一session/main identity，未引用orphan仅定点继续/清理，不扫盘吸收、不产生第二main、丢失并发catalog更新、半目录或Gateway侧业务补写

#### Scenario: delegated child 创建被重试

- **WHEN**同一delegation在child staging、catalog发布或初始Job binding任一窗口重试
- **THEN**相同thread creation key/delegation preimage只解析一个child和一个初始execution；不同preimage冲突，正常reader看不到空child或staging locator

#### Scenario: child 准备期间父状态漂移不被覆盖

- **WHEN**`ThreadCreationRecord`提交后、catalog发布前，owner Session被删除、delegation被取消，或parent/member/catalog revision发生变化
- **THEN**最终发布CAS失败且不创建可见child或初始Job；恢复只清理record列出的staging/final orphan并标记`aborted`，不得按当前状态重基、扫描目录或恢复已取消delegation

#### Scenario: Session 删除等待内部操作记录收敛

- **WHEN**Session存在preparing child/board record、未终态communication或attachment pin时收到删除请求，并在任一清理阶段崩溃
- **THEN**workspace SQLite catalog保持引用`NavigationSubtreeDeleteRecord`的整棵子树`deleting`，新准入全被拒绝；恢复按batch冻结的每个Session locator打开control DB、收敛lease并分别隔离日期节点，直到全部目标完成才一次提交整树tombstone。未过期communication/observation窗口延后对应隔离节点GC，普通resolver始终不可见

#### Scenario: 新操作准入与删除只有一个线性化顺序

- **WHEN**child/board创建、collaboration mutation、用户或内部execution、source/ToolSet控制、communication acceptance或attachment pin与同一Session删除并发
- **THEN**操作的topology shared→Session gate准入与删除的topology exclusive→catalog deleting commit只有一个顺序：操作先行则已有可枚举lease由删除收敛，删除先行则操作不得产生thread、context、inbox/outbox、wakeup或附件副作用
- **AND**在workspace catalog已deleting而部分local fence仍active的崩溃窗口，普通业务reader与新mutation均返回`session_deletion_pending`；恢复继续原batch而不回退active

#### Scenario: 删除目标不因其它 Session 更新而丢失或卡死

- **WHEN**删除请求准备冻结目标树时，另一个Session或Folder先提交合法导航更新
- **THEN**删除事务从SQLite当前已提交revision重新验证精确目标集合，不覆盖无关节点；目标parent/revision已漂移则整个batch显式冲突并以新operation重试，不发布部分deleting或丢失其它更新

#### Scenario: 非规范或超长 ID 在接触文件系统前被拒绝

- **WHEN** API、Proto、Session link、catalog import或typed ref携带非36-byte canonical profile的Session/thread ID，ID含路径分隔、Unicode、百分号编码、`.`/`..`，或hex payload不满足 `migrate-identifiers-to-uuidv7` 的 `uuidv7-identifier-profile` 规定的位 profile
- **THEN** 共享validator在catalog/path lookup和任何文件系统操作前返回明确的形态化错误（中文`ValueError`，含非法形态说明，例如`session_id 形态非法: ...`或`ID payload 的 UUID version 位非法: ...`；MUST NOT 引入结构化`reason_code`、MUST NOT 新增异常子类，避免与既有`ValueError`通道形成双轨）；不得清洗、截断、建立别名或创建部分目录

#### Scenario: main 与非 main thread 使用不同物理分桶

- **WHEN** Session 创建唯一 main thread，或创建 delegated/specialist/service durable thread
- **THEN** main thread的catalog locator固定为`threads/{main_thread_id}`，目录叶名等于真实thread ID；其它thread的locator固定为`threads/YYYY/MM/DD/{thread_id}`，日期来自不可变UTC `created_at`，不得额外增加hash shard
- **AND** 所有读取和写入均先通过 thread catalog/resolver 校验 locator；不得使用 `threads/main` 别名、显示名、目录扫描、当前日期或 `checkpoint_ns` 推断路径

#### Scenario: 活跃Session在逻辑文件夹间移动

- **WHEN** 一个Session在UTC创建日取得ID后被放入多层Folder、移动到另一Session之下或改名，期间main thread仍在执行
- **THEN** Session仍由SQLite locator解析到原`sessions/YYYY/MM/DD/{session_id}`日期节点，Folder不存在物理目录，main/child thread的rollout、sealed refs与运行中handle均不搬迁；breadcrumb与`parent_session_id`投影在单一SQLite事务后更新，fork/delegation lineage和Session kind不变

#### Scenario: 递归删除文件夹时中途崩溃

- **WHEN** Folder包含多个Session和后代Folder，递归删除在已提交整树deleting、只隔离部分日期Session目录时退出
- **THEN** 普通reader看不到部分存活子树；恢复只根据同库batch record中的精确目标/locator继续收敛并一次提交全部tombstone，不扫描日期桶、不遗失未隔离Session，非递归删除非空Folder仍明确拒绝

#### Scenario: 旧 JSON catalog 未迁移

- **WHEN** 工作区存在旧`session-catalog-index.json`但缺少`session-catalog.sqlite`
- **THEN** 启动明确报错并保留旧文件；系统不得初始化空 catalog、双读旧 JSON、扫描物理树或提供旧路径 alias

#### Scenario: catalog 损坏或备份落后

- **WHEN** 启动完整性检查发现workspace catalog损坏，或恢复的备份generation低于已提交Session/Folder操作
- **THEN** 工作区业务准入停止并给出明确损坏/代际缺口报告；只在维护模式核对备份、operation record和Session manifest，未登记日期目录保留供审计，不能自动成为active node或被GC清理

#### Scenario: canonical attachment 保存目录文件资源引用

- **WHEN** user input 或其它 canonical item 使用上传附件
- **THEN** item 保存规范文件 URI、可选目录 URI 与既有冻结版本/MIME 等元信息，不保存 `.boxteam/attachments` 物理 locator；工作区访问授权与用于保活的 Thread 关联分离，旧历史来源 URI 只经原附件 owner 的精确消费 owner/已提交 fork alias 解析。独立上传不按 digest 合并可变目录，原 canonical 身份和 hash 不重写

#### Scenario: subgraph namespace 不能越过产品边界

- **WHEN** 同一 product thread 运行 root graph 和多个 LangGraph subgraph checkpoint namespace
- **THEN** 它们共享该 thread 的 owner node 但各自按 `checkpoint_ns` 保存 framework state；另一个 product thread 即使使用相同 namespace 字符串也不能读取前者状态

### Requirement: 会话目录编辑必须支持乐观投影、持久入队和失败回退

会话目录的Web客户端 SHALL在同步用户操作后立即显示带pending状态的Folder/Session导航投影；该投影只由已提交workspace catalog快照加本地有序命令重放得到，不得修改后端权威镜像、Gateway catalog、SessionThread ContextStore/CSM、ToolSet或物理locator。服务端 SHALL只以workspace `navigation/session-catalog.sqlite`已提交node为业务事实，任何模型/后台Session操作 MUST重新通过catalog/lifecycle gate准入，不得读取客户端pending树。普通同步目录mutation API不得保留第二写入通道。

后端 SHALL提供typed导航operation批量入队：单个短SQLite事务在认证路由下校验workspace/actor、规范化参数与`client_operation_id`/preimage，持久化`NavigationMutationRecord(state=queued)`、单调workspace queue_seq、依赖关系和新Folder ID reservation后返回202及完整receipt；202只表示durable acceptance，不得显示为成功。服务端`operation_id` MUST等于经验证的`client_operation_id`，`created_by_operation_id`只在同一认证scope解析；`(gateway_id,workspace_id,actor,client_operation_id)` MUST唯一；同key同preimage重试返回原receipt/terminal，同key异preimage冲突，terminal后保留足以阻止迟到重放的compact tombstone。前端 MAY本地使用`client_ref`显示未确认Folder；同批后端分配canonical ID并返回映射，跨批依赖 MUST在前批accepted后用`created_by_operation_id`解析，不能把临时ID作为持久node ID。Backend在每个workspace按queue_seq通过跨进程fencing owner顺序执行，进程重启继续原operation，不重排已接受依赖；请求批次原子入队、各operation按因果独立提交，前置失败的后继 MUST从queued直接进入terminal `dependency_failed`且无业务副作用；其它状态闭集为`queued|running|committed|rejected|cancelled`。

worker MUST在实际执行时按最新已提交SQLite和`NavigationTopologyGate`重新校验目标node revision、父节点active、无环、文件夹在目标父节点下不重名、Session deleting与权限；`base_catalog_revision`只供快照/事件对账，不得对无关node变更做全局CAS。相同node及受前序创建/移动/删除影响的祖先或目标父链编辑 MUST显式建立operation依赖；同node连续编辑以依赖和前序结果revision防止交错；其它客户端修改同node时冲突明确拒绝，不覆盖已提交外部修改。普通操作的catalog mutation、terminal record、catalog revision与导航事件outbox MUST同事务提交。递归删除 MUST复用`NavigationSubtreeDeleteRecord`：preflight失败则operation rejected且无deleting；整树deleting commit即导航逻辑committed，不得回滚active，物理排空的`settlement=pending|repair_required|settled`另行报告。入队不得持topology gate等待整树预检/网络/模型；暂时背压须明确可重试并保持客户端outbox，不静默丢命令。

会话标题只是显示名；创建、移动、手动改名及自动命名 MUST NOT 因同级会话或文件夹使用相同名称而失败。文件夹新建、改名或移动时，只与同一父节点下的其他文件夹比较。

客户端 MUST在用户操作时同步创建内存pending intent并立即投影；随后按client_sequence将未对账intent/依赖写入按稳定gateway/workspace/principal隔离的持久local outbox（使用权威稳定 Gateway identity、backend workspace UUID 与认证 principal；Gateway 注册 workspace 路由 ID 单独用于 HTTP 选目标，不得充当 backend 分区身份），本地持久化成功前不得派发Backend入队请求，持久化失败必须撤销该intent及依赖并显示错误。UI以confirmed snapshot+pending overlay显示最新意图；刷新、跨tab或SSE恢复时通过精确operation ID查询服务端状态并重放。服务端 MUST提供按ID状态查询和revision-pinned catalog snapshot/分页、带独立`navigation` channel序号和可恢复cursor的终态事件；分页cursor必须绑定catalog revision，后续页若revision已变化则显式`revision_changed`并重新读取，不得跨HTTP持长SQLite读事务或混页；事件与状态更新在同一catalog事务提交。乱序、重复、遗漏、cursor gone或旧Gateway export不能覆盖更新的confirmed revision，必须重读权威snapshot/受影响分支及breadcrumb。pending项在搜索、breadcrumb、分页和计数中只能作为显式本地投影，不能伪造后端cursor、total或跨端已提交结果。

确定`rejected|cancelled|dependency_failed`后，客户端 MUST查询权威snapshot并移除失败intent及传递依赖，再对最新confirmed基线仅在本地投影重放仍有效的独立pending intent，不得修改已accepted命令的payload、preimage或operation ID；不得用整树逆补丁覆盖后续成功操作或其它客户端变更。错误 MUST显示受影响node、失败原因和可重新发起的入口，保留仍存在的展开/选择状态；缺失node定位最近有效祖先。HTTP超时/断线/202丢失属于`unknown`而非失败，必须保留pending标识并按同一ID查询/重试；不能直接回退或换ID重发。local outbox只在terminal结果与对应catalog revision完成对账后清理，不得把未确认状态标记success或提供无法确认安全性的纯本地撤销。

#### Scenario: 快速连续移动与独立操作

- **WHEN** 用户在前一个HTTP请求未完成时连续移动多个Session/Folder，并对同一node连续改名或移动
- **THEN** Web立即按输入顺序投影全部pending变化且交互不等待每次后台执行；同node命令按dependency/queue_seq提交，独立命令可在前一命令失败后继续，后端每个命令只应用一次

#### Scenario: 本地outbox写入失败不派发命令

- **WHEN** Web已同步显示pending移动但对应IndexedDB写入失败，用户随后刷新页面
- **THEN** 前端在失败当次立即撤销该intent及依赖并显示明确本地存储错误，未向Backend派发该operation；刷新后从权威catalog加载原状态，不出现后端迟到提交或静默丢失一个已发送命令

#### Scenario: 新建文件夹后立即移动Session进去

- **WHEN** 新Folder尚未收到202而用户已将Session拖入它，随后批量入队或跨批接受回执
- **THEN** 前端立即使用client_ref投影；后端在acceptance时分配稳定Folder ID并以operation依赖解析后续move，创建失败使move成为dependency_failed且两者从投影回退，不能留下幽灵目录或把临时ID写入catalog

#### Scenario: 并发客户端修改与局部回退

- **WHEN** 客户端A有三条pending命令，其中第二条因客户端B已修改同node而在执行时冲突，第一条已committed且第三条独立
- **THEN** A先取得第二条terminal和最新catalog revision，撤销第二条及其依赖而保留第一条已提交事实，按新基线重放第三条；不能回到A最初整树快照、覆盖B的变更或展示虚假的全批成功

#### Scenario: 网络未知结果与刷新恢复

- **WHEN** Backend已durably接受或提交operation但202/事件响应丢失，浏览器随后刷新或工作区切换后重开
- **THEN** 本地outbox保留同一ID和preimage，先查询服务端状态再对账；未知时同key重试只得到原receipt/terminal，不重复执行，也不因断网直接回退后被迟到提交反向移动

#### Scenario: 事件乱序、cursor gap与Gateway旧快照

- **WHEN** navigation事件重复、乱序或cursor gone，且Gateway export/旧分页响应落后于已确认catalog revision
- **THEN** 客户端按operation ID/event_seq去重并获取一致的权威snapshot/相关分支和breadcrumb，旧响应不得覆盖新基线；本地pending继续单独投影且不污染服务端分页cursor/total

#### Scenario: 递归删除预检失败与提交后排空失败

- **WHEN** 一个pending递归删除因pinned retention在catalog deleting前被拒绝，另一个已提交整树deleting后物理隔离进程崩溃
- **THEN** 前者从pending投影恢复最新active子树并报具体blocker，pending隐藏期间已打开聊天仍按已提交catalog工作、不提前销毁owner；后者按已提交目录确认逻辑删除，由后台保留原操作回执及诊断并按原`NavigationSubtreeDeleteRecord`恢复。待排空与收尾失败不弹出目录操作错误，不阻塞已提交删除的界面收敛；新的业务仍不得进入已删除子树

#### Scenario: Backend在入队和执行之间重启

- **WHEN** 202已返回但worker尚未执行时Backend退出，或者事务已提交但terminal SSE尚未送达时退出
- **THEN** 新owner按持久queue_seq/operation record继续或返回原terminal，目录事实、事件和幂等记录各一次，客户端状态查询可补齐丢失事件而不重复应用

### Requirement: 集合型 mutation 遵循统一的乐观收敛判据

前端 SHALL 按操作性质选择唯一收敛策略：改对象字段用后端返回值整体替换该对象；改集合成员且破坏性（删除会话、删除文件夹）用本地收敛投影加异步确认加权威校验兜底；改集合成员且可逆（新建、移动、重命名）用本地收敛投影加异步确认；只读观察才重取且必须能按目标精确重取。任何集合成员变化在其成功路径 MUST NOT 触发全量重取整个集合或整棵目录树；全量重取只允许在基线 revision 冲突、跨端并发写入或本地投影不可信时作为显式可观测的校验兜底。

乐观投影 SHALL 只由已提交权威快照加本地有序命令重放计算得到，MUST NOT 修改后端权威镜像、MUST NOT 被当作业务事实提交给模型或持久化链路；仅 pending 或仅 accepted 的意图 MUST NOT 进入 canonical history、MUST NOT 触发 owner rehydrate 或重新 seal。

本条与「会话目录编辑必须支持乐观投影、持久入队和失败回退」是集合型 mutation 统一乐观协议的**唯一规范载体**，四个必答问题分别由既有条款承载，MUST NOT 另立第二份协议 requirement：① 权威基线（已提交快照 + revision）由「会话目录编辑…」首段「只以 workspace `navigation/session-catalog.sqlite` 已提交 node 为业务事实」与「revision-pinned catalog snapshot/分页」承载，取证落点为该 requirement 的 Scenario「事件乱序、cursor gap 与 Gateway 旧快照」；② 本地意图排序（有序队列 + 依赖）由该 requirement 的 `client_sequence` 同分区有序与 `created_by_operation_id` 跨批依赖条款承载，取证落点为 Scenario「快速连续移动与独立操作」「新建文件夹后立即移动 Session 进去」；③ durable acceptance（202）不等于已改完由该 requirement「202 只表示 durable acceptance，不得显示为成功」承载，取证落点为 Scenario「网络未知结果与刷新恢复」「Backend 在入队和执行之间重启」；④ 失败收敛（重读权威 + 重放仍独立的命令 + 依赖失败项一并终结）由该 requirement 末段与本条 Scenario「冲突时才走全量校验兜底」承载，取证落点为 Scenario「并发客户端修改与局部回退」「递归删除预检失败与提交后排空失败」。

#### Scenario: 删除集合成员不重取全集合
- **WHEN** 用户删除一个会话且该 operation 进入 committed
- **THEN** 前端从本地投影移除该成员并保持其它成员与展开状态不变，MUST NOT 因该成功结果再次请求整个会话列表或重拉整棵目录树

#### Scenario: 改对象字段用返回值整体替换
- **WHEN** 用户修改一个对象的字段且后端返回更新后的完整对象
- **THEN** 前端用该返回对象整体替换本地对应对象，集合其余成员与顺序不变

#### Scenario: 冲突时才走全量校验兜底
- **WHEN** 本地投影的基线 revision 与后端权威 revision 不一致，或检测到另一客户端的并发写入
- **THEN** 前端显式重读权威状态并重放仍独立的本地命令，且该重读在界面上可观测，不做静默重拉

### Requirement: 文件树必须精确失效与权威收敛，Gateway 导航必须接入同一意图协议

右侧文件树 MUST 保持对象级替换与精确子树失效，MUST NOT 退回全量重载；Gateway 工作区导航的集合成员mutation只有在tasks10.1判定该面需改造时，MUST接入本change已冻结的同一意图协议核心（唯一 `client_operation_id`、同分区有序 `client_sequence`、durable acceptance 不等于完成、按 ID 查询操作状态、迟到重放返回原终态、同 key 异 preimage 冲突），MUST NOT另立第二套协议语义。未有该面独立开工证据时按10.7登记不实施，不借文件树或Session catalog的判定开工。

协议核心是共享语义，**operation 记录、执行 worker、事件通道与唯一键空间由该集合的权威 owner 各自实例化**：工作区目录的 owner 是工作区后端（`NavigationMutationRecord`）；Gateway 工作区导航的 owner 是 Gateway 控制面自身（MUST NOT 被读成「Gateway 不许接管自有导航」）。文件树是否引入异步受理，**由量化前置决定**（见 tasks §10.4b）：量化证明无瓶颈时 MUST NOT 引入，MUST NOT 以「一致性更好」为由先行实现。量化结果未达到开工条件时也 MUST NOT 默认引入，SHALL 按 10.4b/10.7 具名登记本轮不实施及证据原因，不将其伪称为已验证无瓶颈；精确失效、单目录替换和权威增量义务持续有效。

Gateway 导航的幂等唯一键 SHALL 为 `(owner_scope, actor, client_operation_id)`；`owner_scope` SHALL 由认证路由所在 Gateway 的持久 `gateway_id` 与固定集合名 `workspace_navigation` 组成，不包含工作区 ID、激活目标、连接 ID 或 channel epoch，actor SHALL 单独取认证主体，不信任客户端自报归属。工作区后端的 `(gateway_id, workspace_id, actor, client_operation_id)` 是另一 owner 实例的唯一键空间，不得混用。Gateway 导航 operation 表 SHALL 与工作区 `NavigationMutationRecord` 逐项对应意图身份、preimage、client/queue 顺序、依赖、状态、receipt revision、终态结果/错误和事件提交义务；集合目标与归属字段由本 owner 实例化，MUST NOT 定义第二套状态机或复用 config 域记录代替导航 operation。此定义不代替 Gateway 导航的独立量化开工门。

文件树的影响面 MUST 用精确子树失效（丢弃该路径及其后代缓存并中止在途请求）表达，MUST NOT 以把全部已展开目录标记为过期再逐个重载的方式作为成功路径。文件变更事件流 MUST 接成权威增量修正通道，使外部变更（Agent、终端）驱动树增量更新，与本地乐观投影形成收敛闭环。

当原tasks10.4b分支①成立时，文件owner MUST按design9.2.2a统一目录索引、持久operation与恢复worker，目录观察revision由当前工作区后端发布并经list/operation/SSE携带；MUST NOT借Session catalog revision或前端自证。真实文件系统保留文件事实，目录索引 MUST NOT隐式注册逐文件长期身份或上下文快照。目录分页绑定目录revision，外部变更按同owner观察发布。四个现有集合写入口create/paste/copy/upload MUST直接迁入同一202协议，不保留同步旁路；正文PUT的expected_revision合同保留。文件树的删除、重命名与移动同样沿现有文件 owner 的持久 operation，不增加同步旁路。

文件operation MUST固定workspace/scope/root及规范path，以真实目标path及源/目标祖先链确定同目标冲突和因果依赖；未接受client_ref与accepted后的`created_by_operation_id + relative_child_path`不得冒充稳定文件ID。worker MUST执行时校验受影响目录版本与路径事实，外部冲突明确失败，不对无关目录做全局CAS。上传 MUST在202之前把全部payload及其路径/长度/hash清单durably保存到本工作区operation staging，恢复不得依赖HTTP UploadFile句柄或当前激活workspace。原local-token认证scope和稳定actor由现有认证owner提供，传输选项不得成为免认证合同。202丢失、同ID重试和异preimage冲突遵循既有意图协议。

文件系统副作用与SQLite记录 MUST有本operation的恢复证明，MUST NOT伪称跨介质原子；多文件失败 MUST明确报告已发布部分及未知效果，不能伪报全部未执行/回滚或盲重放。terminal结果、目录revision与事件由唯一文件owner发布；成功terminal的查询和事件 MUST携带与同次目录键/revision配对的受影响父目录有界分页快照，使前端直接替换该目录，MUST NOT只给版本再要求成功路径GET目录。迟到结果 MUST NOT覆盖更新的权威版本，MUST NOT返回整树快照。恢复只核原operation的目标与暂存，不扫盘重建另一套事实。全部四项结构及边界取值以design9.2.2a为本requirement的细化，验收须覆盖目录版本/路径依赖/上传恢复及既有精确收敛义务。

#### Scenario: 文件集合操作受理后重开
- **WHEN** 已有文件create/paste/copy/upload返回202后进程退出，或受理响应丢失且浏览器重开
- **THEN** 同operation ID查询或重试返回原受理/终态，worker按持久路径和payload清单恢复，前端仍显示pending直到权威terminal；不得改投当前激活工作区或重复写入

#### Scenario: 上传失败保留真实效果
- **WHEN** 多文件上传在受理前失败，或accepted后部分文件已发布而下一发布失败
- **THEN** 前者不得返回202且无accepted operation；后者报告原operation的已发布部分和待核实效果，并按原证明恢复或明确失败，不伪报完整回滚，不覆盖其它客户端新文件

#### Scenario: 新增文件只失效受影响子树
- **WHEN** 用户在已展开的目录树中新建一个文件
- **THEN** 成功结果仅替换包含该文件的目录，后续成功路径目录GET为零，其它已展开与未受影响cold目录的缓存和凭证不变；进入202分支后使用同owner terminal的配对目录快照，MUST NOT 重载全部已展开目录。意图所需目标无权威基线时可在受理前按需读取该目标，MUST NOT为了补版本重读已有权威基线

#### Scenario: 文件树无瓶颈时不引入异步受理
- **WHEN** 文件树的完整量化按tasks10.4b原顺序判定命中无瓶颈分支②的全部条件（含分支①各开工条件均不成立）
- **THEN** 文件树 MUST NOT 引入异步受理，只保留对象级替换、精确子树失效与事件增量收敛，MUST NOT 为「统一协议」而增加未证实的复杂度

#### Scenario: 外部变更经权威增量收敛
- **WHEN** Agent 或终端在树外部修改了文件，事件通道送达批量变更
- **THEN** 前端按该增量修正对应目录的投影，MUST NOT 依赖全量重载来体现该变更

#### Scenario: 已进入意图协议的集合型 mutation 不得绕开核心
- **WHEN** 为已进入意图协议的会话目录树/Gateway工作区导航新增成员写操作，或文件树按量化前置进入异步受理分支后新增成员写操作
- **THEN** 该操作 MUST 接入同一协议核心，MUST NOT 定义冲突语义；operation 记录与 worker 由该集合的权威 owner 实例化，MUST NOT 保留绕开幂等与终态语法的同步直接写入通道。文件树未进入异步受理分支时仍遵守单目录替换、精确子树失效与权威事件增量，MUST NOT 因本 Scenario 新增异步机制

### Requirement: 目录列表读取工作量必须与页大小相关

会话目录的列表读取 MUST NOT 为每个会话逐一读取并解析其 manifest 文件；其读取工作量 MUST 与返回页大小相关，MUST NOT 与工作区内的会话总数相关。工作区目录索引是成员与顺序的唯一来源，不得为补齐列表字段而退回逐会话文件读。

#### Scenario: 大工作区列表读取工作量有界
- **WHEN** 一个工作区包含上千个会话而调用方只请求一页
- **THEN** 后端为该页服务的 manifest 文件读取次数 MUST 与页大小相关，MUST NOT 随工作区会话总数线性增长

### Requirement: 集合型 mutation 改造必须先量化后开工

集合型 mutation 的读放大修复与乐观接线 SHALL 以隔离工作区的量化实测为开工前置：未取得端到端耗时、HTTP 请求数与后端文件系统读次数的数字前 MUST NOT 开工；实测 MUST 在隔离工作区进行，MUST NOT 只给推断值。若实测证明某条改造对应的瓶颈不存在，该改造 MUST NOT 开工，MUST NOT 以架构改动换取未证实的性能收益。

#### Scenario: 未量化不开工
- **WHEN** 一条集合型 mutation 改造尚未取得隔离工作区的量化数字
- **THEN** 该改造 MUST NOT 开工，且 MUST NOT 以「预期会更快」为由先行实现

#### Scenario: 瓶颈不存在则不开工
- **WHEN** 实测数字证明读放大或重拉在该规模下不构成可观测瓶颈
- **THEN** 对应改造 MUST NOT 开工，并如实登记为不实施，MUST NOT 为凑任务勾选而实现

### Requirement: main thread 与 durable child thread 必须支持真实的多任务协作模型

系统 SHALL 将每个 Session 的 main thread 作为默认用户任务和长期用户上下文入口，并允许用户使用不同 Session 的 main thread分别承担 Git 管理、代码分析、实施或报告汇总等独立任务。需要独立上下文时，系统 SHALL 支持在同一 Session 内显式创建 durable child thread；自动委派按原 owner 接受独立任务；child thread MUST 复用与 main thread相同的消息、执行、checkpoint、历史和恢复合同，但使用显式、可审计的能力配置。当前 child thread MUST 禁用 Goal，Goal 的 Session 默认入口 MUST 只定位 main thread。

child thread MUST 拥有独立 Turn、item、history、active view和执行状态。系统不得为方便委派而把完整 main-thread history隐式复制到 child，也不得把 child原始历史合并回 main；委派输入只能包含明确选择的任务 seed、引用和能力信息，完成汇报必须保留 parent/child thread、delegation、source execution/item provenance。用户普通发送与独立委派任务都创建 child-local Turn，分别保存真实用户根和任务根；显式 steer 按同一任务 Turn、阶段和权限合同向该 child 的精确活动执行追加非 root 输入，保留 main history 与原 Goal 状态。

每个SessionThread MUST持久化独立`ThreadExecutionQueue`。其唯一控制存储为该 Thread rollout SQLite，禁止以 Session pending JSON 或内存 dequeue 作为第二权威。queue entry 与 canonical acceptance/internal admission MUST 使用同一事务和原 admission commit cursor，不再另分配平行的 admission journal。领取至任务启动期间保留 durable claim，backend 重启先证明旧 holder 不再持有执行权，再按原身份继续或按既有 execution-lost 合同收敛；不能在 create_task 前删除唯一待执行事实。需要新execution的可信用户acceptance、delegation admission和内部wakeup在owner事务中分配不可重排的thread-local`admission_ordinal`及幂等identity；独立任务 acceptance 立即持久化自己的 Turn/root/initial execution和`logical_turn_ordinal`，busy thread上的新root/seed使用queued visibility。每个active execution MUST冻结`ExecutionContextFence(admission_ordinal, logical_turn_ordinal, admitted_view_revision, execution_id)`及默认Turn级`ResourceActivationSnapshot`；后续model-call plan只能包含fence之前已可见history及当前execution因果产生的assistant/tool事实和按 execution-steering 合同已应用的非 root 用户输入；准备可临时加入一条同目标 pending 候选，但必须在同一 seal 事务转为 applied 后才成为可发送选集，必须按`causal_admission_ordinal`排除更晚未admit的root、entry-scoped seed/notice和execution。fence不得让独立ambient source的新revision丢失：文件/Skill/team revision仍由ResourceRegistry异步发布，但默认`turn`边界只在execution取得active slot时冻结一次，当前Turn后续tool-loop不得漂移；只有resource kind显式配置`model_call`时，后续model-call preparation才可从Registry内存snapshot激活新revision。两条路径都不得在请求阶段读取源。当前execution在未来root之后物理append的item仍按Turn因果/plan ordinal排在未来Turn前，`item_sequence`不得作为model/history全局排序替代。

同一thread任意时刻至多一个active root execution，其余保持runnable/pending，按 session-fifo-message-delivery 的持久调度位置及普通用户消息优先规则准入；默认顺序沿原 admission ordinal，显式重排不改 admission identity。workspace容量调度只能延迟、不能越过合法队首。前一execution终态后，owner MUST 按 session-fifo-message-delivery 的队首策略核验合法派发边界，再在同一事务激活下一entry、推进其visibility并冻结新fence，完成后才允许before-model和seal；不得让queued root提前进入旧execution。取消/失败保留ordinal及terminal queue/Turn record，不得删除后重排；未开始即取消的已接受任务 Turn保持可审计cancelled且不调用Provider。属于现有execution的tool result、provider callback或resume signal必须绑定原execution并由generation fence提交，不能伪装成新queue entry；显式interrupt/cancel是控制操作，不是高优先级插队。不同thread拥有独立active slot，sibling child和其它Session可以并行。Session 查询只聚合已发布 Thread 的控制投影；主窗口主聊天与显式 thread 查询保持原精确范围，policy/取消继续核快照 precondition，不以 Session 聚合展示顺序改变各 Thread FIFO。fork 只保留来源历史事实，不复制或恢复来源 queue/claim/Job；目标后继输入建立自己的新 entry。

独立任务入口 MUST 在返回 accepted/queued 回执前，经唯一 acceptance owner 提交 Turn、不可变 root 和 initial execution；Runner MUST 只核验并消费同一 acceptance，MUST NOT 将首次持久化延迟到执行启动。queued Turn MUST 立即可由 history API 读取，但 MUST NOT 提前占用 active slot、启动 checkpoint 或冻结资源激活 snapshot。已接受的独立执行任务 SHALL 只允许调整 policy 或取消。尚未被领取的普通 Composer 排队输入 SHALL 能通过原队列 owner 撤回并回到本端 Composer 列表。取回编辑 SHALL 先核验原附件引用；无法取回或已领取时 MUST 保留原执行路径。编辑结果 SHALL 以新的 Native 提交 identity 重新接受。policy 更新 MUST 保持原 identity/ordinal；删除 MUST 保留原 Turn/root/ordinal 及 cancelled 终态，不修改已接受的正文和附件。

普通会话的 Composer SHALL 分别保存默认草稿和最近输入列表。默认草稿保存正文、附件引用和光标，列表项以稳定的前端 ID 标识，并关联 Native 输入或历史消息。取回和发送按前端 ID 更新列表尾部，连续取回按点击顺序等待撤回回执。相同正文的独立提交保持独立前端 ID。只有选中内容参与发送，接受默认草稿时仅清理本次提交版本。列表项的图片与文件复用原引用及缩略图，关闭或移除本地卡片不得删除原消息资源。Native 队列决定执行资格和顺序。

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

#### Scenario: 排队控制不改写已接受的独立任务输入

- **WHEN** 用户查看已排队的独立任务、修改其 policy 或取消尚未消费的任务
- **THEN** 正文和附件保持原值；policy 更新保持 identity/ordinal，取消留下同一 Turn/root/ordinal 的 cancelled 历史且不调用 Provider，其余消息顺序保持原状

#### Scenario: 连续取回普通排队消息后浏览最近输入

- **WHEN** 默认草稿 D 包含正文、附件和光标，用户按顺序取回尚未开始的 A、B，两次撤回均已确认
- **THEN** 本端列表尾部按 A、B 排列并打开 B；光标置于 B 末尾。正文未改动、无选区且光标在整个输入框首尾时，方向键可在 A、B、D 之间移动；回到 D 恢复原内容及光标。发送其中一项仅提交该项及其附件，其余编辑项和 D 继续可用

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

### Requirement: durable Thread 与 resident runtime 必须分离

系统 SHALL 将 SessionThread 的 durable identity、catalog metadata、GraphBinding、canonical history、checkpoint/context view、CSM control state和 ToolSet applied binding与进程内 resident runtime分离。每个 durable SessionThread（包括 main 与 child thread）的默认 idle unload threshold MUST 为30分钟；当 thread没有 active、runnable或pending execution，没有未收敛 model/tool call或 mutation transaction，没有 runtime lease，且debug owner已核实没有`launch_pending`进程claim、`starting|running|paused|stopping`调试进程或`reconcile_required`阻断，并连续达到该阈值无 execution、消息准入或 runtime callback活动时，系统 MUST 卸载可重建进程内运行资源，不得删除、归档、重命名或改写该 thread的持久事实。外部terminal/browser资源的释放 MUST 由领域owner按`add-workspace-persistent-resource-management`的唯一保留合同执行：立即停止、核实并删除来源Thread的`thread`临时资源，保留`workspace`资源原实例并移除该Thread关联；`LifetimeScope.close()`本身不得直接停止业务资源。活动调试期间不累计idle时长；调试owner核实终态并结清lease后重新起算30分钟，residency owner只消费该阻断状态而不决定业务进程停止。

普通 thread列表、状态、历史和详情读取 MUST 使用 cold read路径，不得仅因用户查看 child历史就初始化模型、工具、graph或可写 ContextStore runtime。新执行 MUST 在原 `(session_id, thread_id)` 上延迟装配当前 Graph；仅从非终态检查点续跑原执行时，才校验原检查点的 GraphBinding 与调度结构。卸载前后已经提交的上下文字节、prefix epoch、tracked registration、diff基准和ToolSet binding必须保持一致。idle unload不得被解释为Skill/上下文到期，也不得生成 context item。

系统 MUST 从唯一 runtime manager 提供只读 `ThreadResidencySnapshot`，至少包含精确 `session_id/thread_id`、`residency=cold|loading|resident|unloading`、执行状态、`last_activity_at`、`idle_deadline_at` 和去敏 `blocking_reasons[]`。该 snapshot 是观测投影，不是 canonical/CSM/team 状态；查询它不得唤醒 runtime。idle 判定 MUST 使用可注入的单调 Clock port，生产值始终是30分钟，测试可以通过 fake clock 精确推进到阈值而不等待真实时间。

#### Scenario: child thread 空闲30分钟后卸载资源

- **WHEN** 一个durable child thread连续30分钟没有活动，且不存在执行、未收敛工具调用、mutation或runtime lease
- **THEN** 系统释放其可重建的进程内Agent资源并把thread标记为cold；其历史、checkpoint、GraphBinding、CSM/ToolSet状态和用户可查看性保持不变

#### Scenario: main thread 空闲30分钟后卸载资源

- **WHEN** 一个 durable main thread 连续30分钟没有活动，且不存在执行、排队任务、未收敛工具调用、mutation或runtime lease
- **THEN** 系统只释放该 main thread 的可重建进程内资源并标记为cold；其Session、历史、checkpoint、GraphBinding和CSM/ToolSet状态不变，Workspace资源保留原实例并移除该Thread关联

#### Scenario: 活跃任务阻止空闲卸载

- **WHEN** idle deadline到达时child thread仍有active/pending execution、未收敛model/tool call或持有runtime lease
- **THEN** 系统不得卸载该runtime；必须等待这些条件真实收敛并重新计算空闲窗口，不得伪造取消或完成状态

#### Scenario: 活动调试进程阻止Thread卸载

- **WHEN** child存在未结清的`launch_pending`进程claim或处于`starting|running|paused|stopping`，且fake clock越过30分钟，随后debug owner核实进程不存在/退出并结清lease
- **THEN** 前一阶段thread仍resident且`blocking_reasons`含脱敏debug阻断；终态后重新起算完整30分钟，无其它阻断才可cold；停止失败或重启后进程状态无法确认时保留`reconcile_required`且不得靠`LifetimeScope`关闭虚报停止

#### Scenario: 查看历史不恢复执行资源

- **WHEN** 用户只是在右侧侧边栏打开一个cold child thread的历史
- **THEN** 系统通过持久history projection返回内容并保持runtime cold，不创建模型client、工具实例、compiled graph、execution或新的context assembly

#### Scenario: cold child 收到新消息后延迟恢复

- **WHEN** 用户或精确内部wakeup向cold child thread发送新的可执行消息
- **THEN** 系统在execution admission阶段建立新runtime generation，按原 Thread 身份使用当前 Graph 运行新消息，继续使用原上下文和归属

#### Scenario: 迟到 callback 只能写入当前 Thread generation

- **WHEN** Thread unload 或 backend 重启后，旧 runtime generation 的后台任务、资源 owner 或 terminal callback 到达
- **THEN** callback MUST 通过精确 `(session_id, thread_id)` 重新取得当前 owner 或持久化 wakeup，并校验 generation/lease；旧实例不得提交 mutation，结果不得回退到 Session main thread

#### Scenario: fake clock 精确验证产品30分钟阈值

- **WHEN** 测试使用同一 scheduler 的 fake Clock 把child idle时间从29分59秒推进到30分00秒
- **THEN** 29分59秒时residency仍为resident，到30分00秒且无blocker时才转为cold；测试不得改短产品阈值、sleep 30分钟或通过写库伪造状态

### Requirement: Graph 恢复契约属于执行检查点

SessionThread 创建记录 SHALL 冻结创建时的 GraphBinding 与能力描述，供创建校验和原操作重入。新执行 SHALL 选择当前受注册的 GraphBinding，包括普通消息、Goal、内部唤醒，以及可证明尚未发出首个模型请求或外部操作的启动恢复。各 generation 继续以精确 Thread 为归属，同代复用编译实例，调用时注入本次 admission。

真实 Graph 执行的检查点 SHALL 保存当前 execution identity、四字段 GraphBinding 和调度结构及可续跑工具审批规则的摘要。非终态自动续跑 MUST 读取原固定检查点，取得相同的调度证明并逐字段验证 factory selector。缺少证明或不匹配时，原执行进入既有失败收口。backend 启动和普通只读查询 MUST NOT 提前编译 Graph；Graph 进程对象不得持久化。

#### Scenario: 原检查点缺少执行 Graph 证明

- **WHEN** 启动恢复发现一项可能续跑的工具调用，但原检查点无法证明 execution identity、受注册的 GraphBinding 或调度结构
- **THEN** 恢复沿原执行结算路径处理，会话 Trace 保留原失败原因。启动预检发现的拒绝同时进入启动诊断。已结算的个别执行失败不得阻断健康工作区发布路由

#### Scenario: 旧 Thread 启动新执行

- **WHEN** 已创建的 Thread 在 Graph 更新后接受新消息、Goal 或内部唤醒
- **THEN** 当前 Graph 在原 Thread 上执行，并为本次 execution 写入独立的检查点证明

#### Scenario: 旧历史 Fork

- **WHEN** 来源 Thread 的历史和切点有效，且创建时记录的 Graph revision 已退出当前运行
- **THEN** 来源 owner 仍可冻结并导出历史；Fork 目标使用自身当前 Graph 创建，原操作重试复用目标冻结的创建记录

### Requirement: Thread 后台任务与邮箱按稳定身份持久恢复

后台任务和邮箱 MUST 归属于精确的 `(session_id, thread_id)`，不得只用 Session、可复用的 Agent 名称或内存对象作为 owner。可由 Agent 工具启动的后台任务 MUST 具有版本化 typed 恢复描述和 checkpoint handler；缺少该恢复能力时，任务 MUST 在接受前明确失败。任务创建 MUST 先持久化稳定 `task_id`、handler 及版本、输入身份、状态和初始 checkpoint，再向调用方确认；checkpoint MUST 记录可恢复的 typed 进度与外部操作幂等身份，不得序列化 Python 协程、进程句柄或 compiled graph。backend 重启后 MUST 按最近已提交 checkpoint 恢复同一任务。活动任务的 Thread lease 在任务进入已核实终态或安全挂起状态前 MUST 阻止 Thread idle unload。恢复时若无法确认外部副作用是否已经发生，owner MUST 暴露 `reconcile_required` 并停止自动重放；已有数据缺少可用 handler 或 checkpoint 时 MUST 明确报告中断/待恢复状态，不得伪报成功或静默丢弃。

后台任务和邮箱的权威读写 MUST 复用现有 SessionControlStore 与同一 Session 的 `session-control.sqlite`，按精确 Thread identity 分区并由权威 catalog/resolver 定位。运行时注册表 MUST 只持执行句柄和已提交事实镜像；`agent_id` MAY 作业务 selector，但 MUST NOT 代替 Thread owner。任务 descriptor、初始 checkpoint 和既有 operation owner 的任务 lease MUST 在同一写事务中创建或恢复；提交前崩溃 MUST 不留下孤立 lease 或部分任务，不能用另一套恢复记录补偿分离提交。旧 `background_tasks.json` 与无持久 owner 注入的内存 emit 旁路 MUST 物理下线，不保双读、双写或旧数据迁移。现有时间任务 MUST 使用版本化 typed step handler，在同一 SQLite 写事务中提交输出 mailbox 消息及任务 checkpoint；失败 MUST 不留下部分已提交事实，外部执行 MUST NOT 持有数据库事务或 lifecycle gate。

每个 Thread 的 mailbox MUST 保存在该 Thread 的 durable storage owner 中，并由稳定 `message_id`、精确 Thread owner、来源身份、顺序、内容和消费状态组成；存储位置 MUST 通过权威 Session/Thread catalog 与统一 resolver 定位。发送只有在消息已持久接收后才可确认；相同 identity/相同内容的重试 MUST 返回同一消息，不同内容 MUST 明确冲突。目标 Thread 只有在其 checkpoint 或等价的原子消费记录已提交该 `message_id` 后才可确认消费；checkpoint 未提交时允许以同一 identity 重投，已提交时不得再次应用该消息。任务输出和 mailbox 写入之间的崩溃恢复 MUST 复用同一 message identity，不能产生重复逻辑消息。冷 Thread 的任务和 mailbox 读取 MUST 不加载 Agent graph；实际执行或消费消息 MUST 经该 Thread 的 execution admission 创建/恢复唯一 runtime generation，不得回退到 main thread 或向旧 generation 写入。

收集工具返回冻结 batch MUST NOT 提前确认消费。消费 ack MUST 由真实 canonical ToolResult 提交触发；提交后、ack 前崩溃的恢复 MUST 通过既有 canonical SQL locator 与冻结的精确 Thread/model-call/tool-call identity证明提交，随后补齐同一消费 identity 的 ack。未提交结果 MUST 保留原 batch 和可重试状态；不得根据工具返回正文、内存返回值或当前最新 ToolResult 猜测已提交。未知外部效果的资源 `reconcile` 动作 MUST 只调用原注册 handler 的 typed 核实入口；未确认时保留原恢复证据和 lease 阻断，确认后沿原 identity/checkpoint 收敛，不得盲重放普通 step 或删除待核实记录。

#### Scenario: 任务创建在确认前已进入持久记录

- **WHEN** Agent 工具请求在 Thread 中启动可恢复后台任务
- **THEN** 系统先提交该 Thread 的 `task_id`、handler 版本、输入身份和初始 checkpoint，再返回任务 identity；同一创建请求重试返回同一任务，不同输入不得复用原 identity

#### Scenario: 创建 lease 后、descriptor 写入前进程退出

- **WHEN** 独立进程在同一创建事务内写入任务 lease 后、写入 descriptor 前退出，随后重开持久存储
- **THEN** 未提交的 lease 和任务均不存在；重试沿原稳定 identity 原子创建完整任务，不保孤立 lease 或新增补偿恢复权威

#### Scenario: 进程重启后从已提交 checkpoint 恢复任务

- **WHEN** backend 在可恢复任务运行期间退出，随后使用同一工作区重新启动
- **THEN** owner 按原 `(session_id, thread_id, task_id)` 和最后已提交 checkpoint 恢复任务，不重复创建任务，也不需要恢复旧协程或 compiled graph

#### Scenario: 外部副作用结果未知时停止重放

- **WHEN** backend 在外部操作已发出但结果尚未核实的窗口崩溃
- **THEN** 任务进入可见的 `reconcile_required` 状态并保留原 operation identity；owner 在核实之前不得重发可能造成重复副作用的操作

#### Scenario: mailbox 消息在 Thread runtime cold 时仍可读取

- **WHEN** 用户或后台任务查询一个 cold Thread 的邮箱
- **THEN** 系统按持久 Thread owner 返回已提交消息和消费状态，不创建模型 client、工具实例、compiled graph 或可写 runtime

#### Scenario: 消息消费与 checkpoint 提交之间崩溃

- **WHEN** Thread 收到一条消息后，在 checkpoint/消费记录提交前崩溃，并在恢复后重试同一消息
- **THEN** 邮箱以同一 `message_id` 重新投递；checkpoint 提交后该消息被标记已消费，后续恢复不会将它作为新消息再次应用

#### Scenario: canonical ToolResult 已提交、消费 ack 前进程退出

- **WHEN** 真实 CanonicalItemSink 提交收集工具的 ToolResult 后、通知邮箱 ack 前独立进程退出，随后重启
- **THEN** owner 只读既有 canonical 索引核实精确 Thread 和原 tool-result identity，补齐原 batch 的 ack；重试仍返回同一冻结 batch，不重新收集或应用消息，未提交的其它 batch 不受影响

#### Scenario: 任务输出写入邮箱后、checkpoint 推进前崩溃

- **WHEN** 时间任务在同一写事务中执行了 mailbox 插入、尚未完成输出序号 checkpoint 提交时独立进程退出
- **THEN** 重开后消息与 checkpoint 的未提交变化均不存在；恢复从原已提交 checkpoint 继续，复用原 `message_id`，目标邮箱只保留一条逻辑消息

#### Scenario: 旧 runtime callback 不得写入替代 Thread

- **WHEN** Thread unload 或 backend 重启后收到旧 runtime generation 的任务完成回调
- **THEN** owner 通过任务和 Thread generation fence 拒绝旧实例写入，并把完成结果提交给精确 Thread 的当前 owner 或保留为待核实事实；不得投递到 Session main thread

### Requirement: Canonical item 具有稳定身份和语义顺序

`CanonicalItemRecord.status` 完整枚举固定为 `completed | partial | incomplete | cancelled | failed | unknown`，六者在 JSONL 中都表示终态；`completed` 表示 semantic item 的声明 payload 已完整收敛并可按 schema 正常投影，`partial` 表示截至中断/停止边界已持久化的完整 payload 快照但尚未达到正常语义完成边界；二者都只能写成一个 immutable JSONL item，不能把已提交的 `partial` 原地改成 `completed`。`open`、`active`、`running`、`draft` 和 `completed_empty` 只允许出现在内存 draft 或 assembly/Turn/control state，不能写入 canonical item。ItemDraft 只能从内部 `draft` 转移到上述六个终态之一；item 写入后不得更新、删除、覆盖、插入重排或改变 status。retry、resume、纠错必须追加新的 item identity，并用 `retry_of`/`resumes`/`supersedes` 关系连接旧 item；没有稳定 payload 的崩溃 draft 只能通过 control outcome 记录 execution lost，不能补造 `status=unknown` item。非 `completed` item 不得作为正常 final response；tool result 的已提交 payload 如果外部执行结果未确认，必须在其 typed payload 内使用 `tool_outcome=unknown` marker，且不可作为成功 replay input。`tool_outcome` 不是 `CanonicalItemRecord.status`，执行/控制记录的 outcome 也不得引入带 outcome 前缀的 unknown 状态别名。

系统 SHALL 将用户输入、非用户任务输入、assistant 输出、reasoning、tool call、tool result、需要持久化的 runtime notice、压缩摘要和未知 Provider 扩展表达为带 schema version 的 `CanonicalItemRecord`。格式4的必填核心字段必须非空且同时存在：`format_version=4`、`record_type=item`、`item_sequence`、`item_id`、`semantic_kind`、`payload_kind`、`status`、`producer_ref`、`payload`、`content_hash`、`created_at` 和 `extensions`；其中 `extensions` 至少是空 object，`producer_ref` 是单一完整 payload producer，`payload` 必须与 `payload_kind` 匹配。`turn_id`、`turn_scope`、`message_group_id`、`projection_group`、`projection_identity`、`tool_result_evidence`、`source_manifest` 和 `wire_role` 是按语义可空/可省略的 typed 关联或投影字段，不得被 reader 当成隐含默认值；格式4 item-line 禁止通用 `metadata` 顶层字段。`semantic_kind` MUST 使用固定枚举 `user_input | task_input | assistant_output | reasoning | tool_call | tool_result | runtime_notice | compaction_summary | attachment | extension`，`payload_kind` MUST 使用完整枚举 `text | structured_content | tool_call | tool_result | summary | attachment_ref | opaque | extension`。不得同时使用含义重叠的通用 `kind` 作为 canonical 语义字段。`assistant_text` 和 `final_response` 是 projection，不是 `semantic_kind` 枚举值。只对当前请求生效的静态或动态 system context 不得因为最终使用了 system/developer wire role 就自动成为 canonical item。

`ProjectionGroup(ordinal,size,content_form)` 的 `content_form` 只能为 `str|list`；它在明确 `message_group_id` 下记录真实消息，要求 `size>=1`；单成员在自身payload不能表达原 `str|list` 形态时同样用它保留（如一次纯工具调用的空数组正文），避免还原为空字符串；已有独立流式block不强制补成完整消息组。多成员的 ordinal 从0连续覆盖至size-1，整组 owner、Turn／execution、producer 和原消息来源一致。组末 anchor 可以是该真实消息的最后一个 assistant_output、reasoning 或 tool_call 等合法语义成员，不以“末项必须为 tool_call”限制普通 assistant 消息。分组仅为原消息协议还原，不是另一份展示／选择集合；消息级 usage、终止原因和 message identity 按唯一归属保存，不能复制到所有成员重复计量。

`ItemProjectionIdentity` 中确有用途的原消息、ModelCall、Provider block／part 来源、`ToolResultEvidence` 的调用／回执身份和确认状态、`ItemSourceManifest` 的修订与保护状态 MUST 按 typed schema 校验；Provider part 不成为通用历史、操作或阅读锚点。缺身份时不得按正文、时间、邻接、item_id 或扩展猜测。`extensions` 继续只接受 namespaced versioned envelope，核心归属、选择、配对、确认、恢复与安全决策不得读取自由扩展 value；需要新决策时先更新唯一 typed 核心合同。正常 reader 只处理当前格式；已支持来源的转换归原离线 owner，不增加 metadata 双读、Part 别名或自动修复。

`turn_scope=turn_root` 必须有非空 `turn_id`，且只能用于该 Turn 唯一的 `user_input` 或 `task_input` 根；有非空 `turn_id` 的普通 Turn item 必须使用 `turn_scope=turn_member`。反向地，任何非空 `turn_id` 都必须配合 `turn_root` 或 `turn_member`，不得出现 `turn_id != NULL` 且 `turn_scope=NULL`。`turn_scope=ambient` 或 `turn_scope=pending_next_turn` 必须 `turn_id=NULL`，不得进入普通 Turn member/root 集合；持久化的 pending runtime notice 必须是 `semantic_kind=runtime_notice` 且 `turn_scope=pending_next_turn`，request-only notice 不产生 CanonicalItemRecord。若 `turn_id`、`turn_scope`、`message_group_id` 均为 null，item 不属于任何 Turn，reader 不得从相邻 item、wire role 或 message group 推断归属；`message_group_id` 非空也不能改变 root/member/ambient 约束。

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

### Requirement: Execution、model call、retry/resume 和 final item identity 必须分层

系统 SHALL 将用户交互 `turn_id`、AgentLoop `execution_id`、Provider 请求 `model_call_id` 和 canonical output `item_id` 作为不同 identity，并通过显式的 `TurnExecutionLink(turn_id, execution_id)` 与 `ModelCallRecord(execution_id, model_call_id)` 关联。一次 execution 内的 Provider retry MUST 创建新的 `model_call_id` 和 attempt ordinal；已终止 execution 的重新执行或 `resume_turn` MUST 创建新的 `execution_id`，且只有 Turn.status 转移表允许时才可在没有新用户输入时继续原 Turn；`cancelled` Turn 不得恢复。任何 retry/resume 不得复用已经提交的 output `item_id`。

backend 进程重建后的同一非终态 checkpoint 续接不属于上述重新执行。唯一允许自动续接的范围是：原 Job、Turn 与 execution 尚无 terminal convergence；按固定检查点的执行 GraphBinding 和调度证明重建后，公开 checkpoint state 证明下一节点唯一为 `tools`；checkpoint 末尾完整 AI carrier 与已提交完整的 typed canonical projection group（成员 `status=completed` 且 tool-call 批次一致）、sealed assembly/request owner 逐字段属于同一 SessionThread、execution 和 model call；全部 pending tool invocation 均为原 owner 以稳定身份幂等恢复的 `send/read/wait`。`outcome=unknown` 或 `dispatch_state=dispatched` 本身不得作为完成证明。续接 MUST 使用原 checkpoint identity 与空的新输入，保留原 Job/Turn/admission/execution/model-call/tool-call identity，不重新注入用户 root、不重发原 Provider request；已提交 canonical tool result 沿既有 typed owner 去重，下一真实 Provider call 仍分配新 model-call identity。缺少任一证明、其它 pending 节点、未知外部副作用或已有 terminal/lost 收敛时不得自动续接，按原失败/`execution_lost` 与显式 resume 合同处理。

#### Scenario: 进程重建只续接可证明幂等的待完成工具

- **WHEN** backend 在已提交完整模型 carrier、尚未提交通信 tool result 的 pending tools checkpoint 后退出，重建时满足上述全部证明条件
- **THEN** 系统续接原非终态执行与工具调用，找回原 communication/observation/result，history 只有一个 typed tool result，不创建第二个 Job/Turn/root 或重发已完成的 Provider request；已终态执行及无法证明的 checkpoint 不适用此续接

#### Scenario: 待执行目标无法复用原工具身份

- **WHEN** 工具调用经过审批编辑、扩展目标参数无效，或重建时只有同名自定义扩展而没有原内置工具注册
- **THEN** 系统结算原执行且不自动调用该工具；原 Thread 可以继续接受新执行

`TurnRecord.final_item_id` MUST 只在 `turn_finalize` 与对应 canonical `assistant_output` item 的 terminal convergence 提交边界内写入。`Turn.status=completed` 时 `final_item_id` 必须非空，并指向同一 Turn 内 `status=completed` 的 `assistant_output` item；`completed_empty`、`open`、`active`、`interrupted`、`cancelled`、`failed` 和 `unknown` 时必须为空。Provider 空输出使用 `completed_empty`，不创建伪造 output item。`assistant_text` 和 `final_response` 是 projection；未完成 finalization 时，partial、failed、cancelled 或 unknown item 不得仅因其是最后一个 assistant item 就成为 final response。

`ExecutionRecord` 与 `ModelCallRecord` MUST 与 `TurnRecord`、`ContextRef` 同口径携带 `thread_id`，其 typed relation（`TurnExecutionLink`、`ModelCallRecord(execution_id, model_call_id)`）与相应 SQLite 表/索引 MUST 以 `(session_id, thread_id)` 为 owner 并可按其机械定位；API 响应、SSE、cursor 与 cache key MUST 暴露并校验实际 thread identity，MUST NOT 以裸 `session_id` 或 `checkpoint_ns` 反推 thread。同一 Session 的 main thread 与 child thread 的 execution/model-call identity space 相互独立。

#### Scenario: Provider retry 保留旧 item

- **WHEN** 一次 model call 因超时或 provider 错误重新请求
- **THEN** retry 使用新的 `model_call_id`、attempt ordinal 和 output item identity，旧 call 的已提交 item 保持不可变，并通过 retry relation 标记其结果状态

#### Scenario: final item 原子确定

- **WHEN** AgentLoop 明确完成 Turn 并选择最终 assistant output
- **THEN** `turn_finalize`、`final_item_id` 和该 canonical output item 在同一提交边界内可见；reader 不根据最后一条 assistant item 猜测 final response

#### Scenario: 中断没有 final item

- **WHEN** assistant output 在中断时只有 partial item，且没有成功的 Turn finalization
- **THEN** Turn 保留 partial/interrupted outcome，`final_item_id` 为空，历史 projection 不返回该 partial item 作为 `final_response`

#### Scenario: execution 与 model-call 记录按 (session_id, thread_id) 定位

- **WHEN** 同一 Session 的 main thread 与一个 child thread 各自产生 `ExecutionRecord`/`ModelCallRecord`，或调用方只提供裸 `session_id`/`checkpoint_ns` 要求解析某条 execution/model-call
- **THEN** 每条记录 MUST 携带并按 `(session_id, thread_id)` 归属可机械定位，两个 thread 的 execution/model-call identity space 不重叠；仅给 `session_id` 或 `checkpoint_ns` 时 resolver 显式失败，MUST NOT 回退到 session 级或把 `checkpoint_ns` 升级为 thread identity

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

### Requirement: Item 写入与 SQLite 索引具有可恢复提交边界

本要求中的 `storage_commits` 合同固定为：`commit_kind` 只能是 `acceptance`、`assembly_sealed`、`item_convergence` 或 `terminal_convergence`，另有正交的 `commit_mode`=`item_bearing|metadata_only`。一个逻辑 SQLite 事务只能对应一条 storage commit，item-bearing commit 可以覆盖多个 JSONL item；`acceptance` 必须为 item-bearing，`assembly_sealed` 必须为 metadata-only，`item_convergence` 必须为 item-bearing，`terminal_convergence` 可为 item-bearing 或 metadata-only。同一 terminal outcome 不能同时写 item-bearing 和 metadata-only 两条 commit；同一 `(session_id, thread_id, commit_kind, subject_id, idempotency_key)` 重放时 payload、outcome、mode、record count 或 offset span 不同必须报幂等冲突。

系统 SHALL 将存储提交区分为 sealed-before-dispatch 与 terminal convergence 两个阶段，并在 SQLite `storage_commits` 中记录 `commit_id`、`commit_kind`、subject identity、idempotency key、`jsonl_start_offset`、`jsonl_end_offset`、`jsonl_record_count` 和 outcome。`database_meta.committed_jsonl_offset` 是每个 SessionThread rollout 的单一权威 committed boundary；`storage_commits.jsonl_end_offset` 是同一边界的不可脱离副本，不是 reader 可择一使用的第二权威。每条已提交 commit 必须满足 `jsonl_start_offset` 等于该事务开始时的 database meta offset、`jsonl_end_offset >= jsonl_start_offset`，且事务成功后 `database_meta.committed_jsonl_offset == jsonl_end_offset`；下一条 commit 的 before 必须等于上一条已提交 commit 的 after。插入 storage commit、更新 database meta offset、item index/view/checkpoint/control outcome 必须在同一个 SQLite 事务内完成；item-bearing commit 之前必须完成 JSONL durability barrier。provider 空输出、失败和 execution lost 等没有 JSONL item 的 terminal convergence MUST 使用 metadata-only/control commit 原子记录 assembly、execution/model-call outcome 和 Turn 状态，metadata-only 的 before/after offset 相等且 record count 为零。启动恢复必须同时校验 database meta、storage commit chain、JSONL 文件大小和 item index；缺失、等值不成立、回退、越界或链断裂时必须停止并报告 commit-boundary conflict，不得由 reader 自行选择一个 offset 继续。

#### Scenario: JSONL 已追加但 SQLite 事务失败

- **WHEN** 进程在 JSONL durability barrier 之后、SQLite 提交之前退出
- **THEN** 重启恢复不会把该 item 返回给 active view，且能够根据提交边界继续追加或明确报告未收敛尾部

#### Scenario: provider 空输出的 terminal metadata-only convergence

- **WHEN** provider 请求已经完成但没有产生可持久化 canonical output item
- **THEN** 系统以 `commit_kind=terminal_convergence`、`commit_mode=metadata_only` 提交不推进 JSONL offset 的 terminal convergence，原子保存 `assembly/model_call=completed_empty`、`Turn.status=completed_empty` 和空的 `final_item_id`，恢复不会伪造 output item

#### Scenario: sealed 与 terminal convergence 分离

- **WHEN** assembly 已完成 sealed-before-dispatch 提交，随后 provider 失败、中断或执行丢失
- **THEN** 系统保留不可变 sealed plan，再以独立的 `terminal_convergence`/`metadata_only` 提交 assembly、execution/model-call 和 Turn outcome；重复提交相同 subject/idempotency key 不创建第二条终态或第二个 item

#### Scenario: 提交幂等冲突

- **WHEN** 相同 storage commit idempotency key 被重试但 payload、outcome 或 JSONL offset span 不一致
- **THEN** 系统返回明确的 commit idempotency conflict，不覆盖原 commit，不推进 committed offset，也不改变 Turn finalization

#### Scenario: SQLite 索引指向错误正文

- **WHEN** item offset、长度或 content hash 与 JSONL 正文不匹配
- **THEN** reader 返回可诊断的 rollout/index 不一致错误，不用空 payload 或旧 message projection 静默替代

### Requirement: Draft 和终态 item 的生命周期必须区分

系统 SHALL 在内存中维护流式 item draft；只有收到语义完成边界，或中断、Provider failure、execution lost 等终态事实已经确定时，才允许将 draft finalization 为不可变 canonical item。未完成 draft 不得在 checkpoint 恢复为已完成的 assistant message；partial、failed 或 `status=unknown` 必须显式记录其状态和完成原因。`tool_outcome=unknown` 仅是某些已提交 tool_result payload 的独立 outcome marker，不是额外的 item status 名称。

#### Scenario: 用户中断文本生成

- **WHEN** assistant_output 只生成了一部分后用户发起中断
- **THEN** 系统可以提交一个标记为 partial/user_interrupt 的终态 item，但不得把它标记为正常 completed 或 Turn final response

#### Scenario: 进程崩溃丢失内存 draft

- **WHEN** 进程在 item draft 尚未 finalization 时崩溃
- **THEN** 恢复结果不得凭空生成该 draft 的 canonical item，并返回可识别的未完成执行状态

### Requirement: Middleware 通过结构化 contribution 参与上下文组装

middleware MUST NOT 原地修改既有 canonical item，也不得把对 `ModelRequest.messages`、`system_message` 或 `tools` 的修改作为 canonical history 写回。middleware 只能返回一种或多种结构化结果：请求级 prompt/context overlay、ToolSet及其assembly policy snapshot、context view transform，或需要持久化的 canonical item append intent。Gateway federation operation policy不属于middleware contribution。只有最后的 LangChain/Provider adapter 可以将这些结果编译为目标请求对象。

#### Scenario: 临时 system prompt 注入

- **WHEN** workspace instructions、skill 或运行时身份只对本次 model call 生效
- **THEN** middleware 返回带来源、版本、顺序和 hash 的 prompt contribution，ContextRequestPlan 使用它生成 system/developer input，但不会生成普通历史 message 或修改既有 canonical item

#### Scenario: 持久化提醒注入

- **WHEN** 中断提醒、compaction summary 或其它事实必须进入后续上下文
- **THEN** middleware 返回 append intent，由 writer 追加新的 canonical item 并由 active view 选择它，不能覆盖旧 item 或旧 prompt contribution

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

### Requirement: 实时 item 和上下文贡献必须保留可扩展 provenance

系统 SHALL 在内存中的 ItemDraft、ContextContribution 和 ContextRequestPlan 上记录稳定的 provenance metadata，区分真正产生 payload 的单一 `producer_ref` 与影响请求或转换上下文的关系边。`producer_ref` 至少包括 source identity、`invocation_id`（如适用）和 source version/hash；每条 `provenance_edge` 至少包括关系类型、父 item/contribution/assembly 引用、产生顺序和 visibility/protection 状态，并以 `(relation, source_ref, target_ref, edge_idempotency_key)` 唯一。一个 canonical item 不得拥有多个 payload producer；多来源影响必须使用独立 edge。item 终态提交后，SQLite/rollout MUST 保留足以定位来源和详情的稳定引用、hash 和必要摘要；完整内部对象可以按 retention policy 留在受保护的日志或 body reference 中。middleware_id 只能作为 source identity 的组成部分，不能单独表示 item 的 producer，也不能替代 `influenced_by` 或 `transformed_by` 关系。

#### Scenario: 实时 block 追踪 middleware 来源

- **WHEN** 一个实时 assistant block 由 provider 产生，但请求曾被某个 middleware 影响或上下文被其变换
- **THEN** 内存中的 draft 和 message-stream snapshot 可以通过 item/contribution identity 区分 provider producer 与 middleware influence/transform relation，且不依赖前端重新解析 raw chunk

#### Scenario: canonical item 提交后的来源查询

- **WHEN** assistant_output、tool call 或持久化 runtime_notice item 已经提交
- **THEN** 后续历史/扩展读取可以通过稳定 item/source/assembly reference 找到 producer、影响关系和受保护详情的可用性，不要求把完整 middleware 内部状态暴露给默认历史响应

### Requirement: Context contribution 和 plan selection 顺序必须可恢复

被 `selection` 绑定且 `included=true` 的每个 `ContextContribution` MUST 在对应 `assembly_id` scope 内取得独立、稳定、不可重写的 `contribution_ordinal`；unsealed plan 中仅登记为 registry 的 contribution 和 `included=false` optional omission 不带该 binding。`ContextContribution` 本体 SHALL 显式声明 `selection_role=direct|backing_only`、`replacement_policy=immutable|replaceable` 和 typed `source_binding?`；source-backed contribution还须携带由source owner声明的typed`root_placement=root_eligible|tail_only`，非source contribution不得伪造资格。selection role决定是否可独立候选，replacement policy只允许同 owner/slot/revision CAS 更新未封存 registry，source binding承载alias/overlay ref、role、epoch并与selection manifest校验。`selection_only`、`replaceable_source`、`source_ref`、`overlay_ref`、`overlay_role`、`overlay_id`、`source_overlay_epoch` 不能作为自由metadata key影响行为，根指令资格也不得放在extensions。owner-thread registry SHALL 在既有类型 `ContextContribution` 上独占分配/恢复 typed `source_ordinal` 字段（非负、持久、不重用），本 change 不引入 `RegisteredContribution` 这一独立返回类型；ledger/composer/plan builder 不得从 contribution 扩展、事件顺序或内存计数补造它。`source_ordinal` 由 registry 独占维护，不等于 assembly-bound `contribution_ordinal` 或 sealed selection 的 `plan_ordinal`，也不进入 sealed identity。`ContextRequestPlan.selection` MUST 是 Saver 冻结的有序列表，每个 canonical/request-only/overlay/tool-set source ref 取得唯一 `plan_ordinal`，并记录 `selection_kind`、source overlay/base/delta role、visibility/protection/availability、omission/loss 及可得 source identity；只有 `included=true` 才强制 source revision、逻辑 content length 和恰一个 source hash token。request-only included entry 才强制 sealed detail_ref，tool_set entry 使用独立 ToolSetRef manifest，canonical entry 不带 detail_ref。`assembly_id` 是该次 plan/selection 的唯一持久范围。`ContextAssemblySnapshot`/SQLite 冻结 selection 必须持久化这些字段及 content hash；omitted entry 的 detail、正文 hash/length 和 contribution ordinal 可以 null/未分配，已知 typed source identity 必须一致。重启后按 ordinal 恢复，不能按 `created_at`、`contribution_id`、物理邻接或 projector 本地规则猜顺序。LangChain、native Provider 和 Web history 必须消费同一 selection；同epoch新增source一律独立user-role item，仅首次assembly或实际compaction/rewind/Provider ToolSet hard rebase/fork目标首次assembly的新root可合并`root_eligible`有效完整状态，`tail_only`始终独立user-role，旧sealed bytes与lineage不改写；Anthropic中途system仅保留TODO。ToolSetRef只能进入Provider tools/tool-config，二者都不得被projector无条件prepend到canonical messages。optional omitted entry只保留omission/loss metadata并跳过正文/工具定义，required omission必须拒绝seal/dispatch。顺序或ordinal不一致必须返回plan-order-integrity error。

该要求的最小结构合同固定如下，字段不得仅由实现内部对象隐含：

```text
ContextRef
├── session_id, ref_type=canonical_item
│   ├── ref_id=item_id, item_sequence, semantic_kind, payload_kind, status
│   ├── source_revision
│   ├── content_length       # payload canonical bytes；不是 JSONL line length
│   └── content_hash
└── ref_type=request_only
    ├── session_id, ref_id=稳定逻辑 alias(普通 request-only 通常为 contribution_id，亦可为 producer 声明 source alias) / overlay alias, plan_id
    ├── source_ref/detail_ref? # draft detail_ref NULL/deferred
    ├── source_revision?, content_length? # required only for included selection
    ├── content_hash? # included=true exactly one; draft/omitted optional at most one
    └── protection, availability

ContextContribution
├── contribution_id, contribution_kind, request_only=true, body/detail_ref
├── selection_role=direct|backing_only, replacement_policy=immutable|replaceable
├── source_binding?={source_ref?,overlay_ref?,overlay_id?,overlay_role,source_overlay_epoch?}
├── source_revision, content_length
├── content_hash? # exactly one
├── protection, visibility
├── extensions                 # namespaced/versioned；不得参与核心决策
└── ordinal_binding?={assembly_id, contribution_ordinal} # 仅在 sealed assembly selection 中存在

source_ordinal              # ContextContribution 的既有 typed 字段，只由 owner-thread registry 分配/恢复；不引入 `RegisteredContribution` 独立类型

ToolSetRef
├── ref_type=tool_set        # ToolSetRef discriminator；不属于 ContextRef.ref_type
├── ref_id=tool_set_snapshot_id
├── plan_id, assembly_id?    # plan registry required; assembly only after seal
├── source_revision
├── tool_set_schema, tool_set_schema_version
├── tool_policy_version
├── content_length           # tool manifest 的 JCS UTF-8 bytes
├── content_hash? # exactly one
├── protection=public|redacted|protected
└── availability=available|unavailable|forbidden|expired

ContextSelectionEntry
├── assembly_id, plan_ordinal, ref={ref_type, ref_id}, selection_kind
├── included, omission_reason?, loss[]
├── visibility, protection, availability
├── source_revision?          # required iff included=true; known iff manifest agrees
├── content_length?           # logical body length; required iff included=true
├── content_hash? # included=true exactly one; included=false optional at most one
├── detail_ref?               # required iff included=true and request-only
├── contribution_id?          # required iff included=true and contribution-backed; forbidden canonical/tool_set
├── contribution_ordinal?     # required iff included=true and contribution-backed
├── base_delta_role=none|base|delta
└── source_overlay_epoch?

ContextRequestPlan
├── plan_id
├── plan_state=unsealed|sealed
├── assembly_id?             # NULL before successful Saver seal
├── history_view_revision, source_overlay_epoch
├── refs[], tool_set_refs[], contributions[] # registries; not ordering authorities
└── selection[]              # empty before seal; sole ordered selection

ContextAssemblySnapshot
├── plan_id, assembly_id      # both retained; distinct scopes
├── sealed_plan
├── selection[]               # exact immutable copy of plan.selection
├── ref_manifest[], tool_set_manifest[], contribution_manifest[]
└── plan_hash, request_hash, loss
```

本 requirement 不再登记 `selection_kind` 与 `ref_type` 兼容矩阵，唯一权威登记见本 spec 的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」；矩阵外组合仍返回 `plan-order-integrity`。

`ContextRef.ref_id` 仍是 canonical `item_id` 或 request-only 的稳定逻辑 alias：普通 request-only ref 的 `ref_id` 通常等于 `contribution_id`，亦可为 producer 声明的 source alias（`source_ref` 元数据入口：registry 以 `contribution_id == ref_id` 为首选匹配，`source_ref` 为具名来源回退），overlay ref 的 `ref_id` 为其 overlay/source alias 并按 role/epoch 匹配；`ref_id` 不是另立的判别字段，不得用它替代 `ref_type`；普通 included request-only 若非 contribution-backed，只通过同 assembly 的 `detail_ref` 与 source manifest 定位正文/detail及其 source revision、length/hash，不要求 contribution identity；included 且 contribution-backed 的 request-only/overlay 才必须用非空 `contribution_id` + `contribution_ordinal` 唯一定位 `contribution_manifest` 的正文/detail、source revision、length/hash 与 ordinal，且 overlay 按矩阵必须 contribution-backed。canonical/tool_set 严禁 contribution_id/ordinal。缺失、重复或 selection kind 与 union tag 不匹配统一返回 `plan-order-integrity`；source/hash mismatch 返回 `source-mismatch`，request-only detail/contribution 不可用返回 `detail-unavailable`；required source 的 omission 直接拒绝 seal/dispatch。

`ref_type` 是本 change 在 plan、snapshot、SQLite assembly ref 和 projector 输入中的唯一序列化判别字段，闭合集合只有 `canonical_item | request_only`；不得持久化 `ref_kind` 或 `request_only` boolean 作为 ContextRef/selection discriminator，也不得把 `item_id`/`contribution_id`/overlay alias 当作第二个判别字段。统一身份字段是 `ref_id`：canonical ref 的 `ref_id` 必须等于 immutable item 的 `item_id`，普通 request-only ref 的 `ref_id` 是通常等于其 `contribution_id`、亦可为 producer 声明 source alias 的稳定逻辑 alias，overlay ref 的 `ref_id` 是其 overlay/source alias。ContextRef显式带`session_id`和`thread_id`；canonical ref的scope是`(session_id, thread_id, item_id)`，request-only draft ref的scope是`(session_id, thread_id, plan_id, ref_id)`。ContextRef不承担assembly binding：draft中`assembly_id`不存在/必须为NULL，只有sealed`ContextSelectionEntry.assembly_id`、`ref_manifest`和detail manifest才建立`(session_id, thread_id, assembly_id)`scope。request-only ref的`detail_ref`在draft中必须为NULL或仅表示待seal的source detail；Saver seal时才解析/物化为`{session_id, thread_id, assembly_id, detail_id}`，并逐字段写入selection/manifest。optional omission的selection ref仍必须保留tag/id，但可作为未解析完整manifest的typed identity stub；其source revision、length、hash、detail_ref可为空，已知值必须与manifest一致，且不得被restore/projector当作可读正文。旧模型若仍使用`ref_kind`/boolean，只能由legacy ingress adapter在边界处归一化，后续composer、storage、snapshot和projector不得继续消费别名。canonical ref必须且只能解析到同一owner thread已提交`item_catalog` item，但该完整解析要求只适用于`included=true`；optional`included=false`的canonical tag/id stub不声称item已可读。request-only ref在unsealed阶段只能解析到同一`(session_id, thread_id, plan_id)`registry；只有`included=true`的sealed entry才解析到该assembly的contribution/detail manifest，并由显式`contribution_id`定位contribution，`included=false` typed identity stub不解析assembly detail/contribution；同一scope内不能以另一类型重复注册。

工具集合使用独立的 `ToolSetRef`，不扩展 `ContextRef.ref_type`：`ContextRef` 的闭合集合仍只有 `canonical_item | request_only`，而 selection 的 `ref` 是一个 tagged union，可为一个 `ContextRef` 或一个 `ToolSetRef`。`ToolSetRef.ref_type=tool_set`仅在`selection_kind=tool_set`时合法，`ref_id`必须解析为同一`(session_id, thread_id, plan_id)`registry中的target-local`tool_set_snapshot_id`；unsealed registry的`assembly_id=NULL`，seal后的selection binding必须带当前`assembly_id`。ToolSetRef/ToolSetSnapshot manifest 必须保存非空 `source_revision`、`tool_set_schema`、`tool_set_schema_version`、`tool_policy_version`、逻辑 `content_length`、恰好一个 `content_hash`、`protection` 和 `availability`；hash/length 覆盖 `{ "tool_set_schema":"tool-set-ref", "tool_set_schema_version":"v1", "tools":<按稳定 tool_id 排序的 schema/config entries>, "tool_policy":<规范 policy>, "tool_policy_version":"v1" }` 的 RFC 8785 JCS UTF-8 bytes，统一使用 `sha256:jcs:v1` content_hash；敏感正文及其内部 hash 只向获准的 reader 提供，默认 history/API 投影脱敏，不生成替代 digest。每个 included tool-set selection entry 必须逐字段等于 `tool_set_manifest[]`，`base_delta_role=none`、不绑定 `contribution_ordinal`，但与其它 entry 共用 assembly 内唯一的 `plan_ordinal`；optional omitted tool-set entry 只保留 `ref_type=tool_set`/`ref_id`、plan ordinal、omission/loss、availability 和可得 identity，manifest 正文字段、detail_ref 与 contribution ordinal 可以为 null/未分配，已知 metadata 必须与 registry 一致且不投影 tools。缺失、重复、类型/selection_kind 不匹配或 manifest 不一致返回 `plan-order-integrity`，source/hash/length/schema/policy version 不一致返回 `source-mismatch`，不可用/无权限返回 `detail-unavailable`。ToolSetRef 只投影到 Provider 的 tools/tool-config；history 仅消费受 visibility 策略允许的 selection metadata/摘要，不生成 canonical message、Turn item 或 request-only 正文。

`ContextSelectionEntry.contribution_id` 是 request-only/overlay contribution 到 `contribution_manifest` 的唯一显式映射：included且contribution-backed时必须非空，且只能解析同一`(session_id, thread_id, plan_id)`registry的一个`contribution_id`；该manifest必须进一步提供正文或最终`detail_ref`、source revision、logical content length、hash token与assembly-bound`contribution_ordinal`。该 entry 的 `contribution_id` 是 manifest 读取的唯一显式键（included 普通 request-only 上 `ref_id` 与之同值属兼容事实）；restore、LangChain/native Provider/Web history必须按selection entry的`contribution_id`读取对应manifest/body，再校验entry与manifest，不得以detail_ref、hash或ordinal反推contribution，也不得把overlay alias当成contribution_id。canonical_history与tool_set entry（包括omitted）的`contribution_id`、`contribution_ordinal`、`detail_ref`必须为NULL；只有omitted request-only/overlay entry可保留已有`contribution_id`，且必须与同一manifest一致，不得新分配contribution_id/ordinal或触发正文/detail读取，没有既有映射则为NULL。

`ContextContribution` 固有就是 request-only contribution：其持久化字段 `request_only` 必须存在且恒为 `true`，只作为 contribution manifest 的不变量，不能用来判别 ContextRef union；缺失或为 `false` 必须拒绝。`ContextRef` 和 selection 仍禁止该 boolean，必须使用 `ref_type=request_only`。`ContextContribution.contribution_kind` 的闭合集合只有 `prompt | overlay_base | overlay_delta | notice`，不存在合法的 `tool_set` contribution。Provider tool definitions 只能通过同一 plan/assembly 的 ToolSetSnapshot/ToolSetRef manifest 绑定；`ContextContribution`、request-only body、`contribution_ordinal` 和普通 ContextRef 都不得代表 tool definitions。遇到 `contribution_kind=tool_set` 必须返回 `contribution-kind-unsupported`，不得转换为 ContextContribution、ToolSetRef 或 Provider tools；未发布旧迁移已退出支持，不保留旧 reader、report／quarantine 或输入例外。

`ContextRequestPlan` 的生命周期和 identity 也属于本结构合同：`create_context_plan`先在owner-thread namespace中创建唯一`plan_id`，状态为`unsealed`；未seal的plan可以登记`refs[]`、`tool_set_refs[]`/`contributions[]`，但必须保持`assembly_id=NULL`、`selection=[]`，因此不产生`ContextSelectionEntry`、`plan_ordinal`或可dispatch的assembly。draft 的规范清单是 `refs[]` 的持久化来源，创建、修订及冷读按包含来源 Thread 的 ContextRef 身份校验唯一性；初始清单与当前草稿相同时可共用同一正文，修订后仍须保留并校验最初的创建输入；canonical ref可被多个plan查询复用，但request-only ref不得跨plan复用。draft ContextRef不解析assembly/detail physical path，新增detail只留在内存ledger或source typed ref。Saver只有在seal preflight通过ContextRef/ToolSetRef/contribution registry manifest的source、length、hash、visibility/protection和顺序校验后，才在同一提交边界分配thread-local`assembly_id`，生成selection/`plan_ordinal`与assembly-bound`contribution_ordinal`，将required request-only body写入detail store，并保存最终detail_ref与`ContextAssemblySnapshot`。seal失败不得留下可用assembly、selection或detail binding；原plan仍为`unsealed`，可以修正后重试。`(session_id, thread_id, plan_creation_idempotency_key)`负责plan创建幂等，`(session_id, thread_id, plan_id, seal_idempotency_key)`负责seal幂等；相同preimage返回原identity，不同preimage分别返回`plan-idempotency-conflict`或`assembly-idempotency-conflict`，不得把`plan_id`当成`assembly_id`。跨 owner fork 保留历史plan/ref/detail local ID和原封存scope，由目标本地snapshot binding核验；新目标请求创建当前owner的plan/assembly，不重算历史hash。成功后plan与snapshot保留两个identity，逐字段不可变且一对一；新的selection必须创建新的plan/assembly。未选择任何source的plan只有在已分配assembly后才允许以空`selection` seal，空selection仍属于该assembly scope。

`ContextRef.content_length` 的来源按 selection union 分流：`ref_type=canonical_item` 的 `canonical_history` 只能来自已提交 `item_catalog.payload_length`；`ref_type=request_only` 的 request-only/overlay selection 必须来自同一 assembly 的 sealed detail/contribution source manifest；`ToolSetRef.ref_type=tool_set` 的 tool_set selection 必须来自同一 plan/assembly 的 ToolSetSnapshot manifest。三者都不能从 JSONL line offset/length、wire message 长度或当前文件猜测或替代。`ContextRequestPlan.refs[]`、`.tool_set_refs[]`/`.contributions[]`只是source registries，`selection[]`是唯一的顺序、inclusion和loss authority；selection entry只能在对应`(session_id, thread_id, assembly_id)`scope中存在。每个entry必须恰好解析到一个tagged-union source ref：非`tool_set` selection解析到一个`ContextRef`，`selection_kind=tool_set`解析到一个`ToolSetRef`，且同一ref/contribution/tool-set snapshot不得在一个assembly重复选择。所有entry的`ref_type`、`ref_id`、visibility、protection、availability、base/delta role和`source_overlay_epoch`必须逐字段等于对应registry/manifest；只有`included=true`时才强制`source_revision`、逻辑`content_length`和恰一个`content_hash`，且request-only才强制非空、同assembly的`detail_ref`，contribution-backed entry才强制`contribution_ordinal`。`included=false`仅允许optional omission，仍保留tagged source ref、`plan_ordinal`、`omission_reason`、`loss`、`availability`和可得source identity；source revision、length、hash token、detail_ref、contribution_ordinal可以为null/未分配，已知metadata必须逐字段等于manifest。缺项、重复、union类型/selection_kind不匹配或任意顺序/绑定不一致返回`plan-order-integrity`，canonical或tool-set source不一致返回`source-mismatch`，request-only detail不可用或不一致返回`detail-unavailable`。`selection_kind=tool_set`不得引用`item_catalog`、普通`ContextContribution`正文或ContextRef，ToolSetRef正文只来自tool schema/config manifest及其hash。`ContextAssemblySnapshot`持有seal时selection的不可变副本以及`ref_manifest[]`/`tool_set_manifest[]`；冻结 selection必须以`UNIQUE(session_id, thread_id, assembly_id, plan_ordinal)`、`UNIQUE(session_id, thread_id, assembly_id, ref_type, ref_id)`、`UNIQUE(session_id, thread_id, assembly_id, contribution_id)`和`UNIQUE(session_id, thread_id, assembly_id, contribution_ordinal)`保护一致性，omitted entry不分配detail/contribution ordinal。plan registry还必须以`UNIQUE(session_id, thread_id, plan_id, tool_set_snapshot_id)`防止ToolSetRef重复。`contribution_ordinal`是assembly binding，不是contribution跨assembly的全局属性；同一contribution在不同assembly重新绑定时取得新的ordinal，但同一sealed assembly内不可重写。三种projector和history只能消费该selection副本，不得重新从registry排序或prepend；omitted canonical/request-only/tool_set entry只保留metadata/loss，分别跳过正文、detail和工具定义，不从当前source回退或生成空值。

`ContextContribution.content_hash` 的正文 preimage 固定为 `{ "contribution_kind": <contribution_kind>, "body": <typed body> }` 的 `sha256:jcs:v1` RFC 8785 JCS bytes；draft body 可来自内存 inline typed value 或 typed source ref，sealed manifest 必须从已解析的 body/detail_ref 复核。preimage 不含 identity、ordinal、assembly、时间或 wire role。included ref/selection 统一使用内部 content_hash；删除 redacted_stable_digest、thread HMAC 与相关密钥生命周期。sensitive/protection 只控制访问和外部投影，默认 history/API 隐藏敏感正文及内部 hash，不生成替代 token；canonical ref 继续使用 immutable item content_hash。

#### Scenario: 自由 metadata 不得改变 contribution 决策

- **WHEN** 两份 contribution 的 typed selection/replacement/source binding 完全相同，仅一个合法 namespaced `extensions` envelope 的 `value` 中包含 `selection_only`、`replaceable_source`、`source_ordinal` 或 overlay alias 等旧控制 key
- **THEN** registry、ledger、seal 和三个 projector 得到相同的注册/选择/替换/顺序结果；顶层旧 `metadata` 控制字段直接 schema error，不能被当作兼容输入

#### Scenario: registry ordinal 在重启和替换后保持单一权威

- **WHEN** 同一 owner thread 登记多个 source，合法 replace 一个未封存 source slot，随后重启并在另一 assembly 选择它们
- **THEN** registry 唯一分配并恢复 `ContextContribution.source_ordinal`，replace 保留 slot 序号；ledger不再分配 fallback，sealed `plan_ordinal`/`contribution_ordinal` 仍分别由 selection/assembly 冻结，不读取扩展或对象遍历顺序

#### Scenario: 统一 selection 被三个读取面复用

- **WHEN** Saver 为同一 active view 生成 LangChain restore、native Provider request 和 Web history projection
- **THEN** 三者读取相同的 `selection[{plan_ordinal, ref}]`；`ContextRef` 负责 canonical/request-only/overlay source，`ToolSetRef` 负责 `selection_kind=tool_set`，并按相同的 `contribution_ordinal` 应用 request-only 与 base→delta overlay。LangChain/native Provider 只能把 ToolSetRef 编码到 tools/tool-config，history 只能保留受策略控制的 ToolSetRef metadata；只能在 wire 编码阶段合并角色，不得改变 selection 或把工具定义变成 message

#### Scenario: 重启后正文与 ordinal 一致

- **WHEN** 进程在 assembly seal 后重启，或 `included=true` source file 被覆盖、删除或替换
- **THEN** Saver 依据已提交 ref、source revision、length 和 content hash 恢复原正文与 ordinal；缺失/覆盖/错误 source 返回 `source-mismatch` 或 `detail-unavailable`，不发送错误正文，不静默 loss
- **AND** `included=false` 的 optional omission 只恢复 tagged ref、plan ordinal、omission/loss/availability 和可得 identity metadata，不尝试恢复正文或 ordinal，也不把 omission 当作 source mismatch

#### Scenario: contribution-backed request-only ref 唯一定位正文

- **WHEN** 一个 sealed plan 同时包含多个 request-only/overlay contribution，且每个 included selection entry 的 `ref_id` 是其稳定逻辑 alias（普通 request-only 通常等于 `contribution_id`，overlay 为 overlay alias）
- **THEN** 每个 entry 通过非空 `contribution_id` 唯一解析到同一 `(session_id, thread_id, plan_id)` 的 `contribution_manifest`，再由该 manifest 定位正文或最终 `detail_ref`、source revision、逻辑 length、hash token 与 `contribution_ordinal`
- **AND** restore、LangChain/native Provider 和 Web history 按 `plan_ordinal` 读取同一 entry/manifest mapping；缺失、重复、ref/contribution 不一致或 ordinal/body/hash 不匹配返回 `plan-order-integrity`、`source-mismatch` 或 `detail-unavailable`，不得按 `ContextRef.ref_id`、detail_ref、hash 或 ordinal 猜测另一条 contribution
- **AND** canonical_history/tool_set entry（包括 omitted）的 `contribution_id`、`contribution_ordinal`、`detail_ref` 必须为空；只有 omitted request-only/overlay entry 即使保留已有 `contribution_id` 也只校验同一 manifest identity，不新分配 contribution_id/ordinal，不读取正文/detail；没有既有映射则为 NULL

### Requirement: selection_kind 与 ref_type 必须使用唯一兼容矩阵

系统 SHALL 在任何 source lookup、detail 解析或 projector/restore 之前按下表校验 `ContextSelectionEntry.selection_kind` 与 tagged-union `ref`；`included=true` 和 `included=false` 都必须满足同一行的 tag/type 关系。矩阵外组合必须返回 `plan-order-integrity`，不得根据 payload、wire role、`ref_id` 或当前 registry 猜测另一种生命周期：

| `selection_kind` | 唯一合法 ref | `included=true` 合同 | `included=false` optional 合同及读取行为 |
|---|---|---|---|
| `canonical_history` | `ContextRef.ref_type=canonical_item` | 只能解析同一owner thread的`item_catalog` item；source revision、logical content length、恰一个 hash token 必填；`contribution_id`、`contribution_ordinal`、`detail_ref`、`source_overlay_epoch` 为 NULL，`base_delta_role=none` | 仍保留 `canonical_item` tag/id、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 item identity；正文不解析、不生成 canonical message |
| `request_only` | `ContextRef.ref_type=request_only` | `detail_ref` 必须解析到同 assembly 的 sealed detail；若 contribution-backed，非空 `contribution_id`/`contribution_ordinal` 必须唯一指向同一 plan 的 contribution manifest；`base_delta_role=none`、`source_overlay_epoch` 为 NULL | 仍保留 `request_only` tag/id、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 identity；detail、正文完整性字段及 contribution binding 可 NULL/未分配，不回退当前 middleware/source |
| `overlay_base` | `ContextRef.ref_type=request_only` | 必须 contribution-backed；`contribution_id`、`contribution_ordinal`、detail、source revision、logical length、恰一个 hash token、`base_delta_role=base`、`source_overlay_epoch` 必填，并绑定完整 base | 保留 request-only tag/id、`plan_ordinal`、`base_delta_role=base` 及可得 epoch/identity；不应用 base、不以当前 source 替代 |
| `overlay_delta` | `ContextRef.ref_type=request_only` | 必须 contribution-backed；`contribution_id`、`contribution_ordinal`、detail、source revision/length/hash、`base_delta_role=delta`、`source_overlay_epoch` 必填，并校验 `from_revision`/`to_revision`/diff algorithm/version/`diff_hash` chain | 保留 request-only tag/id、`plan_ordinal`、`base_delta_role=delta` 及可得 epoch/identity；不应用 delta、不重建 overlay |
| `tool_set` | `ToolSetRef.ref_type=tool_set` | 只能解析同一 plan/assembly 的 ToolSetSnapshot manifest；manifest source/length/hash/schema/policy 字段必填；`base_delta_role=none`，`contribution_id`、`contribution_ordinal`、`detail_ref`、`source_overlay_epoch` 为 NULL | 仍保留 `tool_set` tag/id、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 identity；history/restore 不生成工具定义，Provider 不投影该 tool set、不回退 registry 或空 tools |

`ContextRef.ref_id` 的既定身份不因该矩阵改变：canonical 使用 `item_id`，普通 request-only 使用通常等于其 `contribution_id`、亦可为 producer 声明 source alias 的稳定逻辑 alias，overlay 使用 overlay alias；普通 included request-only 若非 contribution-backed，只通过同 assembly 的 `detail_ref`/source manifest 解析；included 且 contribution-backed 的 request-only/overlay 才必须通过显式非空 `contribution_id` + `contribution_ordinal` 定位 contribution 正文、detail、source revision、length、hash 和 ordinal，overlay 本身必须 contribution-backed，不得以 detail_ref、hash 或 ordinal 反推 contribution，也不得把 overlay alias 当成 contribution_id。所有 omitted entry 必须保留其行规定的 tag/type，即使 source 不可解析也不能改派为另一种 ref；required source 的 omission/detail failure 仍必须拒绝 seal/dispatch。projector、restore 和 history 对 omitted entry 只保留 omission/loss metadata，分别跳过 canonical 正文、request-only detail/body、overlay 应用和 tool definition。

#### Scenario: selection union mismatch 在 source lookup 前失败

- **WHEN** `canonical_history` 携带 `ref_type=request_only`、`request_only|overlay_base|overlay_delta` 携带 `ref_type=canonical_item`，或 `tool_set` 携带非 `ToolSetRef.ref_type=tool_set`
- **THEN** Saver 在读取 item catalog、contribution/detail 或 ToolSetSnapshot 之前返回 `plan-order-integrity`；不创建可 dispatch 的 projection，不用另一种 ref 类型修复 selection

#### Scenario: omitted entry 保留 tag/type 但不解析 source

- **WHEN** optional source 形成 `included=false` selection entry
- **THEN** entry 仍满足上述 selection_kind/ref_type 矩阵并保留 `assembly_id`、`plan_ordinal`、`omission_reason`、`loss`、`availability` 及可得 identity；omitted canonical_history/tool_set 的 `contribution_id`、`contribution_ordinal`、`detail_ref` 必须为 NULL；omitted request-only/overlay 可保留已有且与同一 manifest 一致的 `contribution_id`，但不得新分配 contribution_id/ordinal 或读取正文/detail，没有既有映射则为 NULL；其它正文 length/hash、detail_ref、contribution_ordinal 可不分配
- **AND** LangChain/native Provider/Web history 与 restore 只报告 omission/loss 并跳过相应正文/工具定义，不从当前 source、registry 或空值回退

### Requirement: 每次 Provider 请求必须形成可审计的 ContextAssemblySnapshot

系统 SHALL 为每次 model call 形成在 dispatch 前 sealed 的 `ContextAssemblySnapshot`，记录 `plan_id`、`assembly_id`、`turn_id`、`execution_id`、`model_call_id`、active context view、按逻辑顺序排列的 canonical/request-only `ContextRef` 与 `ToolSetRef` references、应用的 contribution references/order、每个引用的 included/omission reason、tool set manifest、目标 provider/model、编译器版本、`hash_algorithm`、plan/request hash、可见性策略和 loss/redaction 结果。若使用缓存保持型 source overlay，还 MUST 记录 `history_view_revision`、`source_overlay_epoch`、base source revision/reference、按序 delta references、target/materialized revision、materialization reason 和 overlay hash。sealed snapshot 的 plan 内容不可变；其 lifecycle outcome 可以单独记录为 completed、completed_empty、failed、interrupted 或 unknown。实时请求失败、中断、空输出或执行丢失时也 MUST 能区分“canonical item 未提交”和“request-only overlay 已应用”；snapshot 不得反向成为 canonical history。

本合同中的 detail store 物理路径冻结为 resolved thread node 下的 `rollout/context-plan-details/<assembly_id>/<detail_id>`。`detail_id` 是 assembly 内 target-local 的不可变物理叶名；`detail_ref` 是规范化为 `{session_id, thread_id, assembly_id, detail_id}` 的逻辑 typed reference，由 session与thread catalog/path resolver唯一解析，不是物理路径别名。跨 owner fork 的历史 detail 保留原 local ID/ref与封存scope，由目标本地 snapshot binding 验证并解析；新的非历史 materialization 创建自身 owner 的新 detail。source path不得被target reader直接使用。任何父级symlink、realpath containment越界、required detail缺失或source/content hash不匹配都必须在seal/dispatch前显式失败。

assembly snapshot metadata MUST 在 provider dispatch 前通过 `RolloutCheckpointSaver` 持久化；业务层和 projector 只能消费 Saver 提供的已提交 plan/snapshot，不得直接扫描 `RolloutStorage`、`AppendWriter` 或内部 context reader。若 snapshot 或 required detail reference 无法持久化，系统不得发起 provider 请求。provider 结果、canonical item、Turn finalization 和 assembly outcome 的提交 MUST 遵守 sealed-before-dispatch 与 terminal convergence 两阶段 JSONL/SQLite 收敛边界；没有 item 时使用 `commit_kind=terminal_convergence`、`commit_mode=metadata_only`，不能另造 `metadata_only` commit kind。`plan_hash` 必须是 provider-neutral canonical plan 的 hash，同一 plan 在不同 provider projector 中可比较；`request_hash` 必须覆盖具体 projector 的规范化 request，但排除 provider request ID、时间戳、认证和 retry identity，仅在相同 projector/provider profile 内用于 exact replay。request-only prompt、middleware 输入和完整渲染 prompt 只有在需要精确重放时才进入工作区会话节点内有界、受保护的 detail store；SQLite 只保存 detail reference、长度、hash、retention 和 availability，detail store 不得成为 canonical item 正文的第二事实源。

工作区 runtime owner MUST 在真实 Provider 接线中复用既有 detail owner，以原 typed detail 路径持久化一份精确正文。sensitive/protection SHALL 只控制访问与默认外部投影，不要求磁盘加密；默认 history/API 仍脱敏。所有 included 正文 MUST 校验 source_revision、content_hash、content_length、版本与 typed owner，required body 缺失或不匹配 MUST 拒绝 seal/dispatch。MUST 删除 AES 加解密、旁挂密文、protected_detail_key 参数、workspace `.context-detail-key` 与 thread `.context-redaction-key`/HMAC 生命周期；MUST NOT 提供旧密文迁移、双读、替代密钥或伪 digest。Provider 原生 opaque encrypted reasoning 与 Gateway 联邦签名/认证密钥不受此要求影响。

#### Scenario: 单份精确 detail 跨工作区后端重启恢复

- **WHEN** 正式 Provider 入口冻结并 seal required activation detail，随后同工作区后端重启
- **THEN** 真实 container/runtime 不依赖密钥文件即可从同一 detail owner 恢复精确 sealed 正文，并校验原 hash、length、source revision 与 owner；默认 history/API 不返回敏感正文

#### Scenario: 正文缺失或篡改不能伪装恢复成功

- **WHEN** sealed required detail 缺失、正文 hash/length 不匹配、版本不支持或 typed owner 冲突
- **THEN** restore/dispatch 明确失败，不重读当前 Registry/source、不重建旧正文、不发送 Provider 请求，也不删除 fresh 数据掩盖 writer 错误

#### Scenario: 同一历史生成不同 Provider 请求

- **WHEN** 同一个 active view 分别编译为 LangChain request 和原生 Provider item request
- **THEN** 两个 assembly snapshot 共享相同的 item identity/order 和 provenance，但分别记录目标 codec、tool schema 和 loss 结果

#### Scenario: middleware 详情预留

- **WHEN** 将来某个扩展按 item 请求显示“由哪个 middleware 产生、使用了哪个版本和哪些输入”
- **THEN** 服务可以通过 assembly/item/source reference 展开受权限和 retention policy 限制的详情；本 capability 不要求现在实现具体前端页面

#### Scenario: assembly 持久化失败时禁止请求

- **WHEN** ContextRequestPlan 已生成，但 sealed assembly 或其必要的 source/hash metadata 无法持久化
- **THEN** 系统拒绝发起 Provider request，并返回可诊断的 assembly persistence error，不使用未记录来源的临时请求继续执行

#### Scenario: required detail 写入失败

- **WHEN** exact replay 或 provider dispatch 所必需的 ContextPlanDetailStore 内容写入失败、hash 校验失败或无法绑定到当前 session/assembly
- **THEN** sealed assembly 提交失败，Provider request 不发起；非必需 detail 的失败必须作为 sealed metadata 中的 `availability=unavailable` 显式返回

#### Scenario: Provider 调用后在提交前崩溃

- **WHEN** Provider 已收到 request，但进程退出时缺少已提交完整 canonical projection group 与精确 checkpoint 的模型节点完成证明
- **THEN** 重启将该 model call/assembly 标记为 `unknown` 或 `execution_lost`，不得伪造 completed/final item；JSONL 已写但 SQLite 未提交的 item 对 reader 不可见

#### Scenario: detail store 丢失

- **WHEN** 历史仍有 assembly/source reference，但有界 detail store 中的完整 prompt 或 middleware 输入已过期或不可读
- **THEN** 默认历史仍可读取 canonical item 和安全 provenance summary，并明确返回 detail-unavailable，不从当前 middleware 配置重新伪造旧详情

#### Scenario: 敏感 detail 精确持久化且默认投影脱敏

- **WHEN** owner seal `sensitive=true` 的 detail 并在重启后恢复
- **THEN** 同一 detail 文件保存并恢复精确正文、hash/length 与 typed owner，不产生 key、HMAC 或旁挂密文；默认 history/API 仅返回策略允许的安全 metadata，读取 detail 仍需显式权限

#### Scenario: detail store 拒绝父级 symlink 和路径越界

- **WHEN** resolved SessionThread node 到 assembly/detail target 的任一父组件是 symlink，或 realpath 超出 workspace/session/thread containment
- **THEN** write/read/root 统一返回 detail path error，不跟随 symlink，不写入或读取越界文件

#### Scenario: contribution source hash 校验

- **WHEN** Saver 恢复 `ContextRef` 或 `ContextContribution`，但正文、`source_revision`、逻辑 `content_length` 或 `content_hash` 与 sealed plan 不一致
- **THEN** projection/dispatch 返回 `source-mismatch` 或 `detail-unavailable`，不发送当前覆盖文件或错误 source 的正文；仅有 ref、hash 或 metadata 不算正文可用

#### Scenario: plan ordinal 决定跨 projector 顺序

- **WHEN** LangChain、native Provider 和 Web history 从同一 snapshot 恢复 canonical item、request-only contribution 及 base→delta overlay
- **THEN** 三者按 Saver 冻结的 `selection[{plan_ordinal, ref}]` 读取，并按持久 `contribution_ordinal` 恢复 contribution 顺序；不得按 `created_at`、`contribution_id`、物理邻接或无条件 prepend request-only refs，顺序冲突必须显式失败

#### Scenario: Saver 是 plan owner

- **WHEN** 业务 service、LangChain projector 或 Provider projector 需要构造请求上下文
- **THEN** 它只能消费 RolloutCheckpointSaver 返回的已提交 context view/plan/snapshot 和显式 runtime contribution；直接访问 RolloutStorage、AppendWriter 或内部 context reader 必须被拒绝

### Requirement: 缓存保持型 source overlay 必须保留稳定基线与增量

对于已经进入某次 sealed request 的 workspace instruction、skill metadata/body 或其它可变 runtime source，系统 SHALL 以 source revision/hash 建立缓存保持型 overlay。首次已应用的完整 revision 是 `base_ref`；后续 revision 只能追加有序 `delta_ref`，每个 delta 必须记录 `from_revision`、`to_revision`、diff algorithm/version、diff hash、source reference、`source_overlay_epoch` 和稳定幂等键。`ContextRequestPlan` MUST 分别携带 `history_view_revision` 与 `source_overlay_epoch`，并同时携带 base 与 delta refs；projector 先保留稳定 base、再按 revision 顺序编码 delta。middleware 不得通过编辑既有 LangChain message、system prompt 或 canonical base item 实现该行为。

每个 `included=true` 的 `base_ref`/`delta_ref` 都必须展开为完整的 source integrity manifest，而不是只保存 ref 字符串：至少包括 `source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、assembly-bound `contribution_id`/`contribution_ordinal` 和 plan-bound `plan_ordinal`。`contribution_id` 必须唯一解析对应的 `ContextContribution`，不能由 overlay ref、detail_ref 或 ordinal 推断。optional overlay omission 仍保留 tagged ref、plan ordinal、omission/loss、availability 和可得 source identity，但 contribution_id、detail、正文 length/hash 与 contribution ordinal 可以 null/未分配，且不得被应用为 delta；若 omitted entry 保留 contribution_id，必须与 manifest 一致。base 的 hash/length 覆盖完整 source body；included delta 的 `diff_hash` 覆盖规范化 diff body，同时另有其 source body `content_hash`/length，`from_revision`/`to_revision` 必须与 source revision chain 相接。included manifest 缺失或与 sealed snapshot 不一致，恢复必须返回 `source-mismatch`/`detail-unavailable`；omitted entry 只恢复 omission/loss metadata，均不得读取当前文件猜测 overlay。

需要跨 checkpoint 或后续请求恢复的 delta MUST 追加为 `semantic_kind=runtime_notice`、`turn_scope=ambient`、`payload_kind=structured_content` 的 canonical item，并通过 `supersedes`/`materializes` relation 连接 source revision；只对当前 request 有效的 delta 可以保持 request-only，不能因此伪造 canonical item。overlay item 不得成为 Turn root/member，也不能因 wire role 为 `user` 而改变 Turn 顺序。多次 source change 必须形成 `A(base) -> B(delta) -> C(delta)` 的可恢复链，不得把 C 的 diff 错当作 A 的完整内容。

在同一 `prefix_epoch` 内，续聊 MUST 完整继承按 `context-injection-lifecycle` 选定的合格父 assembly 的冻结前缀，只在尾部追加新的 canonical item 或 source item。历史读取和旧切点操作遵循本规范的请求保留规则。source/root重建边界仍为首次组装、实际compaction、rewind重建和Provider可见ToolSet hard rebase；真实路由选择不同Provider profile可建立`provider_changed` epoch，仅重投影既有冻结root/frame，保留正文、role、source身份/revision和顺序，不构成source/root重建或restore边界；未授权profile漂移仍须拒绝。另一个合法transition reason为`runtime_notice_consumed`，仅在移除已处理head-internal notice refs确有需要时推进epoch，不重建history view、source overlay、ToolSet或source/root。上述 reason 均由同一 prefix-epoch applied owner 管理；`provider_changed` 在本次模型路由的 safe boundary 直接封存，不伪造 pending source transition，source restore/fork/copy consumers MUST只把`rewind`/`compaction`识别为source restore boundary；与其同时发生的notice consumption须由该owner保留两类原因事实，不能覆写source reason或另建ledger。`overlay_materialized`只允许发生在source/root重建边界。rewind/compaction可先提交view和`PendingPrefixEpochTransition`，但pending记录没有wire bytes且不是applied epoch。rewind目标checkpoint若仍保留tracked registration但最新已注入revision已被移出active view，下一次真正model-call preparation必须从activation coordinator冻结的ResourceRegistry内存snapshot取得当前published revision，持久化完整恢复事实并与首个新epochassembly和source transition消费原子提交；只有source owner typed `root_placement=root_eligible`且实际重建新epoch时才能把有效状态合并新root，`tail_only`仍为独立user-role item。snapshot不可用时保留view/transition但不产生半item或dispatch，且不得读文件、网络或其它provider。snapshot/untracked不自动恢复。普通source edit只追加delta。source base/detail不可恢复、source删除或source detail读取授权变化、revision/hash mismatch、Provider/projector profile不兼容或required detail缺失必须返回invalid/mismatch并阻止dispatch，不能用当前source静默重建旧request或以显式refresh暗中改写前缀。Gateway federation operation policy不属于source读取授权，也不参加该reconciliation。

每次会改变运行时上下文的操作都必须比较 history view 与 source overlay 两类状态，并形成 reconciliation outcome：`history_view_changed`、`overlay_reused`、`delta_appended`、`overlay_materialized` 或 `overlay_invalid`，同时记录 `prefix_epoch_reason`。`prefix_epoch_reason=runtime_notice_consumed` 只记录 wire notice-ref removal，不表示 CSM source revision applied 或 source restore；与`rewind`/`compaction`合并时保留两个原因事实。只有合法 source/root 重建边界内的 `overlay_materialized` 才能改变 source base。source 不可读、source detail读取授权改变、revision/hash mismatch 或 detail 缺失时，系统必须显式返回 source-mismatch/detail-unavailable，不能用当前 source 静默重建旧 request。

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

系统 SHALL 将一次运行时上下文表示为相互独立的 `history_view_revision`、`source_overlay_epoch`、source revision set、`ToolSetSnapshot`/Provider-projector assembly policy snapshot、`prefix_epoch`/reason 和 assembly identity。rewind、replay、fork、checkpoint restore、compaction、source edit、skill/environment 变化、tool schema/可见性/执行policy变化以及附件上下文可用性变化等会影响有效上下文的操作，必须在下一次 Provider dispatch 前通过统一的 `ContextReconciliation` 比较上一份已提交 snapshot 与当前状态，并生成明确 outcome：`history_view_changed`、`overlay_reused`、`delta_appended`、`overlay_materialized` 或 `overlay_invalid`。首次组装、实际 compaction、rewind 重建和 ToolSet hard rebase 可建立来源/root 重建 epoch；实际模型路由选择不同 profile 时可建立 `provider_changed` epoch，仅重投影冻结内容，不刷新来源或重编 root。`runtime_notice_consumed` 继续遵守已登记的 notice 消费边界；其它变化必须保留旧 wire bytes 并尾部追加或显式失败。source/ToolSet/Provider-projector assembly policy变化不得伪装成普通history message或隐式创建Turn。Gateway federation operation policy明确排除在该表示与reconciliation之外：它不修改ToolSet、assembly或prefix，只在discovery/send/read/wait/transit等实际操作边界读取最新revision。reconciliation未完成或返回invalid时不得发起Provider request。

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

### Requirement: 每个 Thread 保留一份已结清的完整请求以恢复续聊前缀

rollout owner SHALL 为每个 Thread 保留一份已结清的完整请求，优先选择属于当前可见历史且可作续聊前驱的最近一份普通请求。没有满足条件的普通请求时，按封存顺序保留最近一份已结清请求。派生请求和 Fork 本地复制的请求适用同一规则。后台维护从最早的超额请求开始，分批释放精确请求正文、旧前缀、组装草稿和仅供精确重放使用的索引。取消、打断和执行丢失的已结清请求适用同一规则。尚在使用原封存的执行、派生任务或上下文重建结清后继续淘汰。

退役 MUST 保留原请求身份和 hash、canonical 历史，以及历史标记、回退、授权核验、Fork 和已发布派生结果所需的证据。从旧历史继续时，重建使用仍可验证的历史内容，允许省略无法恢复的历史资源文本。新请求使用本次实际来源和新封存身份。诊断既往上游请求使用按模型调用关联的有界请求日志，其缺失或轮转不阻断历史续聊。后台只回收失去引用的内容节点和请求专用来源正文。来源正文退役后，历史标记保留原派发坐标与来源版本并显示正文不可用，已采用的输入仍可确认。仍用于历史证据的普通本地 canonical 引用以原封存选择索引保留坐标和摘要，Fork 从该索引核验保留的正文依赖。无需保留可由冻结历史选集定位的普通消息在每次请求中的重复选择。需要精确 typed 引用的历史输入、附件授权和跨归属依赖继续由原封存清单提供。SQLite 空闲页继续供同库写入复用。完整封存保留原来源前沿；前驱已退役时，按已提交的检查点控制状态及新请求实际采用的来源建立新前沿。已冻结的请求读取自身前沿，不因旧前驱退役而重新计算。

#### Scenario: 编辑已经退役的旧 Turn

- **WHEN** 用户编辑旧消息并继续，切点所绑定的精确请求已退役
- **THEN** 从对应 canonical 历史和原 checkpoint 控制态组装新请求，新请求沿已有重建流程封存；切点之后的消息不进入新请求。显式读取已退役的精确请求返回 `context-request-expired`。

#### Scenario: 派生请求密集完成后继续普通对话

- **WHEN** 最近一次普通请求后陆续完成多个派生请求，之后重启并继续普通对话
- **THEN** 完整封存保留最近一份可续聊的普通请求。同一前缀 epoch 内普通续聊仍沿用原 CSM 前缀。已发布的旧派生结果可按原引用恢复，无需再次调用模型。

#### Scenario: 读取已退役请求中的工具来源

- **WHEN** 历史查询或 Fork 依赖已退役请求的工具、附件或来源绑定
- **THEN** 沿原封存身份、选择及来源 owner 验证历史依赖；保留应显示的历史项及原冻结版本。

### Requirement: Provider ToolSet 与扩展工具目录必须分别封存且共同可重放

`ToolSetRef` SHALL只封存Provider `tools`中可见的直接工具和固定`invoke_extension_tool(tool_name, arguments)`信封；内层ExtensionToolCatalog、MCP目标schema/description、连接generation和target执行权限 SHALL不作为ToolSetRef manifest或Provider信封description的一部分。每次model-call assembly SHALL另封存`ExtensionCatalogBindingRef`及相同激活边界的MCP指引source revision，绑定精确owner、model-call、catalog semantic hash、稳定target/schema identity、策略revision和受保护snapshot ref。目录变化 MAY生成新plan/binding及尾部user-role指引delta，但在Provider ToolSetRef不变时 MUST不生成`toolset_changed` epoch。精确 retry/restore 使用仍可用的封存 binding。历史读取使用原 binding 证据，Fork 另核目标本地 snapshot 归属与原封存 binding/lineage，不读取当前MCP目录或悄悄路由到同名新target；binding自身不成为canonical Turn item，不计入`item_count`或`elapsed_ms`。

#### Scenario: MCP目录变更不改变Provider工具集合

- **WHEN** MCP目录新增/删除target，下一资源激活边界取得新目录与派生指引，而直接工具和信封schema均不变
- **THEN** 新assembly保留原ToolSetRef与prefix epoch，以独立user-role source item追加指引delta并封存新的ExtensionCatalogBindingRef；同epoch父wire bytes逐字节相等

#### Scenario: 恢复旧扩展调用

- **WHEN** 旧sealed model call的`invoke_extension_tool`调用在MCP重连、目录变更或进程重启后收敛
- **THEN** dispatcher按旧binding精确解析并用有效generation lease与最新权限返回真实terminal结果或明确拒绝；tool result与原tool_call_id配对且保存内部target/schema revision，不能用当前同名target替换或重放为另一工具

### Requirement: Context plan 与 provider request hash 必须可重放和比较

`CanonicalItemRecord.content_hash` 的值格式固定为 `sha256:jcs:v1:<64位小写hex>`；其输入恰好是 `{ "payload_kind": <payload_kind>, "payload": <payload> }` 的 RFC 8785 JCS 无空白 UTF-8 字节，SHA-256 后用小写 hexadecimal 编码。文本不 trim 或换行归一化，对象 key 由 JCS 排序，数组保留 payload 语义顺序，二进制由 payload schema 先编码为 typed base64url 等值。item identity/sequence、semantic kind、status、producer、metadata、时间、关系、wire role 和 detail path 不进入该 hash；多 part payload 的 part identity/ordinal/value 在 payload 中并因此被覆盖。`item_catalog.content_hash` 必须与 JSONL envelope 一致，校验失败不得继续读取。

`plan_hash` 的 canonical preimage schema 固定为 `context-plan-hash:v2`。除 format/schema version、active view revision、按 `plan_ordinal` 排序的 canonical/request-only/overlay selection、每个 ContextRef 的 source/version/hash/length、贡献顺序和 selection/visibility policy 外，必须显式包含由 `ContextRequestPlan.tool_set_refs[]` 选出的 `tool_set_refs[]`。每个 ToolSetRef 条目必须包含 `tool_set_snapshot_id`、`source_revision`、`content_length`、恰一个 `content_hash`、`tool_set_schema`、`tool_set_schema_version`、`tool_policy_version` 及同一 `tool_set_manifest[]` 绑定的规范 `tool_policy`；不得用脱离 manifest 的 logical tool contract hash 替代这些字段。`tool_set_refs[]` registry portion 按 `tool_set_snapshot_id` 排序，`selection[]` 仍按 `plan_ordinal` 保留语义顺序，manifest 内 tools 按稳定 `tool_id` 排序；未被 selection 选中的 registry entry 不进入该 plan hash。canonical item ref 缺少 content hash 或被选 ToolSetRef 缺少 manifest hash token 时均不可 seal，因此 plan hash 不能只覆盖脱离 item/tool 来源的 message 文本。

系统 SHALL 使用带算法标识的 `sha256:jcs:v1` 对 plan/request preimage 做规范化 hash：对象 key 递归排序，数值按 JCS 规范化，语义数组按 item/content-part/tool/ref ordinal 保序，集合型字段按稳定 identity 排序，缺省字段省略，语义 null 才编码 null。`plan_hash` MUST 只覆盖 provider-neutral 的 format/schema version、active view revision、ordered canonical/request-only refs、source/version/hash/length、贡献顺序、selection/visibility policy 以及完整 ToolSetRef manifest identity（`tool_set_snapshot_id`、source revision、length、hash token、schema/policy version 与绑定的 `tool_policy`）；不得包含 plan/assembly/execution/model-call identity、时间、wire role、provider/model capability、provider request ID 或 provider-specific loss。`request_hash` MUST 覆盖 projector id/version、provider/model profile、规范化 wire request、由同一 ToolSetRef manifest 投影出的 tool schema/config、attachment refs 和 loss/redaction markers；不得包含 provider request ID、retry/attempt identity、时间戳、认证或 transport headers。plan preimage MUST 使用绑定的内部 content_hash、长度与 protection/visibility metadata，不嵌入 detail 正文；request hash 仍在内部覆盖规范化 wire request。敏感正文及其内部 hash MUST 从默认 history/API 投影中隐藏，不生成 thread HMAC 或替代 digest；认证/transport secret 不进入 hash preimage。 这些排除规则必须作用于嵌套 ref/selection：不得把 ref.plan_id 或包含 assembly/detail 操作身份的 selection.detail_ref 写入 plan hash preimage；typed owner/detail_ref 完整性继续在 seal/restore 独立校验。只有实际来源、内容、顺序、policy 与选中 ToolSet manifest identity 均未变的候选才要求 hash 稳定；真实 ToolSet schema/config 变化仍须改变 plan/request hash。

同一 committed plan、selection 和 ToolSetRef manifest 被不同 provider projector 使用时 MUST 共享相同的 `plan_hash`；工具 schema/config、policy 或 source revision 变化必须产生新的 ToolSetRef/plan hash，不能静默复用旧 hash。`request_hash` 只在相同 projector/version 和 provider/model profile 内用于 exact replay，跨 provider 可以不同。重放先逐字段校验 ToolSetRef 与 manifest，再比较 `plan_hash`；ToolSetRef manifest 不可解析、不可用或不一致返回 `source-mismatch`/`detail-unavailable`，hash preimage 不一致返回 `plan-hash-mismatch`，两者都不得 dispatch。相同 plan 下同一 projector 的 request hash 不一致必须返回 request mismatch，不得声称 exact replay。provider request ID 可以作为 outcome metadata 保存，但永远不参与上述 hash。

#### Scenario: 跨 provider plan 可比

- **WHEN** 相同 active view、request-only contributions 和同一组已选 ToolSetRef manifest 分别编译为 LangChain request 与原生 provider item request
- **THEN** 两个 assembly 按同一 `context-plan-hash:v2` preimage 得到相同 `plan_hash`；preimage 明确包含排序后的 `tool_set_refs[]`（snapshot id、source revision、length、hash token、schema/policy version 和绑定 policy），各自保存独立的 projector/provider-specific `request_hash` 和 loss report

#### Scenario: ToolSetRef manifest 变化导致 plan hash mismatch

- **WHEN** 工具 schema/config、tool policy、manifest schema version 或 tool registry source revision 变化，导致 ToolSetRef manifest 的任一绑定字段、content length 或 hash token 变化
- **THEN** 系统创建新的 target-local ToolSetRef/plan 并得到新的 `plan_hash`；restore/replay 对旧 plan 返回 `plan-hash-mismatch` 或明确的 `source-mismatch`，不得使用当前 registry、空 tools 或旧 logical tool contract hash 静默 dispatch

#### Scenario: tool_set contribution 被拒绝

- **WHEN** v2 composer 收到 `ContextContribution.contribution_kind=tool_set`，或一次性 migration reader 读取到该旧记录
- **THEN** v2 返回 `contribution-kind-unsupported`；migration reader 仅把原始记录保留到 migration report/quarantine，不创建 ToolSetRef、ToolSetSnapshot 或 Provider tool definition，正常 runtime 不开启任何 legacy adapter 路径

#### Scenario: 敏感正文的完整性与默认脱敏各归唯一边界

- **WHEN** request plan 或渲染 request 含策略标为 sensitive 的 prompt/body
- **THEN** 内部 manifest 按精确正文校验 content_hash/length，plan 仅绑定该 manifest，request hash 内部覆盖实际规范化 request；默认 history/API 隐藏敏感正文及内部 hash，不写 redacted_stable_digest 或创建密钥

#### Scenario: replay hash mismatch

- **WHEN** 重放时 view revision、source hash、贡献顺序或同一 projector 的规范化 request 发生变化
- **THEN** 系统分别返回 context mismatch 或 request mismatch，并保留原 assembly；不得使用当前 middleware 配置静默生成新的 exact replay

#### Scenario: content hash 使用真正的 JCS

- **WHEN** writer 为 content、plan、request 或 legacy seed 计算 `sha256:jcs:v1`
- **THEN** serializer 使用 RFC 8785 的 UTF-16 code-unit key ordering、ECMAScript/IEEE-754 有限数字规范化、`-0`/指数最短表示和无空白 UTF-8 输出；`json.dumps(sort_keys=True)`、语言默认 key ordering、NaN/Infinity 或仅按 Unicode code point 排序都必须被拒绝或不得作为该 hash 的实现
- **AND** 跨语言 golden vector 对浮点、Unicode key、数组 ordinal 和非法数字得到相同 digest；provider request ID、时间、认证和 transport header 不进入 preimage

#### Scenario: required detail 在 seal 前缺失

- **WHEN** `seal_context_assembly(required_detail=true)` 收到 `detail=NULL`、缺失 ref、不可读 detail、保护级别不足或 detail hash/length/source revision 不匹配
- **THEN** seal 返回 `detail-unavailable`、`source-mismatch` 或 detail security error，不产生可 dispatch 的 sealed/ready assembly；Provider 不得收到该 request
- **AND** `required_detail=false` 的缺失只能以显式 omission/loss seal，并写入 assembly diagnostics；该 entry 仍保留 tagged request-only ref、plan ordinal 和可得 source identity，但 `detail_ref`、`content_length`、hash token、`contribution_ordinal` 可以为 null/未分配，不得伪造空正文或把已知 metadata 当作可读正文

#### Scenario: optional request-only omission 不创建伪 detail

- **WHEN** optional request-only source 的 detail 缺失、过期、不可读或保护级别不足，但该 source 不是本 assembly 的 required source
- **THEN** Saver 可以 seal 一个 `included=false` entry，保留 `ref={ref_type=request_only,ref_id}`、`assembly_id`、唯一 `plan_ordinal`、`selection_kind=request_only`、`omission_reason`、`loss`、`availability=unavailable|expired|forbidden` 及可得 source identity
- **AND** 该 entry 不分配最终 `detail_ref`、`content_length`、hash token 或 `contribution_ordinal`；若保留已知 revision/length/hash/protection，必须与 source manifest 逐字段一致
- **AND** LangChain/native Provider/Web history 与 restore 均跳过其正文，不查询当前 middleware/source、不生成空 message，也不把 omission 静默当作成功；required detail 仍必须拒绝 seal

#### Scenario: optional canonical 与 tool-set omission 的投影边界

- **WHEN** optional canonical item 或 ToolSetRef source 在 seal preflight 时不可用、被删除、权限不足或完整性校验失败
- **THEN** canonical entry 或 tool-set entry 均可按其原 tagged ref 保留 `included=false`、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 source identity，但不分配正文完整性字段或 contribution/detail binding
- **AND** restore/history 保留 omission/loss 元数据而跳过 canonical message；Provider projector 不生成该 tool definition、空 tools 或当前 registry 的替代值；若 source 是 required，则 seal/dispatch 返回 `source-mismatch` 或 `detail-unavailable`

#### Scenario: request source hash 不匹配

- **WHEN** 重启或投影时 `ContextRef` 指向的 canonical payload 或 `ContextContribution` detail 正文与其 `content_hash`、source revision 或 sealed plan 不一致
- **THEN** Saver 返回 `source-mismatch` 或 `detail-unavailable` 并停止投影/dispatch，不发送覆盖后或错误 source 的正文，也不把 metadata/hash 摘要当作正文已投影

#### Scenario: 所有 projector 复用冻结的 selection

- **WHEN** 同一个 sealed plan 被 LangChain、native Provider 和 Web history 恢复，或在不同 history view revision 下重新选择仍有效的 overlay
- **THEN** 三者消费同一 `selection` 列表及其稳定 `plan_ordinal`；每个 contribution 还保留持久 `contribution_ordinal`，重启后按 ordinal 恢复 canonical/request-only 与 base→delta 顺序
- **AND** projector 不得按 `created_at`、`contribution_id`、物理邻接或 dict insertion order 排序，不得把所有 request-only ref/contribution 无条件 prepend 到 canonical messages；顺序不一致必须返回 plan/order mismatch

### Requirement: SQLite item 索引按用途分层

系统 SHALL 为每个已提交 canonical item 建立最小 catalog 定位记录，至少包含 item identity、物理顺序、`semantic_kind`/`payload_kind`、status、Turn/group 关联、JSONL offset/length、content hash、commit identity 和基本 visibility。request-only reference 不得进入 canonical item catalog 或占用 canonical item sequence；如需精确重放，只能在有界的 assembly/plan detail store 中保留。更重的来源关系、文本/summary projection、tool/reasoning detail 和 middleware assembly metadata MUST 按 item 的用途按需建立；仅当 item 或其 content part 被声明为持久化操作边界时才建立 durable rewind/compaction/fork anchor。未被历史、上下文或操作使用的 canonical item 可以只有最小 catalog 和受保护 reference，不得因此影响 rollout 恢复完整性。Context view membership 的逻辑顺序 MUST 与 rollout 物理 `item_sequence` 分开表达，Turn root MUST 通过 `root_input_item_id` 定位而不是扫描 semantic/wire role。Turn内可展开逻辑Item还 MUST通过`(turn_id, logical_item_ordinal)`显式索引item/part identity和相邻elapsed；`first_item_sequence`/`last_item_sequence`只能作为诊断存储坐标，不能代表连续membership或用于计算`item_count`。

#### Scenario: 普通 assistant output 的索引

- **WHEN** 一个 `assistant_output` item 已提交但只需要参与 Turn summary
- **THEN** SQLite 至少能定位该 item、校验正文并生成 `assistant_text` projection，但不强制为它建立完整 middleware detail 或 operation anchor

#### Scenario: tool item 的按需详情索引

- **WHEN** 一个 tool call item 需要支持显式详情、tool result 关联和重放审计
- **THEN** SQLite 为其建立 tool relation、受限参数/结果 projection 和 provenance reference；默认 summary 仍可只读取名称与状态

#### Scenario: 不进入当前上下文的内部 item

- **WHEN** 一个内部诊断或 provider opaque item 不属于 active context，也不提供用户详情
- **THEN** 它仍有最小 catalog/hash/offset 以供恢复和审计，但不进入普通 context plan、Turn projection 或默认 API payload

#### Scenario: 动态 request-only context 不占 canonical 索引

- **WHEN** skill 说明或环境快照只为一次 model call 提供 system/developer context
- **THEN** 系统只在 assembly/plan metadata 中记录其 request-only reference、来源和 hash，不创建 canonical item catalog 行，不占用 canonical item sequence，也不参与 rewind/fork view

### Requirement: 操作 anchor 可以细于 message 和 Turn

系统 SHALL 使用已提交 canonical `item_id` 表达细于 message／Turn 的 rewind、replay、compaction 和 fork 边界，保存 before／inclusive 语义、真实 view／branch、来源与可恢复能力。request-only reference、客户端块号／字符偏移、Provider part ID 或展示 Part MUST NOT 作为通用 durable 操作锚点。Turn 仍是默认入口，由原 resolver 解析真实 Item 边界；操作能力与是否可阅读分开判断。

interrupt SHALL 使用当前语义 draft 的内存进度，终态时提交真实 partial／cancelled 等 Item 或原控制结果；不要求逐 delta 落盘。resume／retry 追加新的 Item 并通过原 provenance 关系关联，不能修改原终态 Item。消息组内违反工具因果、保护或 adapter 能力的切分明确拒绝，不静默移动到整消息末尾；不增加 Part 正文、Part hash／prefix hash 或稀疏 Part 索引来支持任意片段操作。

#### Scenario: 在 assistant_output item 中断
- **WHEN** 用户中断仍在接收 delta 的文本 draft
- **THEN** 已取得的内容按原状态规则提交一个不可变语义 Item，跨重启操作使用该 Item；不把字符偏移转成通用 content_part_id

#### Scenario: 在 tool call 前 rewind
- **WHEN** 选定 view 中已有独立 reasoning、文本、tool_call 和 tool_result Item
- **THEN** resolver 在能力允许时定位 tool_call 之前，保留前序来源；不需要 Item 内 Part 坐标，不修改原 canonical 内容

#### Scenario: 读取位置不是操作能力
- **WHEN** 前端能显示某个 Item，但它不能作为合法 Provider 请求恢复边界
- **THEN** 对该操作返回明确不可操作结果，不以可定位为由承诺 replay，也不自动改选其它边界

#### Scenario: request-only 或局部像素被用作操作锚点
- **WHEN** 请求仅提供 skill 请求引用、Markdown 段落号、字符／像素偏移或 Provider block ID
- **THEN** 拒绝非持久／非 Item 操作边界，要求调用方明确使用具有相应能力的真实 Item

#### Scenario: content part anchor 信息不足
- **WHEN** 操作请求只携带旧 content-part 坐标而没有当前真实 Item
- **THEN** 原操作 owner 明确拒绝不足或不支持的锚点，不猜最近 Item、补造边界或保留旧解析分支。

#### Scenario: request-only context 不能作为 rewind 边界
- **WHEN** request-only context 或展示像素位置被用作 rewind 边界
- **THEN** 原操作 owner 明确拒绝，它们不是 canonical Item，也不因可阅读而获得 rewind 能力。

#### Scenario: 不可操作 item 作为 anchor
- **WHEN** 真实 Item 不满足原 fork/rewind/replay 能力约束
- **THEN** 明确返回原能力错误，不将阅读可定位当作可操作，不重写或丢弃其它已提交成员。

### Requirement: Active context view 决定 item 可见范围

系统 SHALL 通过 SQLite context view、branch lineage 和 item range/reference 决定一次执行或历史请求可见的 canonical history item 集合。compaction、rewind、replay 和 fork MUST 通过新 view 或引用表达 history 选择变化，不得修改既有 item、创建依赖物理 segment 的第二份正文，或按最大物理序号猜测 active context。request-only reference 和 source overlay reference 不属于普通 history view membership；ContextRequestPlan 必须在 history view 解析完成后独立执行 reconciliation。普通同epoch执行只能复用已提交overlay并尾部追加；rewind若保留tracked registration但隐藏最新revision，则按rewind新epoch合同从冻结的Registry activation snapshot追加published完整revision，不能跨cutoff复活旧delta或读当前源。`pending_next_turn` runtime notice如果已经持久化为canonical item，也必须保持pending/ambient scope，不能作为normal Turn member或Turn root。

#### Scenario: Rewind 隐藏旧后缀

- **WHEN** 用户 rewind 到较早 item 后继续执行
- **THEN** 新 active view 只包含目标边界以前的可见 item 和新追加 item，旧 JSONL 后缀仍可由旧 view 读取但不进入当前请求

#### Scenario: Rewind 不跨 cutoff 复活旧 source delta

- **WHEN** rewind隐藏历史尾部中的A→B source delta item，且目标checkpoint保留该source的tracked registration
- **THEN** 新history view不包含该delta，下一次ContextRequestPlan引用冻结的Registry activation snapshot中published完整revision并追加新source overlay epoch；旧A→B只保留审计lineage，snapshot/untracked不自动恢复，当前源不被读取

#### Scenario: Compaction 位于 Turn 中间的安全边界

- **WHEN** compaction anchor 指向一个 Turn 中间两个已经协议闭合的逻辑 item group 之间
- **THEN** context view 可以以该 item 边界截断并保留摘要/必要尾部，不被强制对齐到 Turn 末尾

#### Scenario: Compaction 或 rewind 不切断 tool 协议组

- **WHEN** 普通 compaction、rewind、replay 或 Fork 的 anchor 新切开调用与匹配 terminal result，且不适用用户工具 Item Fork 的冻结关系合同
- **THEN** resolver 返回 `tool-protocol-boundary-conflict`，保持原 active view 且不创建目标 view、branch 或 epoch，并只返回不含正文的前后最近安全 anchor；系统不得自动移动边界、合成结果、留下 orphan call/result，或把只读 partial history 投影用于 dispatch

#### Scenario: pending runtime notice 被下一次请求消费

- **WHEN** 被打断 execution 产生一个尚未绑定新用户 Turn 的 `pending_next_turn` runtime notice，随后用户提交普通输入
- **THEN** 新 Turn 以该用户 input 的 `root_input_item_id` 开始；ContextRequestPlan 可以通过 ambient canonical reference 或 request-only projection 使用 pending notice，但它不进入 Turn 分页、root 或普通 Turn item range

#### Scenario: pending runtime notice 尚未被消费

- **WHEN** session 只有 pending runtime notice，尚未出现新的用户 input，也没有 resume execution
- **THEN** notice 保持 pending，不被 active context view 当作普通历史 Turn，不被历史 reader 伪造为用户消息；过期或丢失时返回明确的 pending/detail 状态

### Requirement: Canonical item 必须可编译为多种请求投影

系统 SHALL 从 active context view 和 request-only contribution 先形成有序、可审计的 context request plan，再按目标能力编译为 LangChain message 或 Provider 原生 item/request。编译过程 MUST 保留 canonical/request-only reference、`semantic_kind`/`payload_kind`、可表达的顺序、tool-call/result 关联、附件和 reasoning 保护状态。唯一顶层system root只在首次assembly及实际compaction、rewind、Provider可见ToolSet hard rebase或fork目标首次assembly中编译；合法新epoch只可合并source owner typed `root_placement=root_eligible`的有效完整状态。其它同epoch新增source及`tail_only`source均按plan ordinal成为独立user item，不得提升、前插或按相邻role合并；compaction summary和tool事实保留原语义与因果位置。无法表达时必须显式reject，不得静默改role或拼接文本；Anthropic部分官方模型的mid-context system能力仅保留关闭TODO。`assistant_text` 只能作为 `assistant_output` Item payload 的 projection，不能在 plan 中作为 canonical item kind。

工具 Item Fork 中已冻结的缺失结果 SHALL 由请求专用回执提供工具协议闭合，按「工具 Item Fork 的缺失结果在请求投影中闭合」参与同一请求组装。

#### Scenario: 编译为 LangChain 执行消息

- **WHEN** 当前 Agent 选择 LangChain adapter 执行请求
- **THEN** adapter 生成临时的 `list[BaseMessage]`，可将同一 `message_group_id` 下的 item 聚合为一个 `AIMessage`，并把 tool calls 放入 `AIMessage.tool_calls`、结果放入关联的 `ToolMessage`

#### Scenario: 编译为原生 Responses 请求

- **WHEN** Provider adapter 能直接接受 item 化请求
- **THEN** 系统可以从 context request plan 直接生成 Provider item/request，不要求先构造 LangChain message，也不把 LangChain 对象作为 canonical history

#### Scenario: request-only prompt 的 wire 投影

- **WHEN** ContextRequestPlan 包含静态 system prompt、skill contribution 和 workspace/environment contribution
- **THEN** 只有 initial root 中的启用贡献可编译进唯一 system/developer/instructions item。第一个任务输入后的 Skill/workspace/environment full、delta 或恢复内容保持独立 user item 并保留引用、来源身份和 request-only 生命周期，不能从 wire role 反向创建历史 Item 或为适配 Provider 合并相邻 user item

#### Scenario: 无工具的多模态 assistant 消息往返
- **WHEN** 一条真实消息包含独立 thinking、text 和 image 块，且不含工具调用
- **THEN** 写入独立有序 Item，沿同一消息组恢复其原角色、块顺序、str/list 形状、媒体引用、签名与必要 wire 属性；不能因没有工具而保留一个复合 assistant Item，也不能恢复成多条无关 assistant message

#### Scenario: 不可拆协议边界
- **WHEN** 现有 adapter 无法合法表达所选 Item 边界或保留受保护 carrier
- **THEN** 返回明确的能力／协议错误，不静默合并无关消息、移除签名、改变角色或补造合法文本

#### Scenario: 非用户任务首次进入 Provider 选集

- **WHEN** 自动化或初始任务有已冻结的 `task_input` 根并实际开始执行
- **THEN** canonical plan 包含该任务根与准确冻结引用，授权范围内的正文按原输入编码合同封存。后续来源继续受原前缀边界约束，Provider wire role 不改变根的业务来源

### Requirement: Context plan 必须绑定精确资源激活快照和安全来源

LangChain、native、history 和 Provider 诊断投影 MUST 复用同一 authority read snapshot 中已校验的 assembly、activation 和选中正文，并通过唯一 mapper 产生安全资源摘要。Chat Completions 与 Responses 的同步、异步发送日志 SHALL 将同一摘要保存为 `upstream.attempts[].resource_refs`，与 `request` 并列；native 投影的摘要也 MUST 位于 `request` 外。prepare/seal 已取得的摘要 MUST 直接随 dispatch 传递，不能为记录日志重读当前 Registry 或来源。摘要 MUST NOT 进入 SDK payload、wire hash、selection、canonical item 或 Turn 活动统计。

每个`ContextRequestPlan`和`ContextAssemblySnapshot` SHALL引用一个由上下文生命周期owner冻结的`ResourceActivationSnapshotRef`，并为每个实际选择的管理型资源保存有序`ResourceProvenanceRef`。activation snapshot MUST记录`activation_snapshot_id`、`snapshot_kind=execution|model_call`、model-call snapshot的`parent_execution_snapshot_id`、activation policy revision/hash及完整规范化`activation_policy={default_boundary, overrides}`、Registry generation、owner SessionThread、真实execution identity、按admission kind可空的Turn及按kind要求的model-call identity、`bindings_hash`和`activation_provenance_hash`；resource provenance MUST记录内部resource identity、模型安全display URI、resource kind/scope/facet、已发布语义revision、effective boundary、captured Registry generation、语义payload content length、恰一个content hash或redacted stable digest、typed snapshot/detail reference、availability、activation ordinal，以及受保护typed `source_lineage_ref`和覆盖source_id/revision向量与derivation版本的`source_lineage_digest`。该lineage不得包含provider locator/credential，不得被用于当前源重读；原始来源revision与语义resource revision不得混用。

`ResourceProvenanceRef.display_uri` MUST为必填 nullable 字段，地址与内部聚合的选择及校验只引用统一寻址owner requirement「内部语义聚合资源不得伪造 URI」。serde、activation持久化、detail manifest、hash和restore/fork保持相同值；NULL不等于字段缺失或来源不可用，不能从当前catalog补造URI，也不能作为非法地址的fallback。

完整policy MUST包含default与全部kind overrides，包括本次没有binding的kind；持久化和恢复 MUST校验其规范化JCS hash及revision与snapshot记录一致。MUST NOT从选中binding重建policy、补默认值或读取当前配置。model-call snapshot MUST与parent保存相同完整policy；policy正文不进入bindings/plan hash，其完整性由既有policy hash及provenance校验保护。

真实execution取得active slot时 MUST按下述唯一冻结合同取得不可变的activation policy与`ExecutionResourceSnapshot`，其中固定turn-bound binding。若没有model-call-bound kind，该Turn全部model call复用同一snapshot；若存在override，每次安全model-call preparation MUST建立parent-linked`ModelCallResourceSnapshot`并绑定该model call，逐字节复用parent中的turn-bound binding，只重新冻结model-call-bound binding。同一assembly可以包含两类binding，必须由每个ResourceProvenanceRef的effective boundary区分，不能用单个assembly boundary覆盖。ResourceRegistry或activation配置后续变化不得改写已经sealed的plan、hash、selection或Provider bytes，policy变化只在下一个新任务 Turn或独立internal execution生效；同一 Turn retry/resume保持原冻结事实。

冻结归属 MUST 使用真实 admission 的 `(session_id, thread_id, execution_id)`，根为 `ExecutionResourceSnapshot(snapshot_kind=execution)`，model-call snapshot 使用 `parent_execution_snapshot_id` 并验证相同 owner、execution 与可空 `turn_id`。`turn` origin 的 `turn_id` 必须等于已接受的真实 Turn；`internal` 必须为 NULL，不创建或借用 source Turn/root，也不得把 execution ID 填入 Turn 字段。配置边界名称仍为 `turn|model_call`：默认 `turn` 对已接受的对话任务 Turn 在首次 active slot 冻结一次 policy/turn-bound binding；同 Turn 的 retry/resume execution 由唯一持久冻结 owner 取得原字节并建立自己的真实 execution 关联，不因当前 Registry/config 变化重新冻结。无 Turn 的 internal execution 在自己的 active slot 冻结一次，后续 call 复用；新独立 internal execution 可取得新 published revision。pending entry 不提前冻结。恢复缺失/冲突显式拒绝，不读取当前源回填。execution/Turn/model-call ID只参与 typed relation 与完整性约束，不进入内容 hash。

`bindings_hash` MUST只覆盖按activation ordinal排列的resource identity/kind/scope/facet/revision/integrity token/availability/display URI等实际选择语义，provider-neutral`plan_hash`只使用该bindings hash及其它实际context selection。独立`activation_provenance_hash` MUST覆盖snapshot kind、`parent_kind + parent_bindings_hash`关系描述、activation policy revision/hash、Registry generation及各binding effective boundary/captured generation；具体`parent_execution_snapshot_id`由typed relation/FK及turn-bound binding逐字节复用校验保护。`activation_snapshot_id`、Turn/model-call identity和captured_at只作typed relation，不进入内容hash。policy/effective boundary/generation不得进入bindings/plan hash；相同wire选择不能因为无关resource event、新Turn identity、policy发布或重启generation而改变hash。display URI只作provenance，不得替代resource identity、capability、dedupe或幂等key；URI不包含revision。精确恢复、历史检查和 Fork 的旧输入证据 MUST 使用原封存的 resource identity/revision/hash/snapshot ref，不得解析 display URI 或访问当前文件、network endpoint 或 ResourceRegistry 补造历史。旧请求正文已退役时，从旧切点建立新请求适用本规范的保留规则。owner、parent/policy、ordinal、URI/resource binding、integrity或required snapshot任一缺失/冲突时必须显式失败。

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

### Requirement: Tool 因果关系和 reasoning 保护状态不可丢失

ContextRequestPlan MUST先完成tool协议收敛：assistant同一group声明的全部tool call都存在同一causal execution内匹配的terminal result之前，期间已提交的Skill/team/runtime source只能作为pending事实，不得进入可dispatch selection或插在call/result之间。收敛后的plan顺序 MUST为assistant tool-call group、全部paired result、再到期间pending source；物理`item_sequence`、JSONL offset或提交时间只作存储坐标，不能替代协议因果。

协议闭合所需的 terminal result MUST 是 `CanonicalItemRecord.status=completed` 的完整结果记录；记录完成与执行 outcome MUST 分开表达。`completed` 记录可以携带 `success|failure|cancelled|unknown` outcome，其中 `unknown` MUST 保留 `execution_confirmed=false`，不得被 checkpoint/Provider 投影成执行成功或自动 replay 输入。`partial|failed` 的结果记录不是协议闭合证据，即使已提交、具备显式 call ID 和部分正文也 MUST 在 source preparation/assembly seal/Provider dispatch 前明确拒绝，保留既有 sealed binding、prefix 与 pending source。配对检查 MUST 消费当前 canonical active-view membership 对应的同事务派生索引，不得只读取尚未覆盖新 append 的旧 message ranges。

系统 SHALL 为 model-declared tool call、实际 tool execution 和 tool result 保存独立的 item identity，并使用 `tool_invocation_id`、`tool_call_id` 和 `tool_attempt_id` 表达逻辑调用、实际 call attempt 与执行 attempt。一个 logical invocation 可以有多个按序 call attempt；每个 call attempt 至多启动一个 tool attempt；每个 tool attempt 至多有一个已提交 `tool_result` item，缺少 result 只能表示未完成或 unknown。三种identity在`(session_id, thread_id)`owner内唯一，tool attempt的执行幂等键必须绑定`tool_attempt_id`和输入payload hash；同key相同payload重试只返回原outcome，不同payload必须报冲突。retry/resume必须创建新的call/attempt identity，并以`retry_of`/`resumes`关系连接旧identity，旧item不可变。只有当前active view/lineage中`status=completed`且工具outcome成功的result，才可通过`replay_input`关系作为自动replay输入；superseded、failed、partial或unknown result默认不可作为replay输入。reasoning的可读文本、provider summary、encrypted/opaque payload和本地展示策略 MUST 保持可区分；受保护payload默认不得进入用户历史响应或普通assistant文本。

#### Scenario: tool call 与 result 成对恢复

- **WHEN** 一个 Turn 包含 tool call、工具执行和 tool result
- **THEN** 恢复与 Provider request projection 能通过 invocation/call/attempt 关联还原配对，且重复恢复不会创建第二个可执行 tool call；只有成功 completed result 才会自动作为 replay input

#### Scenario: skill_load activation 不打断工具配对

- **WHEN**模型并行声明多个tool call，其中`skill_load`先产生activation source而其它调用或本调用的tool result尚未全部terminal
- **THEN**activation保持pending；下一次可dispatch request先包含完整assistant call group和全部paired result，再包含独立user-role activation，任何物理append交错都不得改变该顺序

#### Scenario: 部分工具结果不得提前闭合

- **WHEN**真实 canonical sink 已提交配对 call 和 `status=partial|failed`、`tool_outcome=unknown`、`execution_confirmed=false` 的结果，随后 desired ToolSet 或 source 发生变化
- **THEN**下一次 preparation 在来源冻结、rebuild、seal 和 HTTP 前返回明确工具协议冲突；完整旧 binding/prefix、pending source 和已提交 canonical 记录保持不变，不创建新的 applied ToolSet 或 epoch

#### Scenario: 未确认执行的完整终态通知

- **WHEN**原工具 owner 提交 `status=completed`、`tool_outcome=unknown`、`execution_confirmed=false` 的配对终态通知
- **THEN**该完整记录允许闭合协议组，但 checkpoint 投影不得标记 success，canonical 执行知识与正文原样保留；Chat 和 Responses 都使用同一规范 provider call ID 并保持 call 在 result 之前，不按当前 ToolSet membership 拒绝合法历史工具

#### Scenario: encrypted reasoning 默认隐藏

- **WHEN** Provider 返回只有恢复用途的 encrypted 或 opaque reasoning
- **THEN** canonical item 可以保留其受保护 payload 或引用，但历史/API 的默认 projection 只返回安全 marker，不返回原始正文

#### Scenario: tool retry 保留因果和结果选择

- **WHEN** provider retry 或 execution resume 对同一个 logical tool invocation 产生新的 call/attempt
- **THEN** 新 identity 通过 `retry_of`/`resumes` 连接旧 identity，旧 result 不被覆盖；active replay 只选择显式成功且未 superseded 的 result，否则重新执行或返回不可重放错误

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

### Requirement: 上下文标记复用封存内容和精确正文引用

用于历史标记的 canonical 提示和 request-only 文本贡献 SHALL 复用原不可变内容及封存 owner，保留来源版本、可用性、正文 hash／长度及实际 assembly 归属，在原正文仍留存时提供精确读取；默认元数据不包含正文摘要。来源贡献 MUST 不因展示而变成 canonical Item。完整组装验证归封存边界；标记暖读只核历史 scope／view 及索引引用，正文读取只核目标及所读依赖，不恢复全部 assembly 或审计全部历史。仍被引用的正文 SHALL 由既有 owner 按请求保留规则管理，退役后仍显示原派发坐标和来源版本；来源配置更新、插件卸载和进程重启不得使其改为读取当前版本。有界请求日志 MUST 不成为冻结正文的唯一事实源。

内部注入即使以 user/human role 或同一用户消息的片段承载，也 SHALL 保留能单独定位该冻结片段的结构化来源引用；展示角色不得使其丢失。打断提示 SHALL 保留产生事件／旧 execution 与后续实际消费请求的关系，展示锚点 MUST 遵守 `context-history-markers` 的封存选择与历史视图顺序，不得改写上述归属或重排实际 Provider 输入。

#### Scenario: 内部用户角色注入与用户原文分别查看
- **WHEN** 一次真实请求同时包含 U1 用户原文及隐藏的内部 user/human 注入片段
- **THEN** 历史正常展示 U1，标记元数据指向独立可定位的冻结内部片段；接受查看只返回该片段，不以整条拼接用户输入冒充注入正文，也不由前端解析标签推导片段

#### Scenario: 打断提示产生与消费分离
- **WHEN** 旧 execution 产生 pending 打断提示，后续 U2 请求在 U2 原文之前实际选入该提示并派发
- **THEN** 冻结引用保留该次打断来源及后续消费关系，历史与实时使用 U2 前的展示锚点，不将提示归为 U2 用户原文或伪造新的 Turn

#### Scenario: 来源修改后的历史查看
- **WHEN** System Prompt revision A 已封存并派发，之后配置变为 B，后端重启，A 的正文仍留存
- **THEN** 用户查看 A 的标记仍读取封存 A，元数据查询不读 A 正文，定点查看不加载其它贡献

#### Scenario: 重复内容复用既有存储
- **WHEN** 多个 assembly 使用相同冻结内容
- **THEN** 沿既有内容去重复用存储，各 assembly 保留独立选择与顺序绑定，不创建聊天专用快照或可变配置副本

#### Scenario: 历史材料缺失或已退役
- **WHEN** 既有记录没有可读的冻结正文，或原正文已被 owner 回收
- **THEN** 返回明确不可用，不自动读取当前文件、回放请求、重建用户数据或从截断日志伪造全文

### Requirement: 当前语义 Item 格式使用唯一版本闸门

系统 SHALL 同时核验SQLite的rollout_format_version与JSONL的format_version，仅接受格式4。旧格式、未知、混合版本、manifest／envelope不一致或结构不完整均明确拒绝；不得根据角色／字段猜格式，不使用旧reader、不自动改写或回退为空历史。已退出的v1→v2转换、专用staging及历史物化分支 MUST 删除，不冻结旧writer。

#### Scenario: 旧格式保留原件并明确拒绝
- **WHEN** history、checkpoint、Provider或fork通过正常读取入口打开旧 canonical 格式
- **THEN** 返回unsupported_rollout_format_version并说明实际与期望版本，原件不被覆盖、转换或清理，不引导用户运行已退出的命令

### Requirement: 语义 Item 拆分不依赖工具调用是否存在

系统 SHALL 在 canonical 写入时将 assistant 顶层具有独立语义来源的思考、文本和媒体内容块分别表达为 Item，并使每次工具调用对应唯一 tool_call Item；同一块的多个流式 delta 不产生多个 Item。同内容是否伴随工具调用 MUST NOT 改变这些内容的语义粒度。payload_kind=structured_content 仍可承载单项富内容属性，不得作为已识别 thinking／text／image 多语义输出的整包容器。

一次 tool_result、唯一 user_input root、runtime notice 和 compaction summary SHALL 保留原业务原子性，内部 rich 属性或附件不因递归拆块而变成多次业务行为。单个 reasoning carrier 的签名、summary、密文与保护元数据属于同一来源的完整表达；不同安全视图不产生不同 Item。未知块沿原显式 extension／opaque 合同处理，不丢弃、stringify 或默认冒充文本。

单个 tool_call Item SHALL 只含一次声明；沿已有 payload 使用 `tool_calls` 时数组必须恰含该调用，不允许多个调用继续包在同一 canonical Item 的 tool_call／structured_content／extension 中。参数本身的批处理数组不递归拆成调用；Provider 原 wire 多调用数组在输入拆分、消息组重建边界保留。调用 Item 的 completed 状态表示声明完整，不代表工具已运行或成功。

#### Scenario: 伴随工具前后粒度相同
- **WHEN** 两份输入拥有相同的thinking、text、image有序块，其中一份额外携带工具调用
- **THEN** 两份输入的三个内容块都各有独立 Item，带工具的输入额外产生调用 Item；不在无工具分支退回多 Part 复合 Item

#### Scenario: 同一块持续流式追加
- **WHEN** 一个文本来源接收上千次 delta 后完成或中断
- **THEN** 只有对应的语义 draft 和终态 Item，不按 token、chunk、Markdown 段落数量增加 Item

#### Scenario: 复合工具结果和用户附件
- **WHEN** 一次工具返回文本与图片，或用户一次提交文本与多个附件
- **THEN** 保留一次真实回执和唯一用户 root，原工具关联、附件引用与顺序不变，不伪造额外调用结果或 Turn root

#### Scenario: 受保护思考
- **WHEN** 单个真实 reasoning carrier 同时提供可读摘要、签名和加密载荷
- **THEN** 原完整保护信息可用于协议还原，前端只取得授权安全视图；摘要、签名和密文不被计为三次独立思考

### Requirement: 工具拆分保留原声明批次与真实执行关联

系统 SHALL 复用原 owner、ModelCall、message_group_id 和 ProjectionGroup 显式成员关系表达同批工具声明；单成员沿其原 Item 来源。组 ordinal 计入全部语义成员，调用的原相对顺序由其中 tool_call 成员确定，不另建 batch ID、调用顺序表或第二套 Part 身份。相同 ModelCall 但不同原消息不得仅凭 ModelCall 合批，Provider 重复使用 call ID 时必须保留其原 ModelCall／owner 范围。完整协议重建 SHALL 按原声明顺序还原数组，不能按结果到达次序重排。

原消息组、前端活动组与执行流 MUST 保持各自边界；同一活动组、Turn或执行流不构成同批声明证据。Provider请求中的parallel_tool_calls等选项只保留原协议语义，不表示实际执行重叠，不因拆分Item而变更调度或配置。

流式调用片段 SHALL 沿原adapter提供的Provider调用来源累计到各自draft，以协议明确的原声明顺序冻结组成员；片段到达次序不决定调用顺序。Provider索引只作原协议来源，不能直接用作持久Item身份或组ordinal。来源尚不足以关联时沿原draft合同处理，不猜ID、补占位Item或提前宣布声明完整；独立调用的参数完整性与partial／invalid终态不互相替代。

消息组封存 SHALL 只约束原canonical组发布事务，不成为新的工具启动或结果发布屏障。原调度器已允许启动的调用，不得因本次拆分额外等待其它声明完整、整组持久提交或其它回执；原本要求完整模型响应的调度规则亦不得因此改为提前执行。不新增批次执行事务或第二套流式调度入口。

同批关系与执行重叠 SHALL 独立表达。不同原消息组或ModelCall的调用，在原执行owner确认的同一可比较执行范围内可以实际重叠；这种重叠不得反向改变声明分组、Provider数组还原或Item顺序。跨目标、工作区或不可比较执行流不得仅按时间数值交叠推断并行。

实际执行 SHALL 沿原 invocation／attempt owner 记录与调用 Item 配对，保留当前每个scoped call一个attempt的约束；跨ModelCall的重试不覆盖早先调用及结果，新声明保留自己的Item，不伪装成原调用的第二attempt。同一声明的镜像与重放不复制调用Item。执行起止、排队和状态由原执行事实表达，不能从组 ordinal、声明数量、call completed、ToolCall 声明流时间或 canonical created_at 推断。缺执行证据不补造成功、串行、并行或 queued；不能确认调用或 attempt 时保持原未知／待关联语义，不按工具名或物理邻接猜测。

#### Scenario: 多工具声明往返
- **WHEN** 原模型消息包含思考、文本和 tool_calls=[A,B]，B先返回结果
- **THEN** 每次调用为一个独立 Item，原组记录全部成员和A先于B的声明关系；重建仍为[A,B]，两个回执以各自真实调用／attempt配对，不按完成顺序改写声明或原历史坐标

#### Scenario: 拆分保持调用数量和独立参数
- **WHEN** 一条完整模型消息含reasoning、text和两次同名工具调用A、B，各有真实调用ID及不同参数
- **THEN** 原组含四个语义成员和两个单调用Item，重建恰好恢复两次调用及各自参数；重复流片段、声明镜像或B的回执不增加调用数，不按工具名合并A、B，也不递归拆分参数中的数组

#### Scenario: canonical边界拒绝未拆分的多调用Item
- **WHEN** 调用方绕过原codec，试图提交一个含两次有效调用的completed tool_call Item
- **THEN** 原canonical写入校验明确拒绝且不提交该非法Item；reader和前端不再临时拆解修复，不保留复合调用的第二种合法表达

#### Scenario: 多调用流式片段交错到达
- **WHEN** 原协议明确调用顺序为[A,B]，B的参数片段先到，后续A、B片段交错，其中A到流结束仍不完整
- **THEN** adapter沿各自真实来源累计，保留A先于B的声明关系；B的完整声明不补全A，A按原partial／invalid合同收敛，不生成按到达顺序排列的持久Item、虚构ID或额外调用

#### Scenario: 同批声明在不同调度下运行
- **WHEN** 两份等价[A,B]声明分别被执行为A结束后B启动和A／B运行区间重叠
- **THEN** 两份声明组与Item粒度一致，区别仅来自原执行owner的attempt证据，canonical拆分不改变调度或将数组顺序编码成依赖链
- **AND** Provider重建均保持原[A,B]及调用参数；原调度配置保持不变，不因拆成两个Item新增A结果到达后才接受B的限制，也不强制同时执行

#### Scenario: 执行早于声明组封存
- **WHEN** 原调度器已允许B开始执行，但同消息的A仍在累计参数，消息组尚未封存
- **THEN** B沿原执行入口继续，不因组size／ordinal尚未冻结而新增等待；A不被补全或强行启动，B的执行证据沿原来源传递，最终声明顺序仍按原协议冻结。若原调度器要求完整模型响应，则仍等待该条件，不以本变更开放提前执行

#### Scenario: 展示分组不合并原声明消息
- **WHEN** 同一ModelCall中的两条原消息分别声明[A,B]和[C]，且UI将它们放入同一活动组
- **THEN** 仍保留两个原消息组并分别重建调用数组；不能因活动组或执行流相同而声明A、B、C同批，parallel_tool_calls选项也不能替代真实执行证据

#### Scenario: 不同声明组的执行重叠
- **WHEN** 两个原消息组分别声明A和B，原执行owner记录的同一可比较范围内真实有限执行区间发生重叠
- **THEN** 两个调用可被解释为执行重叠，但保留各自原声明组、Item与调用身份；协议重建仍为两条原消息，不合并tool_calls数组

#### Scenario: 调用返回后台任务引用
- **WHEN** 调用A启动后台任务并返回真实任务引用，后台任务未结束时调用B开始
- **THEN** A的调用结果和attempt终态按原调用事实保留；后台任务沿自己的owner继续存在，其运行时长与结果不回写为A的调用时长或结果。A、B的声明分组及调用区间不能证明两个后台任务是否并行

#### Scenario: 重试及重复Provider调用ID
- **WHEN** 重试／回退后的不同ModelCall使用同一Provider call ID，或原call被重复通知第二个attempt
- **THEN** 跨ModelCall按真实scope和attempt区分，早期失败不被晚到结果覆盖；同call第二attempt保持原明确拒绝，不为展示放宽运行约束或创建重复声明Item

### Requirement: final 输出引用原有语义 Item

Turn finalization SHALL 沿真实最终输出消息组选择已有完成 assistant_output Item，final_item_id 指向该组内最后一个最终输出成员；该组其它最终输出内容沿显式组关系按顺序展示。最终回答可以含多个文本／媒体 Item，但 MUST NOT 为展示另写聚合文本 canonical Item、第二份持久 final 成员集合或 Part 级 final 身份。不同 ModelCall、工具和 reasoning 不因位置或正文相同混入最终回答；原失败、中断、未知和 completed_empty 合同保持。

#### Scenario: 多块最终回答
- **WHEN** 明确 finalization 的消息含文本A、图片和文本B
- **THEN** 按三个原 Item 展示同一回答，final_item_id 指向该组真实末输出成员，各内容保留自己的 Item ID；刷新、历史和实时都不漏A／图片或重复B

#### Scenario: 终态引用已提交原输出
- **WHEN** 原模型结束事件的消息已经由 checkpoint writer 提交，包含文本／媒体输出和可选受保护思考
- **THEN** 按原 message_id 与 canonical manifest 确认有序成员，终态只引用原输出，JSONL 正文与原 checkpoint 不因 final 展示追加或重写；原签名、密文、来源与请求用量保持
- **AND** 缺原 message_id、原消息不存在、含工具声明或当前 view 排除目标输出时明确拒绝，不取最近文本、不新建替代消息；重复终态不复制正文

#### Scenario: 摘要候选不覆盖最终来源
- **WHEN** 模型切换后产生原最终输出，随后只为压缩生成摘要候选
- **THEN** 最终来源及原输出块仍属于实际输出消息，摘要候选不覆盖它们，也不成为 final；消息、ChatResult 与等价 generations 载体保持相同原消息身份

#### Scenario: 无 Turn 的原输出收敛与中断裁决
- **WHEN** 无 Turn execution 已提交其可见完成输出，随后完成提交与中断请求竞争
- **THEN** 沿原 execution owner 事务裁决，完成只收敛已有输出与控制终态，不另写正文或 Turn final 字段；中断先接受则完成不得覆盖它，完成先提交则外层不得再取消原 Job

#### Scenario: 中间文本不是最终答案
- **WHEN** 较长中间文本之后出现另一明确 final 消息组
- **THEN** 只将原 finalization 指定的输出组作为最终回答，不按最后一段、长度、角色或 Part ordinal 猜测

### Requirement: 删除包含团队成员资格结算

存在未结团队任务时，Workspace SHALL 继续按同一删除准入规则提交目录删除。子 Thread 删除提交 SHALL 关闭该目标的团队工作登记和派发准入。Team owner SHALL 在提交后按持久删除回执核对精确目标和原操作身份，逐个取消删除范围内成员的未结任务，撤销其资格并发布带原操作身份的成员退出事件。范围外成员的任务及已发生的团队历史保持原状。

Thread 的删除收尾可独立完成。Team 在通知丢失或重启后 SHALL 从原持久回执恢复结算，重复处理同一删除不得再次取消任务或发布重复的成员退出事件。团队结算沿原删除操作执行。单独的「退出团队」仍保留原 Thread。删除整个 Session 时，协调者及其团队 SHALL 走既有会话整组结算。

#### Scenario: 删除仍有未结派发的团队成员

- **WHEN** 删除子 Thread 与向该成员派发新任务竞争，且派发先被接受
- **THEN** 目录先提交删除。即使团队结算暂时不可运行，Thread 仍能完成物理收尾。Team 随后由原回执取消该成员的未结任务并撤销资格，兄弟成员的工作继续

#### Scenario: 删除先于团队登记新任务

- **WHEN** 子 Thread 已提交逻辑删除，团队随后尝试为该成员登记一个待执行工作项，即使此次登记不会立即派发
- **THEN** 团队沿同一目标准入明确拒绝，目标没有新增工作项或派发

#### Scenario: 删除已结清工作的团队成员

- **WHEN** 用户删除已无未结团队工作的子 Thread
- **THEN** 原操作结算该成员资格与 Thread，订阅端接收目录及成员状态变化，团队已发生的记录保持可读

#### Scenario: 已提交删除的团队通知丢失

- **WHEN** 子 Thread 的删除回执已持久化，Team 未收到通知并随后恢复运行
- **THEN** Team 从同一回执完成任务取消与成员退出，再次对账时保持原结果

### Requirement: 工具 Item Fork 的缺失结果在请求投影中闭合

子分支的上下文 owner SHALL 在统一 ContextRequestPlan 与封存链路中，对仍被本次请求选中且有冻结缺失关系的每个继承调用生成一条确定性的请求专用回执。回执仅表达「分支截点尚无结果」，以该调用的稳定身份关联，沿当前 Provider 适配器复用正常的关联 ID 映射。真实已选结果保持原身份与正文。回执 SHALL 按目标协议放到对应 assistant tool-call group 的合法结果位置，在后继用户输入前完成配对。同组并发按原上下文顺序保留已选事实，目标协议所需的组内编排不得改写历史。对共享 carrier 仅投影已选的参数成员和必要受保护属性，未选成员不得进入请求。无法合法表达时明确失败。

请求专用回执及配对 SHALL 进入该子分支实际请求的封存和审计，沿现有封存详情和版本规则覆盖正文、身份、顺序及实际 wire bytes。同一请求重试使用已封存内容，后续组装从本地冻结关系确定性派生；压缩、历史定位和模型切换不从当前来源补读结果。回执不生成 canonical `tool_result`、工具执行证据、Transcript 气泡或工具统计，不触发调度或结算。普通配对校验 SHALL 继续拒绝未授权缺失、错误归属和孤立回执。保留真实调用或结果的请求预算选择也须保留其完整配对。

#### Scenario: 子分支首次请求与模型协议配对

- **WHEN** 子分支保留 B 的真实结果和 C 的冻结缺失结果，用户发出新问题
- **THEN** 实际 Provider 请求保留 B 的原回执，并为 C 发出同一调用身份的请求专用回执，在用户问题前完成合法配对
- **AND** Transcript、历史结果查询和执行审计中没有 C 的真实结果或新的工具 attempt

#### Scenario: 请求重试和子分支后续请求

- **WHEN** 请求已封存后重试，或者目标重启后重新组装选择同一继承调用的请求
- **THEN** 重试复用封存字节，后续组装再现相同回执语义和调用关联，不从来源查询 B 或 C 的后来结果，也不重复显示回执

### Requirement: 子 Thread 删除按精确作用域结算

Workspace SHALL 根据已授权的工作区范围、精确 `session_id + thread_id` 和当前目录状态确认删除。首次处理 SHALL 核对所属 Session 的可用状态版本和目标 Thread 的目录版本条件。归档 Thread 可以使用该目录管理动作，归档本身的对话与执行准入限制仍然生效。整个 Session 的删除继续使用既有子树操作，主 Thread 不可作为单独的删除目标。

删除 MUST 区分已受理、逻辑删除已提交以及清理已完成。稳定操作身份 MUST 绑定原精确目标及输入。已登记的同身份同输入请求 SHALL 返回该操作的进度或终局，包括未推进目录版本的失败。相同身份带不同输入 MUST 明确冲突。客户端 SHALL 能按原 Gateway、操作人、精确 Thread 和操作 ID 只读对账，覆盖尚未推进目录版本的拒绝；没有匹配回执时结果仍未知。明确失败后由用户用当前版本和新身份重试。

预检发现阻断时，SHALL 保留目标原可用状态、执行与绑定。目录提交 SHALL 将删除标记、目录版本和该操作的提交回执一并持久化，并对目标关闭新的业务读写及派发。提交后的收尾 SHALL 按原操作及精确目标恢复，待占用目标历史和资源的工作、租约及读写句柄结清后删除物理内容。仍待核实或失败的收尾 MUST 返回实际阶段，目标在提交后保持删除状态。工作区保留资源只移除目标关联，fork、附件和其他已提交引用沿原 owner 规则结算。共享前缀引用范围遵守「删除共享前缀来源须确认精确引用树」。已确认删除范围以外的 Thread、导航后代及其资源保留原状态。

目标 Thread 的归档、恢复、删除、来源保留登记与所属 Session 的可用状态变更 SHALL 沿既有目录准入串行。上级 Session 先提交删除时，后到的子 Thread 删除返回上级状态。子 Thread 先提交时，Session 删除沿原操作收敛该子 Thread 的未结收尾，再移除所属 Session 的目录和控制存储。

已受理的目标输入准备 SHALL 由 Job owner 沿原准入范围排空，即使准备尚未形成队列项或 Job。Job owner SHALL 按原删除记录的精确目标结算已持久化的队列项，包括尚未装载成内存 Job 的记录。独立删除、父 Session 接续和启动恢复 MUST 走同一队列结算入口。父接续只有在 Job owner 已在当前进程实际关闭并排空父范围时才能复用该结果。目录删除标记只关闭业务准入，不能作为队列已结清的依据。

目标正文订阅和有限消息流读取 SHALL 在同一准入边界校验逻辑可读性并登记读取占用。逻辑删除后新读 MUST 返回明确的删除冲突。消息流 owner SHALL 结束已有的目标服务端观察，等已受理的读取释放占用后继续同一操作。客户端接收或确认事件无需参与回收。目标流的文件和索引结清后，历史和附件引用由原 owner 结算，随后才能回收目标目录。

提交和只读补查 SHALL 沿 Gateway 的同一已认证操作人上下文执行。调用人私有回执限原身份查询，已提交的目录状态继续经既有目录事件交付。

目录提交后，删除 owner SHALL 依据原持久操作触发收尾。目录、实时或团队通知失败时，SHALL 报告通知故障，并继续原操作的收尾。进程重启时 SHALL 从该记录恢复，收尾无需等待通知送达或客户端重提请求。

#### Scenario: 子 Thread 在用户输入准备中被删除

- **WHEN** 目标已进入原 Job 准入范围，仍在准备 Composer 输入且尚未形成队列项，随后删除提交
- **THEN** 目标关闭新写入和派发，原操作等待目标已受理的准备结清后才回收文件，兄弟 Thread 仍可提交和执行

#### Scenario: 子 Thread 在正文观察和有限读取期间被删除

- **WHEN** 目标已有正文订阅和有限读取，另一个读取在尝试取得读取占用时与逻辑删除竞争
- **THEN** 删除前已受理的读取按原占用结清，删除提交后的读取取得删除冲突。消息流 owner 结束目标的服务端观察，并在占用释放后继续原操作。无需客户端重送或确认，兄弟 Thread 的读取和观察保持可用

#### Scenario: 单个子 Thread 删除中途重启

- **WHEN** 子 Thread 的逻辑删除已提交，仍待释放某个所属资源时进程重启，用户在另一端对账原请求
- **THEN** 原操作继续结算原目标并返回实际进度，目标不会恢复准入；其它 Thread 的工作和仍被引用的资源保持可用

#### Scenario: 目录隐藏目标后恢复尚未装载的队列项

- **WHEN** 子 Thread 仍有落盘的待发输入，逻辑删除刚提交便重启，启动恢复继续原子删除或由已登记的父删除接续
- **THEN** 普通目录和派发仍排除该目标，Job owner 按原删除记录找到并结算持久队列，输入不再派发；历史回收前可以核实目标队列已结清，原父子操作继续推进

#### Scenario: 删除提交后通知失败

- **WHEN** 子 Thread 的删除标记和回执已提交，随后目录、实时或团队通知发送失败
- **THEN** 原操作保留已提交状态、报告通知故障并继续收尾。受影响的订阅端通过既有恢复及补读取得权威状态，客户端无需重新提交删除

#### Scenario: 预检失败的原请求延迟重送

- **WHEN** 一次删除因业务阻断明确失败，目录版本未推进；用户结清阻断后，原请求因断线重送
- **THEN** 原请求仍得到原失败，目标继续保持原状态；用户可用当前版本和新操作身份重新确认删除

#### Scenario: 删除拒绝的首个响应丢失

- **WHEN** 目录版本冲突导致删除被拒绝，浏览器在收到响应前断开
- **THEN** 浏览器只读取得原操作的拒绝原因，保留该 Thread，并允许用户重新确认

#### Scenario: 删除子 Thread 与删除所属 Session 竞争

- **WHEN** 子 Thread 已提交逻辑删除，父 Session 的删除请求随后到达，而子 Thread 仍有未结收尾
- **THEN** Session 删除等待或恢复原收尾，保留恢复所需记录，随后才清理 Session；若 Session 先提交，则后到的子 Thread 请求取得明确的上级删除状态

### Requirement: 删除按精确目标结算已登记的业务绑定

子 Thread 删除 SHALL 由 Workspace 目录 owner 对已登记的绑定参与者发起预检与结算。参与者 MUST 使用删除的精确目标和操作身份，只查改自己负责的绑定。无绑定时 SHALL 直接完成该参与者检查。向目标新增或变更绑定、登记待执行工作或派发工作 MUST 与删除共享准入边界。全部参与者预检通过前，绑定与工作保持原状。无法核实阻断条件时 SHALL 返回具体领域失败，保留原 Thread 和全部绑定。提交后待完成的收尾沿原操作身份核对与重试。

会向目标 Thread 投递工作的上层模块 MUST 由原业务 owner 结算该绑定。仅观察 Thread 状态的订阅端 SHALL 经既有目录变更及补读获知目标已删除，删除流程无需等待其接收或确认。

依赖目标 Thread 历史的持久任务 SHALL 由原任务 owner 在回收该历史之前结算已受理的投递、执行进度和用量，并按原任务、运行及执行身份保存结果。能够核实时 SHALL 保留实际结果；无法核实时 MUST 记录真实阶段及原因，沿原恢复或阻断规则处理。目录不可见或路径缺失不能作为投递成功、未发生或已计账的依据。其它任务继续由原 worker 调度。

#### Scenario: 一个参与者可结算而另一个仍有阻断

- **WHEN** 同一子 Thread 有两项业务绑定，其中一项可以结算，另一项的 owner 返回前置阻断
- **THEN** 删除回执给出具体阻断，两个绑定均保留；处理后重新删除时，各参与者只结算该 Thread 的绑定

#### Scenario: 只读监视端在删除时离线

- **WHEN** 一个只读状态监视端离线期间，目标子 Thread 被删除
- **THEN** 删除按原操作完成；监视端恢复时通过原目录变更或补读获知目标已删除

#### Scenario: 持久任务已受理投递但尚未结算

- **WHEN** 持久任务的投递已受理，执行进度或用量尚待从目标历史核实，期间目标 Thread 提交删除
- **THEN** 原任务 owner 在回收历史前按原身份结算投递、进度和用量；无法核实时记录实际阶段和原因并进入既有恢复或阻断流程。重试复用原记录，其它任务继续调度

### Requirement: 删除共享前缀来源须确认精确引用树

已有子 Thread 删除命令 SHALL 沿同 Session 的持久前缀引用确定自身及所有直接和间接引用后代，包括已归档的后代。有引用后代且未确认时，Workspace SHALL 返回当前影响树，期间不登记逻辑删除或影响运行。无引用后代时，Workbench SHALL 直接提交，且不显示确认界面。删除范围只由有效前缀引用和现有删除目标决定。独立副本及范围以外的 Thread 保持原状态。主 Thread 随整个 Session 删除并沿用既有会话确认，内部前缀引用不得阻塞整 Session 删除。

Workbench SHALL 在现有删除确认界面按树状层级展示根及各引用后代的当前 Thread 名称。重名保留并按所在层级展示，界面以名称呈现节点，使用稳定身份绑定确认和操作。只有当前操作人能查看并删除全部目标时，后端才返回可确认的完整树。权限不足时整体拒绝，原因限于操作人有权查看的目录事实。取消确认不改变任何目标。确认 SHALL 绑定已展示的全部目标与引用关系，提交在原目录准入边界复核引用集合及每个目标的查看权限、删除权限和既有阻断。引用范围有变化时，后端 SHALL 返回新的权威结果，由用户重新发起删除，仍有可确认的引用后代时重新确认。任一目标被阻断时整体拒绝并在授权范围内返回具体目标与原因。

需要确认的响应 SHALL 是现有删除入口可对账的未提交结果，保留原请求身份和预览范围。确认使用新操作身份，引用同一已认证操作人和精确根目标的原预览回执。Workspace 从原回执取得已展示范围，并与当前引用树核对。客户端提交的节点列表或确认布尔值不能单独授权级联。相同操作身份重试或只读对账 MUST 使用原结果或原已提交操作进度，并按当前权限交付。无法查看原预览的全部目录节点时返回权限阻断，不生成新的预览或交付已失权详情。Workbench 在获得已提交回执或相应权威目录事件前 SHALL 保留全部目标的标签、草稿和可用状态，不能用确认响应、超时或暂时缺项推断已删除。

删除 owner SHALL 在同一次原目录事务内登记整组逻辑删除及持久操作回执，关闭精确范围的业务准入。所有目录内的参与者变更随该事务提交。组内任何提交步骤失败则回滚整组，目录外收尾与变更通知只在提交后开始。收尾按冻结范围恢复，沿原参与者结清工作、读取与绑定，并按照引用后代优先的顺序释放共享正文占用与回收目录。客户端沿既有事件和回执取得真实结果，物理收尾失败保留已提交范围及实际失败状态。

存在未结团队任务时，Workspace SHALL 继续按同一删除准入规则提交目录删除。Team owner SHALL 在提交后按持久删除回执核对精确目标和原操作身份，取消对应成员的未结任务并撤销其资格。团队结算与物理回收各自推进，范围外成员的工作及既有团队历史保持原状。

同一 Thread 只能有一个已受理删除操作负责结清。独立或其它级联删除已经提交但还在收尾时，后到的相交 Thread 删除 SHALL 返回已有收尾阻断，不为该目标建立第二次结算。已逻辑删除的引用方仍保护其必要数据，直到原操作确认已有读取释放并结清引用。整个 Session 的删除继续按原接续合同结清已提交操作。恢复只能使用原操作冻结的范围，不能用已隐藏的目录行反推剩余范围。

#### Scenario: 单独删除没有引用后代的子 Thread

- **WHEN** 用户对没有引用后代的子 Thread 触发删除
- **THEN** Workbench 直接提交，不弹出确认；独立副本和范围外的 Thread 继续可用

#### Scenario: 以名称确认多级引用删除

- **WHEN** 待删子 Thread 有直接和间接引用后代，其中有归档 Thread 或重复标题
- **THEN** 界面按名称及层级展示完整范围，取消保留全部目标，确认则一次提交该范围

#### Scenario: 引用变化或业务阻断保持整组

- **WHEN** 确认期间新增引用后代，或某个目标已有相交删除正在收尾等既有删除阻断
- **THEN** 本次操作不提交任何目标，分别返回新的确认范围或具体阻断。无需确认的删除命令与新引用竞争时也不得扩大范围后直接提交

#### Scenario: 引用树包含仍有未结任务的团队成员

- **WHEN** 用户确认删除的引用树包含仍有未结任务的团队成员
- **THEN** Workspace 按确认范围提交目录删除。Team 按同一已提交回执取消范围内每名成员的未结任务并撤销资格，范围外成员继续工作。团队通知延迟时，原删除操作仍能完成物理回收

#### Scenario: 逻辑提交后重启

- **WHEN** 级联操作已提交且部分后代已完成回收，随后进程重启
- **THEN** 原操作按冻结范围继续，未结目标仍不可用，所有目标结清后才报告完成，范围以外的 Thread 不受影响

#### Scenario: 确认必须对应原预览

- **WHEN** 确认引用另一棵树的预览，即使请求携带的节点列表恰好与当前引用树一致
- **THEN** 后端明确拒绝，目录、绑定及正文没有任何变化

#### Scenario: 组内提交失败回滚

- **WHEN** 合法确认在组内后一个成员写入删除标记或绑定变更时失败
- **THEN** 本次事务回滚同组已写变更，保留所有 Thread 的目录状态、绑定及正文，收尾任务不启动

#### Scenario: 确认范围存在不可见的后代

- **WHEN** 源 Thread 的实际引用树包含当前操作人无法查看的后代，或该权限在补读预览或确认提交前被撤销
- **THEN** 后端返回权限阻断，不交付可确认的部分树或被隐藏的目录详情，所有目标保留原状态

#### Scenario: 确认响应丢失或确认请求重送

- **WHEN** 首次需要确认的响应丢失，或已确认提交的响应丢失
- **THEN** 首种情况沿原请求补读预览，期间目录和标签保持原状。后者沿已确认操作补读原范围和实际收尾结果，重复请求不再次结算或扩张范围

#### Scenario: 删除引用方后仍在读取共享正文

- **WHEN** 另一个客户端已单独提交删除叶子 Thread，叶子还有已准入的继承正文读取，此时用户删除它引用的来源
- **THEN** 后到操作指出现有收尾阻断。叶子读完并由原操作释放引用后，用户可按新的实际范围发起来源删除，期间不回收仍被读取的正文
