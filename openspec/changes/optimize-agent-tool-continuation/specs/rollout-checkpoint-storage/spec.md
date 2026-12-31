## ADDED Requirements

### Requirement: 按可信提交范围隔离局部损坏

存储 SHALL 按已核验的 Thread、格式版本、提交范围与可见视图读取历史。单行解码、正文类型、目录引用或局部展示索引损坏时，报告缺口及原因，按后续可确认的边界继续。保留原始 JSONL、提交坐标、序号和业务关系，不拼接残片、不重新编号、不覆盖原件。故障只影响依赖缺失证据的读取、派发或写入。不能以内容可解析为理由提升未提交尾部、已隐藏记录或其他 Thread 的数据。

#### Scenario: 行损坏且仍有可用后缀

- **WHEN** 已提交区间中有非法 UTF-8、坏 JSON 或结构错误，下一条记录有可验证的定位、归属与视图成员关系
- **THEN** 逐条隔离损坏项，返回其后完好的记录。翻页游标跨越缺口仍能前进，连续坏行或整页损坏不造成死循环。缺口不算真实 Item。按原有位置追加时不得复用坏行身份或移动历史
- **AND** 若有不可信的追加边界、底层 I/O 失败或显式异版 envelope，拒绝受影响操作并说明原因，不将其当成可跳过的一条普通坏行

#### Scenario: 派生定位错误可重建

- **WHEN** SQLite 派生定位或预览指错记录，但原提交链、归属、成员关系及对应正文足以唯一确定正确值
- **THEN** 原 owner 只重建受影响的派生项，发布前在锁内复核同一版本、范围和身份，原子替换。并发分支切换、失败或中断不得覆盖新数据；无法确定时报告缺口，不返回误指的正文
- **AND** 不从 JSONL 物理顺序重建权威 Turn、分支、审批、准入、提交或授权，不因单行失败在启动时全量扫库

#### Scenario: 提交证据缺失

- **WHEN** 单一 Thread 的提交链、成员或权限无法核实，另一个 Thread 仍健康
- **THEN** 不信任受影响范围，不从损坏内容推断可见性或允许写入；不牵连无关 Thread、其他工作区或 Gateway。工作区全局目录损坏仍由目录原有恢复合同处理

### Requirement: 切点所需的来源及工具绑定独立保留

存储 MUST 沿原选择索引、检查点来源版本、激活及引用关系保存可达切点的来源身份、跟踪模式、冻结引用、逻辑应用位置与次序。普通请求正文或日志退役不得移除仍有消费者的基准、工具目录绑定、摘要来源、原文行坐标和历史标记。按变更共享相同版本，不能每次复制全部来源。普通绑定按归属、视图、原 assembly 与各自版本证据核验，禁止计算或保存整份 plan/request 摘要。资源、附件、传输和精确操作保留各自必要校验。

#### Scenario: 提交跨过精确切点

- **WHEN** 已提交到 100，原 owner 已接纳到 110，可信选点 103 及依赖尚在提交，写入器一次发布到 105
- **THEN** 捕获先固定来源、视图、方向及选点，在不占用写入所需锁的情况下等待对应范围，再核实原绑定。捕获以 103 为上界，不能把 104、105 作为可见成员，不等 110、后续工具或其他 Thread。依赖可位于更晚的物理位置
- **AND** 切点不可用、被撤权、等待取消或提交失败时不发布错误目标，不改选最新位置。用户工具卡仅在锚点已提交时可 Fork，展示序号不能代替稳定身份

#### Scenario: 回收与分支发布并发

- **WHEN** 后台退役完整请求且同时有未提交批次、共享后代、复制或传输、压缩候选、未结工具或精确重试使用某一版本
- **THEN** 从取得冻结范围到发布或取消，原 owner 持续保护最小依赖。发布后按目标引用归属交接，取消释放预留。共享后代沿现有删除确认范围处理，独立副本不再依赖来源。只有最后一项实际依赖释放后才可回收
- **AND** 重启、重复清理与删除竞争时不误删活跃依赖，不因保留历史锚点永久保留无引用的完整请求。普通 Item 缺少 hash 不影响读取或捕获

### Requirement: 后台消费者按同一业务提交范围恢复

系统 SHALL 以原 Thread 的 SQLite 提交链、已提交 JSONL 范围与对应业务 owner 的控制事实确认进度。普通图节点、历史展示、压缩观察、请求诊断不得另建可用于重放执行的进度账本。可用的历史索引和 Checkpoint 仅用于各自有效范围，二者落后、缺失或超前都不能改变权威提交位置。已接纳的业务写入仍按顺序收敛，只有可重建或可丢弃的后台工作可独立省略。

#### Scenario: 消费者处于不同进度时强退

- **WHEN** 已提交 A，B 的 JSONL 已写但事务未提交，C 仅在内存，D 正在等待 B 的提交事件，展示事件已可见，压缩观察或日志只处理到更早的记录
- **THEN** 恢复只承认已提交的 A 和独立提交的控制事实。最多落后一轮限制派发，B、C 两组未提交部分均可丢失，接收端未收到 D。展示事件与旧日志不能用来补写。按需恢复当前范围内可重建的索引或图起点，丢弃临时观察和诊断队列，无需追平所有消费者
- **AND** 在处理未提交尾部时再次中断，重开仍使用同一可信位置。新追加不能混入旧尾部、重复历史、覆盖已确认输入或绕过原副作用回执

### Requirement: 外部操作与异步历史分别按原提交证据恢复

系统 MUST 用原执行、模型调用、工具调用和实际外部操作身份关联必要证据。在外部动作可执行前保留其不可重复的准入事实，后续普通 Rollout 可异步记录结果。领域回执、消息流、工作台面板及模型实际采用各自具有不同含义。重启后只从对应 owner 取得可证明的结果，不从展示进度、日志、同名资源或缺失的工具结果推测成功或重发。沿已有记录和租约结算，不增加全局恢复表或启动全量扫描。

#### Scenario: 浏览器和 MCP 在确认前后强退

- **WHEN** 浏览器或 MCP 的调用在准入后尚未派发、远端可能已接收、结果已确认但尚未写入历史时分别强退
- **THEN** 按原操作识别未发出、结果未知和已有回执，不重做操作，不把仅有预留资格当成实际调用。重启丢失的运行句柄不从同名连接重建。操作未确认时保留原待核实事实，已确认时仅按原执行的合法关系结清
- **AND** MCP 未使用的未来资格由原 owner 按无调用、到期、作用域退出或对应完整工具结果提交等原规则释放。只在内存配对或看到 partial、incomplete 时不能冒充完整提交。兄弟调用、审批等待及实际操作占用分别核实

#### Scenario: 暂停、控制与任务回执分处不同提交位置

- **WHEN** 停止策略已发布新值，原控制已决定但尚未完成清理，或任务已投递而 ToolResult、用量和回传尚未全部落盘，随后连续两次重启
- **THEN** 只恢复原控制决定、任务定义版本、Run、实际派发与结算证据允许的工作。未领取项受原暂停门和当前资格约束。已领取及可能已执行的操作沿原身份对账，不用新配置解释原决定，不重复计量、开轮或回传

#### Scenario: 文件已发布或通道已发出时丢失本地结果

- **WHEN** 目标已发布部分文件，或平台已收到某一分段，原 Thread 在工具结果提交前退出，随后面板重连、来源离线或近期详情已回收
- **THEN** 原目标的交付凭据与分段回执优先。缺乏证明时显示待核实或未知，禁止重建传输、覆盖已发布路径或重发消息。来源保护按在途、继续资格及原 owner 的释放条件处理，不能靠长期保存原件、秘密或完整模型请求代替操作身份

## REMOVED Requirements

### Requirement: Rollout JSONL 只保存不可变消息

**Reason**: 同一 JSONL envelope 和兼容矩阵已有「Rollout JSONL 只保存当前格式的不可变语义 Item」维护，旧条款重复要求每项摘要。

**Migration**: 统一按当前语义 Item 要求登记版本，保留原格式拒绝、原件保护与既有受支持的维护入口。格式 4 语义 Item 已在主规格登记，本变更只更新该现有条款并移除一次旧消息条款。

## MODIFIED Requirements

### Requirement: JSONL 与 SQLite 提交边界一致

系统 SHALL 区分内存冻结、逻辑提交和 SQLite 事务。每个 Thread 的 `database_meta.committed_jsonl_offset` 是唯一已提交文件边界。一个 SQLite 事务可以原子发布多条有因果顺序的 `storage_commits`，每条记录本库 `commit_id`、种类、模式、主体、幂等键、起止 offset、记录数和 outcome。Item 目录与 `messages.commit_id` 指向实际产生该项的逻辑提交。

| `commit_kind` | `commit_mode` | 与逻辑提交一起发布的事实 |
| --- | --- | --- |
| `composer_received` | `metadata_only` | 待发输入、附件引用和队列位置，outcome 为空。接收本身不产生 Turn、执行或 canonical Item |
| `acceptance` | `item_bearing` | 用户或任务根、冻结输入与准入、Turn、初始执行及队列关联。重放取原事实，不重选旧通知或写通知消费占位 |
| `execution_admission` | `metadata_only` | 独立派生的冻结请求身份和输入依据，或原 Turn、任务根、前序执行与恢复执行的关联。outcome 为空，不重复创建根和 ingress。既存带首条 notice 的 `item_bearing` 准入只按原历史合同核验其唯一 notice 与执行关联 |
| `assembly_sealed` | `metadata_only` | 不可变 `ContextAssemblySnapshot`、所需引用和实际已知的准备状态 |
| `item_convergence` | `item_bearing` | 本次采用的补充输入或其他新 Item 及其关联 |
| `terminal_convergence` | 依本次新增 Item 决定 | 同一终态只提交一次。原子保存适用的 assembly、模型调用、执行、Turn 结论及 `final_item_id`。有新增项（含 partial）用 `item_bearing`，无新增项用 `metadata_only`，`completed_empty` 不造空项 |

同一事务的第一条 `jsonl_start_offset` 等于事务前的已提交边界，后续起点逐条接前一条 `jsonl_end_offset`。`metadata_only` 的首尾相等且 `jsonl_record_count=0`，`item_bearing` 覆盖其全部新增行，记录数为正。写入器可合并同步，但 MUST 在 SQLite 提交前将引用的全部新增 JSONL 字节同步到文件。提交链、末条终点对应的新边界、关联索引、视图、检查点及其 channel 和控制结论同成同败。仅写独立 pending 等不追加 Item 的事务不推进边界。读取以同一快照核对边界、提交链和文件范围，证据不一致时报告 commit-boundary conflict，停止受影响的写入和不可信读取。边界内单项异常按局部隔离处理，不为此全扫正文。

`(session_id, thread_id, commit_kind, subject_id, idempotency_key)` 唯一定位原逻辑提交。幂等重试核对原载荷、模式、结论、记录数及原区间，不以重试时的文件尾或合批方式重算身份。冲突必须拒绝。普通调用可先冻结、入队和派发，再按序持久化。明确要求精确重放时才在派发前持久化完整重放依据及 plan/request hash。输入、首次采用引导、审批和不可安全重复操作遵守「按业务边界等待写入」，不得为合批延后。

#### Scenario: 接收后采用引导时强退

- **WHEN** 补充消息已持久接收，准备请求时在同一事务登记 `assembly_sealed` 和带补充消息的 `item_convergence`，分别在 JSONL 同步后、SQLite 提交后但回执前强退
- **THEN** 提交前重开只见原待发项，未提交的请求与补充 Item 均不可见。提交后重开能以原身份查到两条连续记录和一次采用，已采用项不再排队。重试不新建 Turn、不追加第二份正文，也不能凭采用事实推断已发送或未发送
- **AND** 再测同一事务内两段非空追加之间有零长度记录，核对各自范围、目录归属与最终边界。任一段失败整批不可见，不能公布中间边界

#### Scenario: 未提交 JSONL 尾部

- **WHEN** 进程在 JSONL 写入后、SQLite 提交前崩溃
- **THEN** 启动恢复根据 `database_meta.committed_jsonl_offset` 忽略或截断未提交尾部，并保留此前已提交的 item、Turn、assembly 和 checkpoint 状态

#### Scenario: 空输出或失败的 terminal metadata-only commit

- **WHEN** Provider 空输出或执行失败、中断、丢失，且本次收敛没有新增 canonical Item
- **THEN** 系统仍以 `commit_kind=terminal_convergence`、`commit_mode=metadata_only` 原子保存 assembly、model-call、execution 和 Turn outcome，不推进 JSONL offset，不创建空 item；重复相同 commit idempotency key 只返回原结果

#### Scenario: 初始 seed/reference 内部准入不伪造 item

- **WHEN** 唯一 internal admission owner 接受没有 canonical 输入的独立派生执行
- **THEN** 同一 SQLite 事务以 `execution_admission`/`metadata_only` 保存真实 admission、execution 与冻结 request preimage，零 JSONL item且 offset 不变，不创建对话 Turn、accepted ingress 或 terminal outcome；同 subject/key 相同 preimage 返回原结果，不同 preimage 明确冲突，重启读取同一事实

#### Scenario: 仅发布通知不创建执行

- **WHEN** 业务只发布运行时通知，或重开既有带 notice 的内部准入历史
- **THEN** 新通知由原来源提交，不分配执行、任务根或队列项。旧记录按原关联只读核验，不把通知重投为新任务

#### Scenario: 旧封存事实与新写入隔离

- **WHEN** 受支持的历史请求曾记录通知消费，而系统继续接受新的任务
- **THEN** 旧请求和消费记录保留原身份、原序及仍留存的原字节。当前接收、准入、领取和封存不再写通知排除集合、确认或专用 transition，不使用旧事实作为新 Turn 的清理指令

#### Scenario: 任务根和恢复执行分别准入

- **WHEN** 首次接受非用户任务，或同一任务在可恢复边界申请新执行
- **THEN** 首次准入以一次 `acceptance`/`item_bearing` 原子发布任务根、Turn、队列和初始执行。恢复时原 owner 以一次 `execution_admission`/`metadata_only` 提交新执行、原 Turn 关联及队列位置，复用原任务根与冻结事实，不重复写根、用户 ingress 或原终态

#### Scenario: sealed 提交与终态提交分离

- **WHEN** 需要同步提交的 sealed assembly 已持久化但进程在 dispatch 前或 terminal convergence 前退出
- **THEN** 恢复保留原 sealed plan；只有能证明尚未交给传输层且原执行有续跑资格才允许继续，单独的 `dispatch_state=ready` 不构成证明；可能已交给传输层、缺少已提交完整模型 carrier 与同 owner checkpoint 完成证明的 call 必须按实际新增项以 `terminal_convergence` 记录 `unknown/execution_lost`，不得假设成功。只有满足 itemized identity requirement 的全部非终态 pending `send/read/wait` 证明条件时，才能续接原 checkpoint；不得仅凭 `unknown/dispatched` 字段推断模型完成或重新发出原 Provider request

#### Scenario: 异步派发先于任何本次记录

- **WHEN** 普通模型已经收到请求，后台尚未写入该次 assembly 或只提交了准备记录，此时进程崩溃
- **THEN** 仅采用可独立确认的已提交事实。原执行保留未知或中断结论，不重发、不伪造缺失的模型调用。可定位的已提交内容不被回退

#### Scenario: SQLite 提交后恢复

- **WHEN** SQLite 事务已经提交但进程随后崩溃
- **THEN** 系统根据已 fsync 的 JSONL 和 SQLite 提交记录恢复该批可用 canonical item，不得回退已提交的 Turn `final_item_id` 或 assembly outcome

#### Scenario: 任务接受事务中断
- **WHEN** 非用户任务根已追加而 acceptance 尚未提交，或已提交但生产者未收到回执
- **THEN** 前者只按原 committed offset 恢复；后者沿原幂等 key 取得同一个根、Turn、队列及初始执行，历史不出现半条任务

### Requirement: SQLite 保存完整 LangGraph checkpoint envelope 和逐 channel 状态

持久化运行态 checkpoint 时，系统 SHALL 在精确 SessionThread 的 `checkpoints` 保存 checkpoint_id、namespace、parent checkpoint、branch、view、commit、checkpoint version、timestamp、metadata、`versions_seen` 和 `pending_sends`。系统 SHALL 在 `checkpoint_channels` 为 `channel_values`、`channel_versions` 和 `updated_channels` 的并集保存每个 channel 一行。

`messages` channel 的行 SHALL 使用该 checkpoint 冻结的 canonical selection/view 指针，不保存完整 messages 数组；LangChain messages 仅由该 selection 投影生成，正常恢复不读取 v1 carrier；其它 channel SHALL 通过明确历史 owner、namespace、channel 与 version 的不可变正文引用保存序列化值、值状态、serializer、长度和 hash，checkpoint 保存完整逻辑快照所需的引用与 updated 顺序；仅新版本保存正文，未变化的大对象不重复序列化。checkpoint metadata、channel BLOB、`versions_seen` 和 `pending_sends` 都不得重复保存完整 messages 数组。

检查点使用各自的提交控制序号排序。只更新运行图且继承当前历史和消息选集时，检查点共享原冻结 view 和 messages 指针。结清且无活动引用的旧 checkpoint 可以由 checkpoint owner 退役运行态，继续保留历史坐标、固定消息选集和后续 Delta 恢复仍需的依赖。压缩前已退役的中间图节点与其父节点具有相同提交、历史选集、消息选集和上下文来源时，owner 可以在同一事务收拢父链。回退、Fork 和独立控制边界引用的节点以及其它 Delta 通道依赖继续保留。当前分支 head 与仍需恢复的运行态继续遵守完整 checkpoint 合同。

只供活动执行推进的中间状态可在内存合并。系统 MUST 保留可恢复暂停、审批、业务回执、分支切点、被引用父链和 pending writes 依赖的状态。活动执行能够直接取得尚未落盘的本次进度，冷恢复只使用可信提交范围内的可用记录，不从旧检查点自动重新触发可能已完成的操作。

丢失或损坏的普通进度检查点 MUST NOT 阻断其余历史和新执行。精确恢复原检查点、审批中任务和原执行自动续跑仍需完整证据。缺失时拒绝对应恢复操作，并允许用户按可用事实新建执行起点。不得静默退回旧执行点覆盖新事实。

#### Scenario: 活动图只追加当前工具组

- **WHEN** 同一执行在已核验的父视图后追加工具调用与乱序结果，图中只需当前组，后台写入仍落后
- **THEN** Saver 复用不变的父选集和已确认成员，只处理变化范围，不为追加重建全历史消息索引。图的临时消息范围不能覆盖历史选集、隐藏父视图之外的合法新增成员或复活已排除成员。未采用的片段不得在 checkpoint 或 pending writes 中形成可执行消息。原流截断仍保留已采用调用及配对证据，图恢复不得重新执行已结算或效果未知的操作
- **AND** 在冷恢复、审批恢复、Fork、压缩或切换视图后，分别对照完整投影的成员、次序、来源、权限和工具配对。覆盖同 ID 替换、删除后再加、清空、Overwrite、父链不连续及前驱被替换。不能证明纯追加时按原语义重建受影响范围，缺失必要依赖时明确失败

#### Scenario: 检查点引用缺失

- **WHEN** 最新检查点依赖的非消息 channel 正文缺失或所有普通检查点不可读，原提交和可见消息仍可核验
- **THEN** 精确读取原检查点明确失败。普通查看和新请求仍保留合法的后续历史，按当前授权构造新起点，不重做旧任务、恢复挂起发送或跳过审批

#### Scenario: 暂停门与可恢复执行进度分别提交

- **WHEN** 暂停已关闭 Thread 领取，工具结果仍在写入，在安全点之前、到达安全点但必要检查点尚未提交、检查点提交后分别强退
- **THEN** 按原控制记录恢复暂停门、待发顺序及输入身份。领取关闭或进程内静止均不能证明精确恢复点已保存。只有依赖的结果、来源、审批和检查点全部提交后才可承诺从该点恢复
- **AND** 用户显式继续时按原暂停与执行事实决定是否可恢复。原执行丢失时只允许沿既有继续合同从可信前缀创建后续执行，说明缺失或未知范围，禁止重发可能已送达的请求或重做副作用。未确认的操作仍按原资格阻挡相关工作。继续提交后回执丢失只核对原结果，不创建重复执行

#### Scenario: 检查点写入落后

- **WHEN** 一次工具循环已推进到下一请求，但最后持久检查点仍在上一工具开始前
- **THEN** 正常续跑无须等待读回。崩溃恢复核对提交顺序和副作用回执，仅凭该检查点不能再执行工具。最终发布的检查点不包含悬空引用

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

运行态未退役时，系统 SHALL 在原 Thread 的 SQLite 中按 namespace、checkpoint、task_path、task_id、write_index 和 channel 恢复写入。每个槽位保存 serializer、值 BLOB、长度和 hash。`messages` 的值可以是完整暂存或原有的带版本引用信封。信封按自身编码校验，另保留原写入的 serializer、长度和 hash 用于幂等核对。引用必须还原整条写入的消息类型、容器、顺序、删除及 Overwrite 语义，元数据差异不得夹带正文。不能把尚在内存或另一未提交事务中的消息当作可靠来源。

#### Scenario: 恢复 pending writes

- **WHEN** checkpoint 存在尚未合并的 pending writes
- **THEN** `get_tuple` 和对应异步接口按 LangGraph 的 parent checkpoint 合同与原任务路径、任务 ID、槽位顺序返回各通道原值。完整暂存和引用形态返回相同结果，不能跨 namespace 解析

#### Scenario: 同一事务直接提交待恢复消息引用

- **WHEN** `pending_writes.messages` 整组可由已提交或本事务一起发布的正式消息无损还原，归属、命名空间、消息身份、版本和顺序均已核实
- **THEN** 直接写引用，不先插入完整正文再改写。原槽位相同写入跨两种表示重试均幂等，同批或后续同键异载荷必须拒绝，不能只保留最后一次写入。控制槽仍按原更新规则处理
- **AND** 在 JSONL 同步后、SQLite 提交前强退不得留下悬空引用。提交后强退，在退役前可重开父检查点的待恢复写入与子检查点历史，已完成工具不重复执行

#### Scenario: 暂存先于正式消息提交

- **WHEN** 到达独立提交边界时正式消息尚未发布，或并行工具、同 ID 替换等导致整组只有部分成员可准确定位
- **THEN** 在原边界保存完整写入，不等待下一检查点凑批，不改变暂停、审批、不可重复操作及其他通道的提交时机。后续仅在可完整核实时原子转为引用。转换回滚或强退仍可读取原暂存，不按 ID 选最新正文
- **AND** 损坏、越权或版本冲突必须明确报告，保留恢复证据。Fork 导入的 pending 只供历史核验，不能在目标执行

#### Scenario: 回收已应用的历史消息写入

- **WHEN** Thread 已结算且没有暂停或待采用的上下文切换，一条已发布的消息写入已有同 namespace 的已提交子 checkpoint，所属 checkpoint 已离开所有分支 head 且没有有效保留引用
- **THEN** 后台维护可删除该条历史增量，保留原 checkpoint 身份、冻结选集、当前运行恢复和历史分页所用的视图。删除引用不能释放仍被其他写入、历史或分支需要的正文

### Requirement: Sealed ContextAssemblySnapshot 与 canonical commit 具有明确边界

系统 SHALL 在 Provider dispatch 前通过 `RolloutCheckpointSaver` 在内存中冻结 `ContextAssemblySnapshot`，按业务边界有序提交；其 plan、canonical/request-only refs、适用的来源证据、tool-set snapshot 不可变。普通调用（含普通重试）必须保留冻结的 `seal_binding`，`context_assemblies.plan_hash` 和 `request_hash` 均为 NULL，禁止用占位值、其它字段或后台补算保存整份摘要。只有明确承诺精确重放的请求才生成这对摘要，并在派发前与可验证的原输入一并提交。既有精确证据按原合同保留并核验，`hash_algorithm` 与已生成的摘要不可变。缺少任一必要证据时必须拒绝精确重放，不得降为普通请求继续派发。采用缓存保持型 source overlay 时，snapshot 还必须保存 `history_view_revision`、`source_overlay_epoch`、base source revision/reference、按序 delta references、target/materialized revision、materialization reason 和 overlay hash；这些引用必须能在重启后恢复 base→delta 链，而不能依赖重新读取当前文件。`plan_hash` 使用固定 `context-plan-hash:v2` 的 provider-neutral JCS preimage，`request_hash` 使用具体 projector/provider profile 的规范化 request serialization；provider request ID、时间、认证、transport headers 和 retry identity 不得进入 hash。assembly 的 completed、completed_empty、failed、interrupted、unknown outcome 与 canonical item/Turn finalization 必须遵守 JSONL fsync 后 SQLite terminal convergence 的提交边界；detail store 缺失不得让 reader 伪造成功或阻塞已提交 canonical history 的恢复。业务层和 projector 只能消费 Saver 提供的本次执行内存冻结视图或已提交 plan/snapshot，不得直接扫描 RolloutStorage、AppendWriter 或内部 context reader。

本存储合同采用一个显式的 selection source union：`ContextRef.ref_type` 仍只允许 `canonical_item | request_only`，`ContextSelectionEntry.ref` 在非工具选择时恰为一个 `ContextRef`；`selection_kind=tool_set` 时恰为一个独立 `ToolSetRef`，不能把 `tool_set` 加入 `ContextRef` 的枚举。`ToolSetRef` 必须序列化为 `ref_type=tool_set`、`ref_id=tool_set_snapshot_id`、`plan_id`、seal 后非空的 `assembly_id`、非空 `source_revision`、`tool_set_schema`、`tool_set_schema_version`、`tool_policy_version`、逻辑 `content_length`、恰一个 `content_hash`、`protection=public|redacted|protected` 和 `availability=available|unavailable|forbidden|expired`；其 hash/length 覆盖 `{ "tool_set_schema":"tool-set-ref", "tool_set_schema_version":"v1", "tools":<按稳定 tool_id 排序的 schema/config entries>, "tool_policy":<规范 policy>, "tool_policy_version":"v1" }` 的 `sha256:jcs:v1` RFC 8785 JCS UTF-8 bytes，protected registry 保留内部 hash。manifest 的 `tool_policy` 和各版本字段必须与 ToolSetRef 逐字段绑定，不能由 projector 临时补入。unsealed plan 的 tool-set registry 允许 `assembly_id=NULL`，但不得生成 selection/`plan_ordinal`；seal 后 `ToolSetRef` 必须解析到同一 `(session_id, thread_id, plan_id)` 的 `tool_set_snapshot_id`，并以 `assembly_id` 绑定到冻结 selection。工具选择与其它 source 共用 assembly 内唯一 `plan_ordinal`，但不占 item catalog、Turn item sequence 或 `contribution_ordinal`。

optional omission 的 selection `ref` 仍使用 `ref_type=tool_set`/`ref_id=tool_set_snapshot_id` 的 tagged identity stub，不要求在不可用时把完整 ToolSetRef manifest 字段补入 entry；它只保留 `plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 identity。只有 `included=true` 的 ToolSetRef 才必须完成 manifest 全字段校验，并在要求整份摘要时进入 hash preimage；omitted tool-set 不进入 Provider tools，也不以当前 registry 或空 tools 替代。

所有请求在 seal/restore/replay 时都必须先校验 included ToolSetRef 与 manifest。不可解析、不可用或逐字段不一致分别报告 `source-mismatch`/`detail-unavailable`，不得 fallback 到当前 registry 或空 tools。

精确重放所用的 `plan_hash` 的 provider-neutral preimage 必须显式含有选自 `ContextRequestPlan.tool_set_refs[]` 的 `tool_set_refs[]`，按 `tool_set_snapshot_id` 做 registry 稳定排序，并在同一 preimage 中保留按 `plan_ordinal` 排序的 selection。每个 included 条目必须含 snapshot id、source revision、manifest `content_length`、恰一个 `content_hash`、`tool_set_schema`/`tool_set_schema_version`、`tool_policy_version` 和同一 manifest 的规范 `tool_policy`；manifest 内 tools 按稳定 `tool_id` 排序。工具 schema/config、policy、schema version 或 source revision 的变化必须改变 `plan_hash`，不得只比较笼统 logical tool contract hash。通过 manifest 校验后还必须比较精确证据中的 `plan_hash`，preimage 不一致报告 `plan-hash-mismatch` 并拒绝派发。相同 manifest 在不同 provider 间保持相同 `plan_hash`，provider-specific tool encoding 只可导致不同 `request_hash`；同 projector 的 request hash mismatch 禁止 exact replay。

`ToolSetRef`的上述schema/config entries仅允许Provider可见直接工具和始终存在、名称/schema/description固定的`invoke_extension_tool`信封。扩展目标目录的name/schema/policy、MCP连接generation不得写入ToolSetRef，也不得因内层目录revision变化产生新的ToolSetRef。每次model-call assembly另存typed `ExtensionCatalogBindingRef`：精确owner/thread、Execution/ModelCall activation snapshot、catalog semantic revision/hash、对应MCP指引source revision、effective boundary、稳定target/schema identity、server generation验证ref、policy revision与受保护catalog snapshot/detail ref。该ref与同一次seal的指引选择原子绑定，不能只更新一侧；物理endpoint、credential与瞬时连接实例ID不得作为业务identity或模型可见字段。connection generation lease在实际调用期间由MCP owner持有，冷历史仅保留验证ref而不恢复连接。

ExtensionCatalogBindingRef使用独立的`extension_dispatch_binding_hash`（版本化RFC8785语义preimage）校验catalog revision、target/schema集合及绑定的指引revision，不混进既有`context-plan-hash:v2`或仅描述Provider wire bytes的`request_hash`。内层目录变化可产生新的assembly binding和独立hash，但只要Provider可见ToolSetRef和已提交wire context前缀未变化，就不能制造`toolset_changed` epoch；若指引delta进入plan，精确重放的plan hash随之变化。restore/retry必须核对原有序选择、来源版本及独立dispatch binding hash，精确重放另验plan/request hash，缺失报`extension-catalog-unavailable`并拒绝dispatch/继续调用，不使用当前目录、当前同名target或空目录回退。fork生成target-local operational ref并保留source lineage/已sealed历史，不复制活连接句柄。request-only binding不计入Turn item统计；指引若实际作为canonical ambient item提交，则只按其唯一canonical identity计数规则处理，不从binding或DOM推断。

#### Scenario: 扩展目录变化只改变独立dispatch binding

- **WHEN** 两份相邻assembly的Provider可见直接工具/信封及已提交wire前缀相同，但后一份按激活边界选中了新的MCP目录
- **THEN** 两份ToolSetRef manifest和prefix epoch保持相同，后一份另存新的ExtensionCatalogBindingRef与`extension_dispatch_binding_hash`；若MCP指引产生delta，它只追加为独立user-role source item；restore分别校验当时的binding，不按当前目录回填

#### Scenario: assembly 写入失败

- **WHEN** 明确要求派发前持久化的 assembly 或必要 provenance metadata 写入失败
- **THEN** 系统不发起 Provider request，并返回明确的 assembly persistence error

#### Scenario: Provider 调用后进程退出

- **WHEN** Provider 已收到 request，但没有已提交完整 canonical carrier 与精确 pending-tools checkpoint 的同 owner 完成证明
- **THEN** 重启将已知 model call/assembly 或其所属执行标记为 `unknown`/`execution_lost`，未提交 JSONL item 不对 reader 可见

#### Scenario: 普通封存不产生整份摘要

- **WHEN** 普通请求或普通重试采用工具清单，写入器提交后重启读取该 assembly
- **THEN** 派发前、后台提交及恢复时均不计算整份 plan/request 摘要，两列均为 NULL，按原绑定、选集与来源证据核验，不能据此精确重放
- **AND** 工具清单变化仍须创建新的 ToolSetRef/plan，旧绑定与所提供的 manifest 不一致时拒绝派发，不使用当前 registry 或空 tools 替代

#### Scenario: 跨 provider hash 可比

- **WHEN** 同一个承诺精确重放的 committed plan 使用相同的 active selection 和 ToolSetRef manifest 被不同 provider projector 编译
- **THEN** assembly 保持相同的 `plan_hash`，其 preimage 包含完整 `tool_set_refs[]` manifest identity；各自生成 projector/provider-specific `request_hash`，同一 projector 的 hash mismatch 必须阻止 exact replay

#### Scenario: 工具 manifest 变化阻止旧 plan replay

- **WHEN** 承诺精确重放的请求所用的 tool schema/config、tool policy、manifest schema version 或工具 registry source revision 变化
- **THEN** 必须创建新的 ToolSetRef/plan 并得到新的 `plan_hash`；旧 plan restore/replay 返回 `plan-hash-mismatch` 或 `source-mismatch`，不得用当前 registry、空 tools 或旧 logical tool contract hash 继续 dispatch

#### Scenario: tool_set contribution 不代表工具定义

- **WHEN** storage 收到 `ContextContribution.contribution_kind=tool_set`
- **THEN** 返回 `contribution-kind-unsupported`，或在 legacy ingress 中仅写入 quarantine/report；不得产生 ToolSetSnapshot、ToolSetRef 或 Provider tool definitions

#### Scenario: storage hash 使用 RFC 8785

- **WHEN** storage 按独立合同为受保护的 Item 正文、精确重放的 ContextRequestPlan 或 request、migration identity 生成 `sha256:jcs:v1`
- **THEN** 使用真正 RFC 8785 JCS 的 UTF-16 code-unit key ordering、ECMAScript/IEEE-754 有限数字规范化和无空白 UTF-8 bytes；`json.dumps(sort_keys=True)`、语言默认 key ordering、NaN/Infinity 或 code-point-only ordering 不能作为实现
- **AND** content/plan/idempotency preimage schema/version 与跨语言 golden vectors 固定，provider request ID、时间、认证、transport header 和 retry identity 排除

#### Scenario: required detail 是 dispatch 硬门槛

- **WHEN** `required_detail=true` 但 detail 为 NULL、缺失、不可读、保护级别不满足，或 source revision/content hash/length 不匹配
- **THEN** 输入冻结失败并返回 `detail-unavailable`、`source-mismatch` 或 security error，不产生 ready assembly，Provider request 不发出；只有 optional detail 才能带显式 loss seal

#### Scenario: optional omission 不占用正文完整性绑定

- **WHEN** optional request-only detail、canonical item 或 ToolSetRef 在 seal 时不可用、不可读、过期或完整性校验失败
- **THEN** storage 可以提交 `included=false` 的 sealed selection entry，并保留 tagged ref、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 source identity；`detail_ref`、`content_length`、hash token、`contribution_ordinal` 不分配或写为 NULL，已知 metadata 必须与对应 manifest 一致
- **AND** restore/history 保留 omission metadata 但不读取当前 source、canonical 正文或 detail；Provider 不生成对应的 message/tool definition/空 tools；required source 的同一情况必须拒绝 seal/dispatch

#### Scenario: snapshot 恢复校验正文和顺序

- **WHEN** 重启后从冻结清单恢复 canonical/request-only refs 与 source overlay
- **THEN** Saver 对 `included=true` 的 ref/contribution 重新校验稳定身份及逻辑 `content_length`，按该类型的独立来源合同核验适用的 `source_revision` 和 `content_hash`，request-only 再校验同 assembly 的 `detail_ref`，contribution-backed entry 再校验 `contribution_ordinal`，并按持久的 `selection.plan_ordinal` 恢复顺序；`included=false` 的 optional omission 只校验 tagged ref、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和已保存的 source identity（若有则必须与 manifest 一致），不分配/读取 detail、正文 hash/length 或 contribution ordinal。覆盖、缺失或错误 source 返回 `source-mismatch`/`detail-unavailable`，不得静默 loss 或发送错误正文

### Requirement: selection_kind 与 ref_type 的兼容矩阵必须唯一登记且被存储消费

本 requirement MUST NOT 登记第二份 `selection_kind` 与 tagged-union `ref` 兼容矩阵；唯一权威登记是 `itemized-rollout-context` 主规范的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」。存储 SHALL 在 source lookup、detail 解析和 restore/projector 之前按该权威矩阵校验 `ContextSelectionEntry.selection_kind` 与 tagged-union `ref`；included 与 omitted entry 都必须满足同一 tag/type 关系。矩阵外组合必须返回 `plan-order-integrity`，不能由存储根据 payload、wire role、`ref_id` 或 registry 猜测生命周期。

`ContextRef.ref_id` 仍是 canonical `item_id` 或 request-only 的稳定逻辑 alias（普通 request-only 通常等于其 `contribution_id`，亦可为 producer 声明 source alias；overlay 为 overlay alias）；普通 included request-only 若非 contribution-backed，只通过同 assembly 的 `detail_ref`/source manifest 读取正文并校验 source revision、length/hash；included 且 contribution-backed 的 request-only/overlay 才必须用非空 `selection.contribution_id` + `contribution_ordinal` 唯一读取同一 `(session_id, thread_id, plan_id)` 的 contribution manifest/body，再校验 detail、source revision、length/hash 与 ordinal，overlay 本身必须 contribution-backed。canonical/tool_set entry（包括 omitted）的 contribution_id/ordinal/detail_ref 必须 NULL；只有 omitted request-only/overlay entry 可保留已有且与同一 manifest 一致的 contribution_id，不得新分配 contribution_id/ordinal 或读取正文/detail，没有既有映射则为 NULL。omitted entry 仍必须保留矩阵规定的 tag/type，正文和 contribution/detail binding 可 NULL/未分配，已知 metadata 必须与 manifest 一致；required omission/detail failure 拒绝 seal/dispatch。restore、history 与 Provider/LangChain projector 对 omitted entry 只保留 omission/loss，并分别跳过正文、detail、overlay 应用或 tools。

#### Scenario: 重启保持 base 到 delta 顺序

- **WHEN** 已持久化的 assembly 含 canonical history、request-only contribution 和 A base→B delta，进程在 dispatch 前后重启
- **THEN** 恢复的 `plan_ordinal`/`contribution_ordinal` 与原 snapshot 完全一致，三种 projector 产生相同的 source selection/order；history view 改变只重新选择 plan，不重写既有 ordinal

#### Scenario: detail 路径隔离与默认正文脱敏

- **WHEN** detail store 写入或读取敏感 detail，或请求路径的任一父组件是 symlink/realpath 越界
- **THEN** detail owner 只保存一份精确正文并校验 hash/length/source/typed owner，默认 history/API 脱敏；root/write/read 都拒绝父级 symlink 和 containment 越界，availability/loss 显式写入 assembly，不生成独立密文或密钥

### Requirement: 消息追加不得通过流式重复造成 O(n²)

系统 SHALL 在稳定的 canonical Item 完成后追加一次对应 canonical record。流式 assistant output、reasoning content part 和逐步组装的工具参数在完成前不得每个 chunk 追加一份完整 item；未提交的流式内容可以在崩溃时丢失，但已提交 item 不得被覆盖。应用唯一的当前格式 writer。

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

系统 SHALL 使用单个 `index.sqlite` 保存冻结的当前格式5 `rollout_format_version` 和 SQLite schema version、canonical item catalog、权威 Turn/Execution/ModelCall lineage、工具投影、reasoning 投影、checkpoint、branch、context view、assembly outcome、fork 来源、retention、`storage_commits` 和提交状态；未发布 v1/v2 canonical 离线转换及专用 staging/report 已退出支持，旧 source coordinate/offset 不作为当前运行时输入。`TurnRecord` 至少保存 `turn_id`、owner-thread-global `turn_ordinal`、`accepted_ingress_id`、`acceptance_idempotency_key`、`root_input_item_id`、`initial_execution_id`、`last_execution_id?`、`final_item_id?`、status 和 origin `source_branch_id`。SQLite 不得被定义为可以仅从 JSONL 重建完整控制状态的缓存。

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

- **WHEN** `PRAGMA integrity_check` 确认权威状态已损坏，或读取关键 Turn/view/assembly 控制事实失败
- **THEN** 受影响的 Thread 进入 `recovery_required` 并按原维护入口核对备份恢复；仅派生索引缺失时按局部隔离规则处理，不得仅扫描 JSONL 伪造 branch、checkpoint、Turn root 或 context view

#### Scenario: 核心字段集中定义

- **WHEN** 业务代码需要读写 item catalog、Turn、checkpoint、view、branch、assembly 或 storage commit
- **THEN** 操作通过统一数据库层和集中 schema/领域类型执行，必需核心字段及约束由其权威 owner 定义，不在业务模块散落另一套表名、SQL 参数或自由扩展字段决策

### Requirement: SQLite 能按 offset 快速定位消息

系统 SHALL 在当前格式5的 `item_catalog` 保存物理 sequence、稳定 identity、可选 `turn_id`、`semantic_kind`/`payload_kind`、status、JSONL offset/length、logical `payload_length`、适用的独立来源标识和 commit_id，并为 `(turn_id, item_sequence)`、Turn root、view logical ordinal、`wire_role`/`semantic_kind` 和 checkpoint view 建立索引。原 Item catalog／projection 与 view membership MUST 提供每个 `expandable_activity` 逻辑 Item 的 item_id、物理 sequence/offset reference、producer/tool relation、created time 和相邻计数成员 elapsed；不另建 turn_item_projection、Part 轮廓或第二索引；首项elapsed基于Turn acceptance/root，Turn duration基于terminal时间。`item_count`必须由同revision投影成员计数，不能由`last_item_sequence - first_item_sequence`、JSONL首尾区间、物理邻接或DOM容器数量推导；聚合tool summary与重复carrier不能建立额外成员，显式Turn-member compaction summary必须建立一个成员，时间缺失/倒退或revision不一致必须显式失败。busy thread的queued root可与旧execution后续item物理交错，因此Turn成员不要求形成连续sequence。旧 message-line 坐标不进入正常 history/Provider/checkpoint/runtime，不保留 staging/report 或兼容 fallback。当前 `messages` 的 checkpoint 消息组 locator 继续由原 writer 维护，不与旧 message-line artifact 混同。`payload_length` 是按 payload schema 编码的正文 bytes，不是 JSONL line length；`canonical_history` 的 `ContextRef.content_length` 在持久历史中从该字段取得并与对应记录身份及正文长度核对；当前活动尾部沿用同口径冻结信息，request-only/overlay 必须来自同一 assembly 的 sealed detail/contribution source manifest，`tool_set` 必须来自同一 plan/assembly 的 ToolSetSnapshot manifest；三者都不能使用 JSONL offset/length 或 wire message 长度替代。读取单个 Turn 或窗口时不得从 JSONL 文件头线性扫描到目标。

#### Scenario: 小型摘要引用指向大型输出

- **WHEN** 摘要描述符可放入小型记录读取预算，但引用的输出或包装后的实际正文超过预算
- **THEN** `payload_length` 和 `ContextRef.content_length` 仍核对该 Item 按 schema 编码的载荷字节，各依赖按自己的长度核验。projection 只取有界展示信息，禁止按描述符大小隐式展开大正文。显式详情按实际读取和返回量执行单项、Turn 和响应限制，超限明确标记
- **AND** 模型预算与压缩适用性使用完整重建后的实际投影，不能把引用长度当作输入成本，也不得把截断预览送给模型。原文定位、分页和上下文标记保持同一逻辑成员

#### Scenario: 读取中间 Turn

- **WHEN** 调用方请求游标附近的 Turn
- **THEN** 系统先通过`context_view_turns`、`TurnRecord.root_input_item_id`和该Turn的显式逻辑membership/projection找到有序成员，再只读取这些成员命中的item offset/length；不得把first/last sequence之间的其它Turn或ambient item吸收进来

#### Scenario: 快速找到 Turn 开头

- **WHEN** 调用方需要加载或解析一个 `turn_id`
- **THEN** 系统直接读取 `TurnRecord.root_input_item_id`/sequence，不根据第一个 wire role、首个物理 item 或 `MIN(item_sequence)` 猜测 Turn root

#### Scenario: 读取大型工具结果摘要

- **WHEN** 调用方只请求工具名称和状态
- **THEN** 系统从 SQLite tool projection 返回摘要，不打开大型 tool result JSONL 正文

### Requirement: canonical carrier 与工具调用顺序必须可无损恢复

格式5以独立的语义 Item 保存 canonical 正文；保留 provider carrier 所需的类型、关联和顺序。普通不可变 payload 在接纳时冻结，以原作用域、Item ID、序号和类型等绑定；不生成 Item 摘要。SQLite 通过 Item locator 记录对应 JSONL 字节范围，按正文详情需求有界读取并校验记录，不另建通用 `item_parts` 索引。

格式5 SHALL 将标准化正文和 provider item identity 归一到 canonical `assistant_output`／`reasoning` Item，LangChain projector 按原顺序恢复相应 `AIMessage`。`AIMessage.tool_calls` 的执行语义由独立 `tool_call` Item 表达；`ToolMessage` 由 `tool_result` Item 和 `tool_call_id` 投影生成。 `tool_invocation_id`、`tool_call_id`、`tool_attempt_id` 在所属 SessionThread owner namespace 内唯一；一个 logical invocation 可以有多个 retry/resume call attempt，一个 call attempt 至多一个 tool attempt，一个 tool attempt 至多一个已提交 result，旧 attempt 通过 `retry_of`/`resumes` 保持不可变。只有 active lineage 中成功 completed 且未 superseded 的 result 可以作为 replay input。SQLite SHALL 通过稳定 Item identity 定位内容，沿 view 的逻辑序号恢复顺序。

#### Scenario: 一个 assistant 同时包含多种 content carrier 和工具调用

- **WHEN** provider 返回 reasoning、summary、thinking、redacted thinking、text 和两个 tool call
- **THEN** canonical history 保留对应 Item 的来源顺序和 tool identity；LangChain full projection 可以生成合法的一个或多个 `AIMessage` 与关联 `ToolMessage`，但不把 `assistant_text` 当作 canonical item

#### Scenario: 工具卡片合并不改变 canonical 顺序

- **WHEN** 一个 tool_call item 与后续 tool_result item 通过相同 `tool_call_id` 关联
- **THEN** Web detail 可以把它们投影为一个工具卡片，但 canonical item 顺序和 LangChain 执行投影仍保留独立的调用/结果关系

#### Scenario: 一个 human 同时包含文本、附件和预览

- **WHEN** 用户输入依次包含文本、规范附件 URI 和模型实际使用的图片预览
- **THEN** 用户输入在当前格式5保存有序 canonical 内容及稳定附件关联，checkpoint/assembly 按原 immutable asset/version owner 保存的冻结输入恢复当时实际使用的版本与预览并核验 hash，不读当前附件文件补洞
- **AND** 文本、附件和预览的投影顺序保持；SQLite 只保存身份、版本、hash/length 和有界定位信息，不另建预览正文副本，也不要求正常 reader 读取旧 HumanMessage carrier

### Requirement: Context plan selection 和 contribution ordinal 必须持久化

selection source 的逻辑唯一性必须由持久化约束表达：draft ContextRef registry 使用 `UNIQUE(session_id, thread_id, plan_id, ref_type, ref_id)`，其中 canonical item 可跨 plan 查询复用、request-only ref 不得跨 plan 复用；同一 sealed assembly 的 ContextRef selection 使用 `UNIQUE(session_id, thread_id, assembly_id, ref_type, ref_id)`，ToolSetRef 使用独立的 tagged identity 约束，plan registry 另有 `UNIQUE(session_id, thread_id, plan_id, tool_set_snapshot_id)`。`ContextRef` 本身不携带 assembly identity；`assembly_id` 只由 sealed selection/manifest 绑定，request-only 的最终 `detail_ref` 必须解析到同一 `(session_id, thread_id, assembly_id)`。`tool_set` selection 的 `ref_id` 只能解析到该 plan 的 ToolSetSnapshot，不能与 ContextRef 或 contribution 共用同一 typed identity。

`ContextRequestPlan` 与 `ContextAssemblySnapshot` 的身份和生命周期按业务提交边界一并持久化。普通准备不单独写入草稿，创建 plan 时生成 thread-local `plan_id`，初始为 `plan_state=unsealed`、`assembly_id=NULL`、`selection=[]`；未 seal 的 plan 可以保存 registry，但不产生 assembly ref、`ContextSelectionEntry` 或 `plan_ordinal`。Saver 仅在 seal preflight 通过后于同一冻结边界分配 thread-local `assembly_id`，生成 selection/ordinal，按业务边界异步或同步提交对应 snapshot；成功 seal 后 snapshot 的 `plan_id` 与 `assembly_id` 一对一且不可变，失败则不留下可 dispatch 的 assembly。plan 创建幂等使用 `(session_id, thread_id, plan_creation_idempotency_key)`，seal 幂等使用 `(session_id, thread_id, plan_id, seal_idempotency_key)`，两者冲突分别报告 `plan-idempotency-conflict`/`assembly-idempotency-conflict`。`ContextSelectionEntry` 只能存在于已分配的 assembly scope；无 source 的空 selection 可以 seal，但必须带该 assembly identity。

`ContextAssemblySnapshot` MUST 保持 Saver 冻结的 `selection` 逻辑次序。普通请求以共享选集、来源应用位置及必要增量持久化，禁止每轮展开未变前缀另存整份列表。以下完整清单校验针对仍保有完整选择的输入，已退役请求只核验原业务实际保留的关系，不能承诺精确重放。每个 selection entry 都有唯一的 `plan_ordinal`、`selection_kind`、序列化的 tagged-union `ref`、visibility、protection、availability、`included`，以及 omission 时的 `omission_reason`/`loss[]`；`included=true` 的 entry 必须保留可验证的身份和逻辑 `content_length`，仅具有独立来源合同的类型另绑定规定的 revision 与 hash。`canonical_history|request_only|overlay_base|overlay_delta` 必须绑定一个 ContextRef，`tool_set` 必须绑定一个 ToolSetRef。ContextRef 的 `session_id`/`thread_id`/`ref_id` 在 draft 只按 `(session_id,thread_id,item_id)` 或 `(session_id,thread_id,plan_id,ref_id)` registry 解析，不携带 assembly binding；只有 sealed entry/`ref_manifest` 绑定 `assembly_id`，只有 included request-only entry 才能拥有解析为同一 `(session_id,thread_id,assembly_id)` 的最终 `detail_ref`。每个 included 且被 selection 绑定的 `ContextContribution` 都有 `source_revision`、`content_length`、同一 hash-token 规则及 assembly binding 内独立、单调、不可重写的 `contribution_ordinal`，unsealed registry contribution 和 omitted entry 不预分配该 ordinal，overlay 还必须保存 base/delta role 与 source overlay epoch；ToolSetRef 不绑定 contribution ordinal。完整引用、遗漏原因、overlay 修订和贡献序号保存在冻结清单。SQLite selection 索引保存历史、来源和资源读取所需的坐标；按 assembly 保持 plan ordinal、typed ref 和 contribution 绑定唯一，贡献 ordinal 由同一 assembly 的贡献关系保持唯一。每条 included selection 的稳定身份、长度、适用的来源 revision/hash token、visibility/protection/availability、base/delta role 和 overlay epoch 必须逐字段等于对应 ContextRef/ToolSetRef/contribution/detail manifest；omitted entry 的已知 identity metadata 若存在也必须一致，但 null/未分配的 detail、正文 hash/length 和 contribution ordinal 不得被补造。缺项、重复 ref/contribution/tool-set snapshot、union 类型与 selection_kind 不匹配或顺序/绑定不一致报告 `plan-order-integrity`，canonical/tool-set source mismatch 报告 `source-mismatch`，request-only detail mismatch/unavailable 报告 `detail-unavailable`。`selection_kind=tool_set` 的正文只能来自同一 plan/assembly 的 ToolSetSnapshot schema/config manifest 及其 hash，不从 item catalog、canonical ContextRef 或普通 contribution 借用。restore、LangChain、native Provider 和 Web history 只能消费这份 selection；Provider 将 included ToolSetRef 投影到 tools/tool-config，history 只保留策略允许的 metadata，不得按 `created_at`、`contribution_id`、物理邻接或 dict insertion order 排序，也不得把 request-only refs 或 tool definitions 无条件 prepend 到 canonical messages；optional omitted canonical/request-only/tool_set entry 只保留 omission/loss metadata，分别跳过正文、detail 和工具定义，不从当前 source/registry 回退。selection/ordinal 冲突必须报告 plan-order-integrity error。

矩阵明细见 `itemized-rollout-context` 的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」；本节不再复述。存储仍 SHALL 在 source lookup 之前按该权威矩阵校验，矩阵外组合返回 `plan-order-integrity`；omitted entry 不解析 source 时正文字段和 contribution/detail binding 可 NULL/未分配，但已知 role/identity 必须与已提交 manifest 一致，restore/history 对 omitted canonical/request-only/tool_set 分别跳过正文、detail、工具定义，overlay omission 不应用 base/delta，required omission 拒绝 seal/dispatch。

`selection.contribution_id` 是 selection 到 contribution manifest 的唯一映射列：included 且 contribution-backed 的 request-only/overlay entry 必须保存非空 `contribution_id`，它必须在同一 `(session_id, thread_id, plan_id)` registry 唯一解析一个 `ContextContribution`；字段归属见权威矩阵，本节不复述。`ContextRef.ref_id` 是 canonical `item_id` 或 request-only 的稳定逻辑 alias（普通 request-only 通常等于其 `contribution_id`，亦可为 producer 声明 source alias；overlay 为 overlay alias），但该列仍是唯一显式映射：restore、history 和两类 request projector 必须通过该列读取 manifest/body，禁止通过 detail_ref、hash 或 ordinal 反推 contribution，也不得把 overlay alias 当成 contribution_id。该列与 `UNIQUE(session_id, thread_id, assembly_id, contribution_id)`（NULL 不参与重复约束）共同防止多条 selection 隐式指向同一 contribution。

普通 `ContextContribution` 的持久化 `request_only` 字段必须存在且恒为 `true`，它是 contribution 本体语义，不是 `ContextRef`/selection 的 discriminator；后者只能使用 `ref_type=request_only`。其 `contribution_kind` 的闭合集合只有 `prompt | overlay_base | overlay_delta | notice`，其 `content_hash` 必须校验 `sha256:jcs:v1(JCS({"contribution_kind": <kind>, "body": <typed body> }))`；`tool_set` 不是 contribution kind，Provider tool definitions 只能由 ToolSetSnapshot/ToolSetRef manifest 提供。输入 `contribution_kind=tool_set` 必须返回 `contribution-kind-unsupported`，不得将其写入 contribution registry、转换为 ToolSetRef 或用于 Provider tools；不保留旧 migration reader／report／quarantine 例外。所有 included contribution 正文统一保存并校验内部 content_hash，普通 canonical 引用不复制该合同；敏感正文及内部 hash 从默认外部投影隐藏，不使用 thread HMAC、redacted_stable_digest 或密钥。`content_length` 必须对应该 typed body 的 canonical encoded bytes，不能由 ref 字符串、JSONL line length 或 wire message 长度替代。`contribution_ordinal` 是 assembly binding：同一 contribution 进入另一 assembly 时重新绑定新的 ordinal，重启只能从已提交 冻结 selection 恢复，不能从 `created_at`/ID 重新排序。

#### Scenario: sealed selection 与 contribution ordinal 可恢复

- **WHEN** Saver 为一个已通过 preflight 的 plan 持久化 canonical/request-only/overlay/tool-set selection
- **THEN** storage 将其 `plan_ordinal`、适用的 `contribution_id`/`contribution_ordinal`、manifest 和 assembly identity 原子写入并可在重启后恢复；不适用字段保持 NULL

### Requirement: Fork 存储归属与历史执行事实必须分离

存储 SHALL 保留复制历史的 local ID、时间、owner scope、原先实际存在的业务摘要和仍留存且属于复制范围的原正文，以目标 catalog/资源根和冻结的 namespace binding 确定当前读取归属。完整 rollout 按一致磁盘快照保留原字节和 committed offset；view 前缀按所选成员及必需正文依赖读取，布局变化只重建必要目标 offset 索引，不重写记录。新请求属于目标当前身份，历史请求仍属于当时执行事实。该合同不得通过跳过 typed owner、length 及适用的独立 revision、hash 校验实现。

fork 的范围、历史 local ID 保留、当前存储归属与历史执行 scope 分离、目标 URI、资源处理及不可恢复历史策略 MUST 具名消费 `checkpoint-context-branching/spec.md` 的 fork requirements；本 capability 不另设逐实体 remap、全量 hash 重算或仅 main-thread 的复制合同。

正常 Fork 只接受格式5及当前 SQLite 结构。受支持旧 SQLite 的已冻结来源仅在未发布候选中由原 storage owner 升级，沿同一 Fork 恢复链发布。新目标 main/child 的当前执行状态为空，导入历史不可 resume；后续新输入或 replay_as_new_turn 新建目标 Turn/root/acceptance/execution。历史 local acceptance key 只用于历史核验，不接受其作为新目标请求准入。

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

### Requirement: Runtime notice 的生成结果 payload 闭合且完整参与内容哈希

`generated_session_result` 作为通知写入历史时 MUST 作为 `semantic_kind=runtime_notice`、`payload_kind=structured_content` 的 canonical item 写入既有格式5 envelope。独立任务沿 `task_input` 准入，恢复输入按原等待关系交付，不能为同一结果再造通知或新执行。通知的闭合 `RuntimeNoticePayload` 包含既有私有模型输入 `prompt` 与 `display_part={kind: generated_session_result, text, provenance}`；`prompt` 可以包含完成 report-back 所需的 branch result，`display_part` 只包含 `kind`、安全固定文案 `text` 和 typed `provenance`，后者只允许可得的 `source_session_id`、`source_thread_id`、`delegation_id`、`source_execution_id`、`source_item_id`。有附件时只允许按原附件合同成对增加 `attachments` 和 `attachment_blocks`，顺序和生成块均纳入完整性校验。branch 正文 MUST NOT 出现在 `display_part.text`、`provenance`、metadata、extensions 或 history/Web 展示字段。payload 不得扩展任意 key，不得把 display 内容复制到顶层、`metadata` 或 `extensions`，也不得保存 run/generator/control ID。

此类受保护通知的 `content_hash` MUST 继续按既有 `{payload_kind, payload}` JCS/SHA-256 preimage 计算，并完整覆盖私有 prompt（包括其中的 branch result）、display part 与 typed provenance。纯通知不生成执行准入。存在执行准入时，`ExecutionAdmission` 的 `payload_hash` 独立覆盖该准入的冻结 preimage；`InitialExecutionIntent.binding_preimage_hash` 则覆盖该 intent 冻结的 admission key、owner Session、thread、creation key、initial state、execution binding ID 与 job ID；三者作用域不同、不得互相替代。JSONL canonical payload 保持完整且不可变；Provider request 与 checkpoint message codec 只按冻结的 `prompt` 及适用的附件块投影，不能把 display part 作为模型输入。schema 不闭合、provenance 字段越界或 hash 不匹配时，写入/读取必须显式失败，不能丢弃 display part 或退化成普通文本。

#### Scenario: display 文案和 prompt 共同受 canonical hash 保护

- **WHEN** `generated_session_result` 被追加到格式5 rollout，或恢复时重新校验其 canonical item
- **THEN** hash preimage 同时包含 `payload_kind=structured_content`、原有 `prompt`、安全 `display_part` 和 typed provenance；任何一部分变化都导致 hash 校验失败
- **AND** JSONL envelope 不新增顶层 display、metadata 或兼容副本字段

#### Scenario: checkpoint 与 Provider 投影不把 display 当模型内容

- **WHEN** Provider request 或 checkpoint message codec 从该 canonical runtime notice 构造模型消息
- **THEN** 只投影 `RuntimeNoticePayload.prompt` 及已授权的冻结附件块，不把 `display_part.text`、provenance ID 或控制字段加入模型消息

### Requirement: Rollout JSONL 只保存当前格式的不可变语义 Item

系统 MUST 按本 requirement 的 Item、payload 和 compatibility matrix 合同读写当前格式5的 rollout JSONL 与 SQLite catalog；不满足的组合在提交前明确拒绝。未发布格式1／2的离线转换已退出支持，删除候选推断、synthetic identity、report／quarantine、staging 和旧 reader，不把旧原件解释成当前数据。

`CanonicalItemRecord.status` 完整枚举固定为 `completed | partial | incomplete | cancelled | failed | unknown`，全部是可写入 JSONL 的终态；`completed` 表示声明 payload 已完整收敛，`partial` 表示截至中断/停止边界已持久化但尚未达到正常 semantic boundary 的完整快照，二者都不可在 JSONL 中互相改写。`draft`、`open`、`active`、`running` 和 `completed_empty` 只能存在于内存 draft 或 SQLite assembly/Turn/control state。ItemDraft 只能从 `draft` 转移到一个终态，JSONL 行提交后不得改变 status/payload 及适用的业务校验字段，修正、retry、resume 必须追加新 item 并建立 relation；无稳定 payload 的 draft 不得补造 `status=unknown` item，provider 空输出使用 metadata-only terminal convergence。item status 只描述单个 item payload 的事实，不等价于 execution/control outcome；后者统一使用 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`，仅用于 ExecutionRecord、ModelCallRecord、assembly、storage commit 或控制记录。不得引入带 outcome 前缀的 unknown 状态别名；`tool_outcome=success|failure|cancelled|unknown` 只允许作为 tool_result typed payload marker。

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

系统 SHALL 为每个生产 rollout 保存 UTF-8 当前格式5的 `rollout.jsonl`。当前格式5 item-line rollout 的每行是不可变 `CanonicalItemRecord`，是正常生产运行时唯一 canonical 事实源；格式1／2的原件保留，storage、history、Provider、checkpoint、fork 和 Turn runtime 在写入前明确拒绝；已支持的来源只在原维护入口转换。SQLite manifest/database metadata 的 `rollout_format_version` 与每个 envelope 的 `format_version` 必须一致。普通 Item 不含 `content_hash`，受保护的任务通知按其独立合同附加校验字段。当前格式5顶层 envelope 的必填核心字段必须存在且非 null：`format_version=5`、`record_type=item`、`item_sequence`、`item_id`、`semantic_kind`、`payload_kind`、`status`、`producer_ref`、`payload`、`created_at` 和 `extensions`；`turn_id`、`turn_scope`、`message_group_id`、`projection_group`、`projection_identity`、`tool_result_evidence`、`source_manifest` 和 `wire_role` 是按语义可空/可省略的 typed 关联字段，旧 v2 顶层 `metadata` 不合法。`turn_scope=turn_root` 必须有 `turn_id` 并且只能指向该 Turn 唯一的 `user_input` 或 `task_input` 根；非根 Turn item 必须是 `turn_member` 且有 `turn_id`；反向地，任何非空 `turn_id` 都必须配合 `turn_root` 或 `turn_member`，不得出现 `turn_id != NULL` 且 `turn_scope=NULL`；`ambient`/`pending_next_turn` 必须无 `turn_id` 且不属于普通 Turn member/root；持久化 pending runtime notice 必须使用 `semantic_kind=runtime_notice` 和 `turn_scope=pending_next_turn`，request-only notice 不生成 item。若 Turn 关联字段为空，reader 不得从物理顺序、wire role 或 message group 猜测 Turn。缺少版本字段不得默认推断为格式1，也不得即时转换。`assistant_text` 与 `final_response` 不得作为 canonical item kind。JSONL 不保存 checkpoint、branch、rewind、fork、compaction 等控制记录本身，但允许追加 `semantic_kind=compaction_summary` 的 canonical item；SQLite 与 JSONL 必须使用同一当前格式，不得混写或静默接受未知版本。

#### Scenario: 旧格式拒绝且保留原件

- **WHEN** 读取或初始化入口遇到旧版、未知版或缺失版本的 rollout
- **THEN** 明确报告格式错误，不调用旧 importer，不改写 canonical、catalog 或版本号，不清理原件

#### Scenario: 当前格式5 item-line 追加

- **WHEN** Agent 写入 user input、task input、assistant output、reasoning、tool call、tool result 或 runtime notice
- **THEN** 当前格式5 rollout 按 Item 顺序追加对应的 `CanonicalItemRecord`，不重复写入完整 LangChain messages 数组；历史 `assistant_text` 由 assistant_output Item projection 生成

#### Scenario: 不同格式不得混写

- **WHEN** manifest/envelope version 不一致，或同一个 JSONL 混入其它版本的 message／item
- **THEN** reader 返回明确 format mismatch/recovery 错误，不混合建立 context view

#### Scenario: 控制语义不进入 JSONL

- **WHEN** 系统执行 checkpoint、rewind、compaction、replay 或 fork
- **THEN** 控制状态仅由 SQLite 相应 owner 保存，不在 JSONL 追加控制记录。派生模型正文保留原 `assistant_output` 身份，正式采用时按[摘要引用合同](../itemized-rollout-context/spec.md#requirement-正式压缩摘要复用已提交的派生输出)追加不可变 `compaction_summary`，不把控制事件伪装为消息

#### Scenario: 已支持来源的旧摘要缺少可证明的输出顺序

- **WHEN** 从授权的 1.0.23 Insiders 冻结样本升级，原摘要保存完整包装正文，但输出与覆盖来源混在同一列表或候选已经退役
- **THEN** 原迁移入口按版本验证并保留真实冻结正文、身份、权限和原文定位，使用当前格式明确表达该历史事实。不得按关系顺序猜测输出、要求重调模型或用当前包装改写正文。新采用的派生摘要仍只写引用
- **AND** 核对升级后重开、再次压缩和 Fork 的实际正文。无法无损转换时拒绝发布并保留原件，备份后中断可重入。不得因此开放开发中间格式双读

#### Scenario: v1 window 中的非 user role 迁移
- **WHEN** 请求将旧 v1 window 的非 user role 数据导入当前格式
- **THEN** 旧转换已退出支持，明确拒绝且保留原件，不凭 role 猜 root/Turn 或自动迁移。

#### Scenario: v1/v2 不得混写
- **WHEN** 在当前 rollout 追加旧格式1／2 envelope
- **THEN** 版本边界拒绝混写，原已提交内容和索引保持不变。

#### Scenario: v2 item-line 追加
- **WHEN** 调用方尝试追加旧格式2 item-line
- **THEN** 当前 writer 只接受格式5语义 Item，明确拒绝旧输入而不双写或兼容解码。

#### Scenario: 一次性 migration 读取 v1 message-line
- **WHEN** 调用方尝试使用已退出支持的 v1→v2 导入入口
- **THEN** 该入口及 staging/report 已删除，正常 reader 不提供替代转换；保留旧原件并报告不支持。
