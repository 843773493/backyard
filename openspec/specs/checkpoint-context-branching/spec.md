# checkpoint-context-branching Specification

2026-11-05 发布边界：本轮只发布已验收的通用上下文／存储、精确 Thread、来源激活、fork 和恢复合同。团队／成员／委派及跨 Session 协作的新设计和专项场景仅作延期参考，不构成本轮已实现能力；已有协作行为不在本次同步中删除或改变。

## Purpose
为每个 SessionThread 的上下文压缩、rewind、continue/resume、历史投影和独立 fork 提供基于格式4 canonical Item 与 SQLite context view 的一致分支语义，保留历史事实及目标归属。

## Requirements

### Requirement: Compaction 创建 SQLite context view

系统 SHALL将compaction表达为SQLite中新的context view和控制事件，不创建新的JSONL segment或控制记录。摘要和保留的canonical item继续作为不可变item追加到rollout.jsonl，新的view通过item range/reference选择摘要和保留范围。实际compaction是source/root重建的prefix epoch边界；compaction事务提交view及`PendingPrefixEpochTransition(reason=compaction)`，但pending记录没有wire bytes且不是applied epoch。下一次真正model-call preparation可以精确复用source base/delta，也可以从activation coordinator冻结的ResourceRegistry内存snapshot取得tracked published revision并物化为完整source，然后把source decision、首个新epoch assembly seal与transition消费原子提交。仅为移除已处理 head-internal notice refs 的`runtime_notice_consumed` transition必须复用同一 transition/applied owner，不能当作compaction/rewind source boundary；与compaction同 seal 时由该 owner保留两个reason事实并原子提交。source restore/fork/copy consumers MUST 过滤 `runtime_notice_consumed`，不从其恢复source checkpoint或继承fork lineage。snapshot不可用时保留compaction view/transition但不产生半assembly或dispatch，且不读取文件、网络或其它provider。所有第一条真实用户消息后的summary/source完整或增量内容必须保持独立user-role item。source/detail失效不能被解释为物化理由来修复旧sealed assembly；精确恢复仍显式失败。

后台生成 SHALL 只登记冻结替换提案，ready不构成compaction。应用时原owner必须核对当前selection、替换覆盖和全部尾部，并原子记录候选唯一消费、summary Item、新view和pending transition；尾部纯追加不一律使候选失效。未采用候选不属于fork历史；fork默认只物化选定的真实view，在目标第一次执行前走统一容量准备，不依赖父Thread候选，也不改变父view。

#### Scenario: 压缩后继续运行

- **WHEN** compaction 成功提交并开始下一轮 Agent 执行
- **THEN** 新checkpoint引用包含摘要和必要尾部item的SQLite context view并登记pending compaction transition，后续item继续追加到同一个rollout.jsonl；下一次model-call preparation若精确复用source overlay或从冻结Registry activation snapshot物化tracked published完整user-role revision，都必须与首个新epochassembly及transition消费原子提交，不得修改旧item、请求期读源或用当前文件修复旧assembly

#### Scenario: 压缩后读取原始历史

- **WHEN** 调用方请求 compaction 之前仍未被 pruning 的历史
- **THEN** reader 通过 SQLite 旧 view 读取原始 item，且不把 compaction 控制事件作为模型请求 item 或用户消息

#### Scenario: compaction 前的 source overlay 保留审计 lineage

- **WHEN** `AGENTS.md` 或已应用的 skill source 在 compaction 前有 base A 和 A→B 增量
- **THEN** compaction的新epoch可以继续精确引用A与A→B，也可以按明确materialization policy从冻结Registry activation snapshot取得并引用B的完整revision；仅owner声明`root_eligible`且实际新epoch重建时可合并唯一system root，`tail_only`仍为独立user-role item。A与A→B的item/provenance保持可审计，不被物理覆盖或删除；source/detail失效作为旧assembly明确错误，不能触发静默重建或当前源读取

#### Scenario: fork时父Thread有未采用候选

- **WHEN** 用户从父Thread选定范围创建fork，而父Thread正在生成或已保存未采用摘要
- **THEN** fork只复制选定view及其原有必要正文依赖，不带入未采用候选或扩大来源范围；目标按自身模型准备，父Thread候选和active view不被目标压缩修改

#### Scenario: 压缩后fork不展开摘要provenance

- **WHEN** 用户选择的fork view包含已应用summary和保留尾部
- **THEN** 保留该view的真实summary及尾部，按原fork正文依赖规则物化；摘要provenance用于审计，不因此把已排除原历史重新加入目标上下文

#### Scenario: 仅物化摘要的fork再次压缩

- **WHEN** 目标Thread保留来源摘要但未物化其全部原文，随后压缩该摘要及目标新增的闭合历史
- **THEN** 沿原候选与派生请求链完成生成和采用，不继承来源候选任务；本次coverage反映实际摘要输入，新摘要provenance保持展开后的历史归属，预算模拟与采用一致
- **AND** 原文回读沿已复制的行范围保留原位置，未物化原文明确返回detail-unavailable，不回读父Thread、不把摘要或派生输出冒充原文；目标后继候选仍可继续压缩
- **AND** Agent Context仍能返回该真实selection；无法从未物化原消息组取得准确原消息数量时，沿既有optional计数字段表示不可得，并将原因纳入原partial_errors及分页预算，不伪造0或用当前记录数冒充原消息数

### Requirement: Rewind 在 SQLite 中创建新 branch 和 view

系统 SHALL在同一个rollout.jsonl上追加后续canonical item，并在SQLite中创建新的branch、context view和control event。rewind事务改变`history_view_revision`和canonical history可见尾部，恢复checkpoint-versioned tracking state并提交`PendingPrefixEpochTransition(reason=rewind)`；旧item保持不可变，旧后缀从新view中隐藏。pending记录没有wire bytes且不是applied epoch。目标checkpoint若保留tracked registration但最新已注入revision不在重建后的active view，下一次真正model-call preparation必须从activation coordinator冻结的ResourceRegistry内存snapshot取得published完整revision，并把恢复事实、新source overlay epoch、首个rewind epoch assembly与transition消费原子提交；合法新epoch只把owner声明`root_eligible`的受信有效状态合并唯一system root，`tail_only`仍独立user-role。snapshot不可用或seal失败时保留rewind view/transition但不产生半item或dispatch，且不得读当前源。snapshot/untracked不自动恢复。不得从overlay lineage把cutoff后的delta直接复活，不得创建semantic segment、parent segment或复制旧item正文来伪造新branch。

#### Scenario: 只回退不继续

- **WHEN** 用户将 active head 回退到历史 checkpoint 或 item anchor，但暂不发送新消息
- **THEN** 系统切换到新的 branch/view，旧后缀仍可由旧 checkpoint/view 读取但不属于当前 view

#### Scenario: Rewind 后继续追加

- **WHEN** 用户 rewind 后执行 continue 或 resume
- **THEN** 新用户 item、tool call item 和模型输出 item 追加到同一个 rollout.jsonl，并加入 rewind 创建的新 view

#### Scenario: Rewind 跨越旧后缀

- **WHEN** 当前物理尾部已经包含后续 item，但用户回退到更早 item anchor
- **THEN** 新 view 只引用目标边界的有效范围和新 item 范围，不把物理尾部旧后缀加入当前上下文

#### Scenario: rewind 到 source delta 之前

- **WHEN** source overlay 为 A base 加 A→B delta，而 rewind 的 history view 不再包含保存该 delta 的历史 item
- **THEN** 下一次model-call preparation以rewind view作为canonical history，并从冻结Registry activation snapshot取得tracked published revision B，把恢复事实、新source overlay epoch、首个rewind prefix epoch assembly及transition消费原子提交；`root_eligible`可合并新root，`tail_only`为独立user-role item，旧A→B只保留审计lineage，snapshot/untracked不恢复，当前源不被读取

### Requirement: Replay 是 rewind 与追加消息的业务组合

系统 SHALL 将编辑历史用户输入后重新执行表达为同一精确 SessionThread 内的 `rewind + 新用户输入 acceptance + continue`。编辑不得修改旧 canonical item，也不得产生 message revision、replace 或 truncate 记录。只读 `history_replay`、原 Turn 的 `resume_turn|dispatch_replay` 与创建新 Turn 的 `replay_as_new_turn` 必须按各自合同分离；历史投影不得隐式创建执行。

#### Scenario: 编辑历史消息后 replay

- **WHEN** 用户编辑历史 user input 并提交重新执行
- **THEN** 系统通过统一 Turn resolver 解析 `before` item anchor，创建新 view，按正常 acceptance 追加编辑后的新 `user_input` root 及后续 assistant/tool item；新执行使用新的 Turn/root/acceptance/execution identity，旧后缀不属于 active view

#### Scenario: Replay 不复制完整历史

- **WHEN** replay 从历史位置启动
- **THEN** SQLite view 只保存来源 view 的显式逻辑 membership/reference，不在 SQLite 或 JSONL 中重复复制已有历史正文

### Requirement: Continue 和 resume 从当前 view 追加

系统 SHALL 从精确 SessionThread 的当前 execution active view 继续执行。继续同一未完成任务的 continue/resume 仅在 Turn 状态合同允许时复用原 Turn/root 并创建新的 execution/model-call identity；普通发送的新用户输入必须创建新的 acceptance 和 Turn；显式 steer 仅按 execution-steering 合同向符合资格的当前任务执行追加非 root 输入，保留原 Turn/root/acceptance/execution。没有 rewind、compaction 或其它上下文切换时，不创建新的 branch。

#### Scenario: 当前 view 继续对话

- **WHEN** 用户从当前 active view 发送新用户输入或恢复允许继续的未完成执行
- **THEN** 系统追加相应 canonical item 并更新当前 thread 的 active view/checkpoint；新输入与 resume 分别遵守其 Turn identity 合同，已提交旧 item 和其它 thread 的 view 保持不变

#### Scenario: 补充当前执行不走恢复或新 Turn 准入

- **WHEN** 用户对符合 steer 资格的活动任务执行 E 显式提交补充输入，随后继续模型请求
- **THEN** 沿 E 的原 active view 和原 Turn 追加并按首次封存关系采用输入，不调用 continue/resume、不创建新的 acceptance 或 execution；普通发送仍创建独立 Turn，暂停或不可恢复的历史执行不因 steer 被唤醒

### Requirement: Fork 支持三种独立模式

系统 SHALL 将上下文范围、目标创建意图和资源继承选项作为三个独立维度，所有入口共用一次 fork 操作：

1. `view_prefix_fork`：默认只提交稳定 item anchor，由来源 owner 在精确来源 Thread 的所有分支/view 中定位最新包含该 item 且将其选入有效上下文的 view；也可显式指定 view。定位后冻结截至该 item/content-part anchor 的有效前缀，支持 `inclusive|before`；不是从物理 JSONL 开始或最近边界机械截取。
2. `last_completed_turn_fork`：沿精确 source thread 的 active lineage 自动选择最近已完成的任务 Turn 的安全结尾。没有任务 Turn 时的已完成内部来源与空来源行为按下文保留。取得安全截止点后消费同一个 `view_prefix_fork` 内核，不保留第二套复制实现。
3. `full_rollout_copy`：对选定 source thread 的已提交 rollout、SQLite 历史索引/checkpoint/view/branch 及声明的历史正文文件建立独立磁盘快照；不是整个 Session 或 Workspace 的无差别复制。

公开输入、DTO、工具、前端、测试和文档 MUST 将原历史前缀范围名 `history_prefix_fork` 统一替换为 `view_prefix_fork`，不保留旧名 alias、双模式或旧 remap 链。target 必须是新建且为空的 thread namespace；默认在来源所属 Session 内创建 subthread，也允许指定新 Session 的 main thread。来源与目标可以位于不同工作区或 Gateway，寻址与授权遵守本 spec 后续要求，不直接打开远端 SQLite 或使用 send/read/wait grant。

安全默认范围模式的统一名称 SHALL 为 `last_completed_turn_fork`，替换原模式名 `context_fork`；此重命名只调整范围模式及其消费者，不改变本 requirement 已有的 completed internal 来源和空来源行为，也不机械重命名独立的 Session kind、创建 purpose 或来源 lineage。公开 schema、工具、API、DTO/生成类型、界面、持久化模式及其测试 SHALL 同批迁齐，不保留新旧模式 alias 或双读；历史验收记录中的旧名只代表当时事实，不能作为新名称合同已实施的证据。

复制的历史 item/message/Turn/tool-call/execution/model-call/assembly/detail 等 local ID、历史时间、内容 hash 和已封存请求 hash MUST 保留。全局引用 MUST 由当前资源所属 Gateway/Workspace、`(session_id,thread_id)` 及 local ID 联合解析，不以裸 local ID 跨 owner 查找。target 创建自己的 Session/thread ID、资源根、创建时间及 copy-origin 归属 metadata；历史正文中的原 owner 和 URI 是原执行事实，不为迁移重新生成或字符串替换。当前存储归属与历史执行 scope MUST 分离，并通过冻结的来源 namespace 绑定在目标本地解析、核验；该绑定不是授权读取源会话的重定向。MUST NOT 为每个历史实体重新分配身份、累积逐项 identity mapping 或重算历史业务 hash。

完整快照保留 JSONL、历史工具输出正文、仍留存的 detail/附件正文文件和精确请求快照的原字节。已退役请求按 `itemized-rollout-context` 的保留规则复制历史证据及正文可用性；工作区 managed attachment 目录与其原件版本不纳入 thread 目录重复复制，附件及其它引用资源消费 requirement「Fork 引用资源必须按统一目标处理合同复用或迁移」。view 前缀按索引选择和必要正文依赖复制原记录；目标文件布局改变时只由目标索引记录真实 offset，不修改正文、local ID 或 hash。新 branch/view 和后续新输入的身份由 target owner 正常创建。

plan registry MUST 只保存真实创建的 plan 注册，保留原 revision、creation hash、seal input hash、seal hash，以及仍留存且属于复制范围的 initial/draft/sealed manifest。已退役的清单保留原注册证据，不补造草稿或重算历史摘要。目标本地冻结 namespace binding MUST 只授权历史 reader 校验原执行 scope；create/revise/seal 等写入仍校验当前数据库 owner，后继新请求由目标 owner 正常创建。旧历史 remap 专属的 registration-origin、provenance/source-manifest 分支及其写入器 MUST 随旧链物理下线，不迁移旧开发数据；这不删除资源 owner 按统一资源合同执行的真实附件导入。

源 Job、领取锁、连接、执行准入、未完成工具执行和自动续跑状态 MUST NOT 恢复为 target 活跃状态。复制范围通过轻量快照归属 metadata 标记为不可恢复的历史执行；不得把原历史状态批量改写为 cancelled、改写 final item 或伪造目标执行事实。对 imported history 的 `resume_turn|dispatch_replay` MUST 返回 `turn_not_resumable`；明确的 `replay_as_new_turn` 或新用户输入才创建新 target Turn/root/acceptance/execution，并记录来源。Goal、调试方案、终端和浏览器等额外资源默认不继承，且不因模式名为 full 而自动恢复。

默认 `last_completed_turn_fork` MUST 只沿显式 source thread 的 active lineage 选最近已完成且边界仍属于有效视图的任务 Turn。已完成并具有最终回复的 Turn 以最终 Item 为边界，`completed_empty` 以已提交的任务根 Item 为边界。两者均核验原 checkpoint 的正文依赖及适用的工具协议边界，保留仍入选的已冻结缺失关系，不以该模式授权新的缺失。没有任务 Turn 时可使用该 thread 已完成且与 checkpoint/view 精确绑定的 internal execution/admission。空 rollout 可创建空 target。缺少真实来源、required 正文或可恢复状态时明确失败，不回退 main、sibling 或全局最新 checkpoint。选中 item 必须已提交。source 后续有执行或追加时，不得混入冻结前缀，也不得取消 source 来伪造成功。

已注册且仍 active 的全新 Session/thread 尚未物化 rollout 时，显式选择 fork 来源且未携带历史 view/item selector 的入口 SHALL 在同一来源生命周期保护及唯一 rollout 写锁下初始化真实空 rollout，再冻结其 view/revision。普通历史浏览 MUST 保持只读；携带历史 selector 时不得用新空 view 替代原来源，既有目录损坏或历史文件被删除时也不得自动重建。空来源没有 item anchor，UI 的默认 `view_prefix_fork` 不可提交；用户可显式选择 `full_rollout_copy` 创建 idle 空分支，`last_completed_turn_fork` 继续使用既定空上下文合同，不伪造 Turn、execution 或消息。

#### Scenario: view 前缀保留摘要及边界前仍有效成员

- **WHEN** 冻结的 view 为 `[摘要 S, 保留 C, 新增 D, 新增 E]`，用户 inclusive 锚定 D
- **THEN** target 的可见上下文为该 view 中的 S、C、D，顺序保持，E 不进入；C 不因物理上位于压缩边界前而丢失，必要正文依赖另行解析

#### Scenario: 默认有效上下文与显式锚点共用内核

- **WHEN** `last_completed_turn_fork` 在显式 source thread 解析出最近完成的安全锚点，或 UI 直接提供同一 view/revision/item
- **THEN** 两入口取得相同有效前缀及依赖，使用同一 capture、资源检查、staging 和发布合同，不另建 context 专属复制器

#### Scenario: 独立副本保留完整工具输出

- **WHEN** 已选入独立副本的工具结果具有完整输出引用，副本发布后删除来源 Session
- **THEN** 目标中的工具正文搜索、命中定位和 Item 详情从该副本读取原完整输出，保留 Item 身份、原资源 URI 与已封存请求字节。从目标再次创建独立副本时沿目标的冻结制品取得正文

#### Scenario: 初始 internal child 可成为精确来源

- **WHEN** source child 没有任务 Turn，但其 seed/reference execution 已完成且 checkpoint、selection、detail 与 admission 绑定一致
- **THEN** fork 继承该精确 child 的有效正文，保留来源事实，不回退 main、不伪造 Turn、notice 或 target Job

#### Scenario: 初始任务没有回复也保留真实根

- **WHEN** source child 的 seed Turn 已正常结算为 `completed_empty`，任务根仍属于有效视图且原 checkpoint 的必要状态可冻结
- **THEN** fork 以该根冻结前缀，保留原 Turn、准入及执行事实，目标保持空闲

#### Scenario: 全新空会话显式选择完整复制

- **WHEN** 用户打开尚无 rollout 的全新会话，从会话入口选择 fork 来源并显式切换为完整复制
- **THEN** 普通打开及历史读取不创建 rollout，来源选择冻结真实初始化的空 view/revision；目标发布为空闲分支，首次聊天仅创建目标的新 Turn，main 历史保持为空

#### Scenario: 缺失历史不被空来源初始化掩盖

- **WHEN** fork 来源请求携带无法解析的历史 view/revision，或已物化来源的目录、索引或锁文件缺失
- **THEN** 明确拒绝，不初始化替代历史、不创建目标，也不返回伪造的空来源

#### Scenario: 未提交或协议不完整的锚点拒绝创建

- **WHEN** 点击 item 尚未提交、修订不可读取，或截止点切开 tool-call/result group 且该缺失关系不符合「用户可从已提交的工具参数或结果创建分支」
- **THEN** fork 明确失败且无可见 target；可以返回安全锚点 metadata，但不自动移动点击位置、不加入后续 item 或合成结果

#### Scenario: 完整快照不重写历史执行

- **WHEN** source 包含正在运行或中断的 execution，用户选择 `full_rollout_copy`
- **THEN** target 保留冻结时的历史正文、ID、状态和 hash，当前目标执行状态为空；旧执行只读不可 resume，新输入创建目标的新执行，source 继续原运行

#### Scenario: 从引用型子 Thread 创建独立快照

- **WHEN** 子 Thread 继承了来源的冻结前缀并完成自身的新 Turn，随后用户对该子 Thread 创建独立 Session 的完整快照，或用最近完成 Turn 创建独立前缀副本
- **THEN** 目标拥有范围内的原继承正文、子 Thread 增量与仍入选的缺失关系。删除来源 Session 后仍能读取和续聊，来源的无关记录不进入快照，原有已封存请求字节保持不变

#### Scenario: 新输入与重跑产生新目标事实

- **WHEN** fork 发布后用户发送消息或明确执行 `replay_as_new_turn`
- **THEN** target 新建 Turn/root/acceptance/execution 和自己的当前请求，不复用历史准入 key，不恢复旧 Job，不重算旧 plan/request hash

### Requirement: 同 Session 的用户子 Thread Fork 默认共享冻结前缀

用户创建同 Session 新子 Thread 的前缀 Fork 在省略 `relationship` 时 SHALL 共享冻结前缀，包括选定 Item 的 `view_prefix_fork` 和已有安全 Item 截点的 `last_completed_turn_fork`。快捷入口、消息 Fork 弹窗和高级入口使用相同默认。最近已完成轮没有 Item 截点时，沿原空来源或已完成 internal checkpoint 合同创建。前缀及必要依赖均为空时，目标不建立用于级联的引用。显式选择 `detached` 或 `pinned` 使用原复制与保留合同。完整磁盘复制、已存在的独立副本、不同 Session 的目标和委派创建沿其各自合同。

现有 `relationship` 输入 SHALL 区分省略和显式值，DTO 与调用端不得用默认 `detached` 填补省略。创建 owner 在核实目标类型、所属 Session 和创建角色后决定实际存储方式。用户同 Session 的前缀 Fork 在省略时选择共享，其余省略情形沿原合同选择独立复制。预检和提交使用相同规则，现有创建意图冻结实际选择，重试和恢复不得重新决定。调用方改变实际存储方式或显式保留要求时，沿原幂等合同拒绝复用同一操作身份。

创建 owner SHALL 持久登记精确来源 Thread、目标 Thread、冻结 view 与其选择边界、已提交的必要正文依赖及调用缺失关系。目标发布与有效引用登记 MUST 原子成立，失败或取消的未发布请求不得产生可见子 Thread 或级联范围。重复请求及重启恢复使用原记录，不重新选点、不再次建立引用。引用按来源与目标稳定身份定位，同名或导航关系不能建立或替代引用。

选集和必要依赖从冻结到发布 SHALL 连续受原来源保护。冻结后释放来源读取占用时，由原 Fork 操作记录承接仍需保留的精确依赖。未发布的保留只保护必要正文和索引，不能进入公开引用树或赋予读取权限。发布在同一次目录提交中把保留交给目标引用。失败、取消和重启沿原操作结清。原保留无法核实时仅能核验原冻结对象或明确结束该操作，不能改读当前 view、扩张前缀或发布悬空引用。

来源 Thread 或 Session 的逻辑删除先提交时，创建 owner SHALL 沿原操作结束尚未发布的 Fork，等待该操作已受理的读取退出后释放保留。删除收尾复用原创建结清结果，释放目录准入后再等待，不能等待已失去发布资格的目标发布。

目标 SHALL 通过同 Session 的 Rollout owner 解析被冻结的有序成员和必要正文，历史读取与请求组装使用同一选集，排除截点后的内容和执行。目标仅落盘自身的增量历史和控制事实，并保留继承历史的原身份及封存字节。目标发布不得为旧前缀再次写入一整套 JSONL、历史索引、封存详情或每条历史 Item 的映射。源后续追加、回退、压缩、归档或清理 view 不得改变该选集或使仍被引用的正文消失。再次 Fork 可从所选继承成员定位，仍登记实际来源 Thread 并保留原依赖。引用关系及读取占用由原 owner 在删除中结清，最后一个依赖消失后才允许回收。

读取 SHALL 在目标 Thread 的授权范围内按其实际页、游标、搜索范围或请求选集定位继承成员和增量。来源只提供已冻结的底层数据，不能借用来源身份回退读取未选成员，也不得将当前来源成员、状态或新事件插入子分支。多级 Fork 不得为定位靠后的目标页逐层完整重放来源前缀。共享正文、封存详情及附件由其原 owner 核对必要范围和在途读取占用后回收。

#### Scenario: 同一冻结前缀创建两个子 Thread

- **WHEN** 用户从同一 Session 的锚点分别创建两个子 Thread，随后两个 Thread 各自继续聊天
- **THEN** 两个目标读取同一份继承前缀，各自只提交新的历史和控制事实。删除其中一个引用方后，另一个仍可读取及续聊

#### Scenario: 同一界面的默认分支与显式副本

- **WHEN** 用户从快捷入口和高级入口分别按默认创建同 Session 子 Thread，再从高级入口显式创建 `detached` 副本，随后重试原请求
- **THEN** 两个默认入口均冻结共享引用，显式副本拥有独立正文。同一操作重试复用原目标与存储方式。显式 `pinned` 仍使用独立副本及原审计保留规则

#### Scenario: 物理历史与冻结视图不一致

- **WHEN** 来源切换视图、回退或压缩并追加新正文后，重启并打开引用分支
- **THEN** 后端仍读冻结的有序成员及必要依赖，未选 Item 与后到结果不进入历史或请求，重复提交仍返回同一个目标

#### Scenario: 引用发布与来源删除竞争

- **WHEN** 新引用分支发布与对来源 Thread 的删除竞争
- **THEN** 若引用先发布，删除服从最新级联确认范围。若删除先提交，创建结束原操作并释放未发布保留，删除在原读取释放后继续回收，目标及引用均不发布

#### Scenario: 冻结后发布前发生回收或重启

- **WHEN** Fork 已冻结前缀但尚未发布，来源回退并清理旧 view，或 Workspace 在这一阶段退出
- **THEN** 原操作保留精确依赖直到发布或中止，只能继续原冻结范围。未发布目标不出现在目录和确认树，取消后释放本次保留，已发布引用仍能读取原件

#### Scenario: 多级引用从增量区打开历史

- **WHEN** 已续聊的子 Thread 再次 Fork，后代客户端打开增量历史、搜索继承消息或从继承消息再次 Fork
- **THEN** 目标在原授权内按所需页或所选成员读取，不加载其它 Thread 的后缀或先重放祖先全部正文。相同局部 ID 按冻结 owner 解析

### Requirement: Fork 来源不形成默认运行时依赖

target SHALL 保存唯一 copy-origin，绑定 source/target 资源身份、精确 thread/view/revision/checkpoint、范围与 anchor、捕获 snapshot、历史 namespace 归属和资源处理回执。复制型目标的历史运行数据 MUST 在目标本地可读，不依赖 source runtime、JSONL/SQLite/detail 真实路径或源 URI 在线解析。同 Session 用户子 Thread 默认按「同 Session 的用户子 Thread Fork 默认共享冻结前缀」经原 owner 引用冻结内容，源 Thread 删除按引用树处理。历史 owner 校验仍须对照捕获的不可变来源 binding、完整内容校验和 target catalog 归属；MUST NOT 为保留旧字节而跳过 owner/hash 检查或全局重定向任意 source URI。

复制型前缀默认 `detached`；source view 压缩、清理或 source thread 删除不影响已物化正文。独立 Session target 在 source Session 删除后仍可读历史及继续聊天。同 Session subthread 仍遵循所属 Session 的删除生命周期，删除整个 Session 时随之删除，不能宣称独立于所属 Session。

`pinned` 仅增加来源审计 retention，不成为 target 请求的读取路径。它 MUST 在 capture 前由既有 fork journal 建立唯一 durable claim；target commit 后只激活同一 claim，abort/target 删除先持久化 release intent，释放 target gate 后再单独释放 source claim。claim 与 lease 原子登记，无墙钟自动到期，不同时持两端 gate/事务。同 Session retention 只保护来源 view/detail；整个所属 Session 删除时先释放内部 claim，不允许 child 对所属 Session 形成自阻塞。跨端 pinned 仅在 source owner 支持对应 retention 能力且获得该操作授权时可用，否则明确拒绝。

#### Scenario: 删除源后独立副本仍可用

- **WHEN** detached target 位于独立 Session，已发布后删除 source Session
- **THEN** target 能读取自己的历史、已保留的引用正文、按资源处理回执复用或导入的附件，并接受新输入；没有 source 运行数据读取

#### Scenario: 同 Session subthread 随容器删除

- **WHEN** target 是同 Session subthread，source view 已被清理，随后删除整个 Session
- **THEN** source view 清理后，引用型和独立副本均可继续读取冻结正文。整个 Session 删除正常清理 target 及内部引用和 retention，不形成自阻塞

#### Scenario: pinned claim 与删除竞争

- **WHEN** 独立 target 的来源审计 claim 与 source 删除竞争
- **THEN** 删除先关闭准入则 claim 不建立；claim 先提交则删除报告具体 blocker；target 恢复仅激活既有 claim，删除/abort 定点释放且不同时持两端 gate

#### Scenario: 固定副本选中共享来源的继承历史

- **WHEN** 用户从共享 Thread 的既有冻结段创建 `pinned` 独立副本
- **THEN** 原冻结段继续由共享来源的创建回执保护。固定副本以原审计 claim 阻断包含该来源的删除，创建不要求来源已写入本地 Rollout。固定副本删除后按原回执释放 claim，来源可重新进入正常删除确认

### Requirement: Fork 物化必须可恢复提交

fork SHALL 使用既有 operation journal 固定请求 preimage、来源 snapshot、目标创建意图/归属、资源处理清单和 staging 发布状态。重复同一 fork key 返回原目标；不同来源、锚点、目标或继承选项不得覆盖同一操作。中间文件、索引、资源保留关系和 Goal 均不得提前成为可用 target。

系统 MUST 先完成来源校验及必要资源处理。复制型目标在发布前完成固定缓冲磁盘复制或所选正文依赖物化；引用型目标在发布前核验冻结依赖已持久可读，并与现有 Session 的新 child catalog 原子登记引用。失败只删除本次 staging、释放本次资源预留，不把原文件正文读入内存用于回滚，也不修改已有 Session/thread。发布后崩溃只按原 journal 确认或收敛资源回执；目标已 deleting/tombstoned 时释放预留，不重建目标或报告可用。必需资源无法保留时不发布；明确不继承的可选资源保留 unavailable 原因。

若显式继承 Goal，只允许新 Session main，创建新 Goal ID、复制 objective 和显式选定预算、用量清零、初始 paused，不恢复活动 Job。child 不能覆盖所属 Session Goal。调试方案仅在显式选择且 owner 支持目标处理时继承，发布前核验冻结的方案与目标配置，不复制活进程、端口或活动指针；历史锚点不捏造其当时的方案状态。

#### Scenario: staging 失败不留下半个 thread

- **WHEN** 磁盘复制、正文依赖或必需资源处理在发布前失败
- **THEN** 新目标在 catalog、右侧侧边栏和历史入口均不可用；仅清理本操作 staging/预留，source 和已有 target 容器保持原状

#### Scenario: 发布后恢复不重建被删除目标

- **WHEN** target 已发布但资源回执尚未终结，随后进程退出或目标被删除
- **THEN** 恢复按原 journal 和目标 fence 定点确认或释放，不重复导入、不复活目标、不以响应丢失推断未执行

#### Scenario: child 发布后的确认失败明确传播并可补齐

- **WHEN** child catalog 已提交，原目标 gate 内的附件 publication 确认或发布阶段观察失败，包括另一执行根已提交同 key 后的恢复确认
- **THEN** 原错误必须传播，不能将该失败当作 CAS 冲突并返回成功；保留已发布 child、原 capture、附件 claim 和结算事实，不清理或中止已发布目标。同 key 重试只补齐原确认与结算，不重新物化或创建 child，身份冲突仍明确拒绝

### Requirement: Fork 保留 checkpoint-level pending state

fork SHALL 如实保留复制范围内历史 checkpoint 仍留存的 channel、pending_sends 和 pending_writes，包括原 task path、顺序、serializer、BLOB 和 hash。已退役运行态依照 `rollout-checkpoint-storage` 保留历史坐标和仍需的通道依赖。`full_rollout_copy` 保留完整快照内的历史 checkpoint；`view_prefix_fork` 及其 `last_completed_turn_fork` 入口只保留正文依赖在所选成员及必需 backing 中闭合的历史 checkpoint，不为保留引用已排除正文的 checkpoint 扩大前缀或展开摘要的 provenance。未保留的来源 checkpoint ID 仍可作为 copy-origin 审计事实，不得宣称其原快照在目标可查询。

历史 pending state 与目标当前执行 head MUST 分离；目标读取历史时不恢复源任务，当前续聊不 dispatch 旧 pending tools。前缀目标的新 head 必须在准备目标历史的同一事务中、收敛要保留的来源 checkpoint 前，由唯一 checkpoint owner 从精确 seed 原样继承需要的非 messages channel 值、版本和序列化事实，messages 绑定目标有效 selection，排除明确属于源执行的临时控制 channel，并以新的 checkpoint identity 保存空活动 pending state。新 head 不是原 seed 的历史副本，不改写原 checkpoint 字节；安装与恢复共用同一内核。目标首次执行创建新的 execution/checkpoint，不以清空或改写保留的历史记录实现隔离。

#### Scenario: 历史 pending state 不启动旧任务

- **WHEN** 复制范围内正文依赖闭合的 source checkpoint 仍保留 pending sends/writes，target 读取该历史并开始新聊天
- **THEN** 历史pending字节、顺序与hash保持可核验，目标当前运行状态不领取或发送这些旧任务，新执行只消费目标新准入

#### Scenario: 前缀排除 seed 的旧正文

- **WHEN** 精确 seed 的 messages 或 pending 引用了前缀排除的正文，但其非消息 channel 是目标后继所需状态
- **THEN** 先从完整 seed 构造独立新 head，再限定目标可读取的原历史 checkpoint 为正文依赖闭合的集合；新 head 保留所需非消息值和版本、只消费目标 selection 且没有旧活动 pending，不为保住原 seed 展开全部历史正文

### Requirement: Fork anchor 具有明确包含语义

系统 SHALL 区分 `inclusive` 和 `before` 两种 item anchor。context view/reference 必须保存实际选择的逻辑 item 范围，Turn anchor 解析 MUST 使用 `TurnRecord.root_input_item_id` 作为用户交互起点，不得把 item 边界丢失或隐式扩大到物理尾部。

#### Scenario: Inclusive fork

- **WHEN** 用户从 B:3 创建 inclusive context fork
- **THEN** 子 view 包含截至 B:3 的有效 item，不包含 B:3 之后的旧后缀

#### Scenario: Before replay

- **WHEN** 用户编辑并重新执行 B:3
- **THEN** 新 view 只包含 B:3 之前的 item，再追加编辑后的 B:3 item 和新的后续 item

#### Scenario: 首个真实 checkpoint 带有未落盘的内存父 ID

- **WHEN** LangGraph 第一次提交真实 checkpoint 时携带一个尚未写入 SQLite 的初始内存 checkpoint ID
- **THEN** saver 将当前已提交 canonical selection 与完整 channel 快照作为根 checkpoint 保存，不写入孤儿 `parent_checkpoint_id`
- **AND** 从该首个 Turn 发起 retry/regenerate/replay 时，系统通过当前 checkpoint 与统一 resolver 取得所需前缀，不因缺少内存父 checkpoint 返回 500

### Requirement: 用户操作使用 Turn anchor，compaction 使用语义 Item anchor

系统 SHALL 继续允许用户可见的 rewind、replay 以及从历史 Turn 发起的上下文操作使用稳定的 `turn_id` 和 `inclusive`/`before` 语义；backend resolver MUST 通过 `RolloutCheckpointSaver` 读取已提交的 active-lineage source view，并解析到 `TurnRecord.root_input_item_id` 对应的 canonical item 起点。业务层和 projector 不得直接扫描 RolloutStorage、AppendWriter 或内部 context reader。内部 compaction、fork 和恢复流程可以直接使用细粒度 durable item anchor；interrupt 首先使用当前 stream 的内存 cursor/ItemDraft，只有需要跨重启恢复或审计时才保存对应的 item reference。request-only context reference 与 pending runtime notice 不属于 view，不能直接作为 durable operation anchor。Turn 入口由后端解析精确 view；消息 fork 入口固定点击 item，支持显式绑定其展示 view，后端按「Fork item 定位与前缀捕获保持一致」冻结真实来源，不要求调用方预知整体 revision，不传真实 offset 或物理 message 序号。全分支 item-only fork 定位与此处 Turn 的 active-lineage resolver 是不同的选择语义，不能借本项放宽 rewind/replay/compaction。

新建可执行 view 时 MUST 校验工具调用与终态结果的身份和顺序。rewind、replay、compaction、默认已完成 Turn Fork 和委派初始化等普通边界，若切点新产生缺失的结果配对，resolver MUST 返回 `tool-protocol-boundary-conflict`，保持原 view 且不创建目标 view、branch、checkpoint 或 prefix epoch。响应可以提供前后安全锚点元数据。适用「用户可从已提交的工具参数或结果创建分支」时，用户工具 Item Fork 可以冻结已提交、在截点缺少结果的调用。后续 view、再次 Fork 和独立复制沿用仍被选中的已冻结缺失关系，按原调用身份核验归属，不重新分类。每次真实 Provider dispatch MUST 校验实际请求中调用与回执的配对。

Turn anchor 对用户输入根和非用户任务根使用同一解析及工具闭合校验。只有可编辑的真实用户输入可走编辑后重发。重新执行自动化、委派或回报处理由对应业务 owner 重新接受并核验资格、来源及副作用。历史读取和 Fork 上下文不触发外部动作。

系统 SHALL 保留 item 级定位能力。自动 compaction、用户主动 compaction、重放和 durable interrupt finalization 均可以使用 canonical item 作为边界；不得因为 Turn 或 LangChain message projection 存在而把操作强制对齐到 message 末尾。实时 interrupt 可以只停留在内存 cursor，不能因此要求每个 raw chunk 都成为 SQLite anchor。所有 durable anchor MUST 明确记录 `inclusive`/`before`、source view/branch 和可恢复性，并使用当前格式的稳定语义Item身份；流式draft局部位置只作实时处理，不建立通用Part身份。任意字符/token offset、message数组索引或物理行号不得单独作为durable anchor。

#### Scenario: Turn 操作解析到 tool call 之前

- **WHEN** 用户从包含 reasoning、assistant output 和 tool call 的 Turn 发起 before replay
- **THEN** resolver 将 Turn 入口解析为 tool call item 之前的精确 anchor，保留前置 item，不构造或修改 LangChain message 来表达边界

#### Scenario: 语义 Item 流式中断

- **WHEN** stream 在 assistant_output item 的某个draft局部位置被用户中断
- **THEN** finalization 保存 partial 状态；只有跨重启恢复或审计需要时才保存 item 停止reference，恢复不会把该事实扩展为完整 assistant message

#### Scenario: item anchor 不属于 source view

- **WHEN** 调用方提交的 item anchor 不在目标 branch/view 的有效 lineage 中
- **THEN** 系统返回明确的 stale/unreachable anchor 错误，不按最大 message sequence 或最新 checkpoint 静默替换边界

#### Scenario: item anchor 切入 tool 调用与结果之间

- **WHEN** 普通 rewind、replay、compaction 或 Fork 的目标切点将调用与其匹配 terminal result 分隔，且该缺失关系未由用户工具 Item Fork 合法冻结
- **THEN** 系统返回 `tool-protocol-boundary-conflict`，保持原视图并返回可选择的安全 anchor metadata

#### Scenario: system reminder 位于新 Turn 之前

- **WHEN** source view 中最后一个执行因中断产生 pending runtime notice，随后用户提交新的普通输入
- **THEN** resolver 将新输入的 `root_input_item_id` 作为新 Turn 起点；pending notice 只按其 `notice_for`/assembly 关系参与请求，不因其 wire role 或物理位置取代新 Turn root

#### Scenario: 从被多次压缩的历史 Turn 发起操作

- **WHEN** 用户只提交 `turn_id=turn-1`，当前 active head 经历多次 rewind 和 compaction，最新 view 不再具有所需的原始 Turn anchor
- **THEN** 后端沿该精确 thread 的 active-head ancestry 查找最近可恢复所请求 Turn anchor、正文与 checkpoint/channel 状态的 view，并核验精确边界及 tool protocol closure；不使用其它分支的同 ID 替代
- **AND** 前端和调用方不需要知道 `view_id`，该 Turn 入口不改变 item-only fork 的全分支选择语义

#### Scenario: Compaction 切入 Turn 中间

- **WHEN** compaction 的 canonical item anchor 位于 Turn 中间且满足 tool protocol closure
- **THEN** compaction 保存精确 cutoff、摘要与保留成员，不强制对齐 Turn 或 LangChain message 末尾
- **AND** `context_view_turns` 只是完整可展示 Turn 的派生定位，不改变 canonical membership；Agent 的 `full` reader 依精确 view selection 恢复摘要与保留 item

#### Scenario: Turn 只有部分内容留在当前 view

- **WHEN** 用户通过 Turn 入口发起操作，但当前候选 view 只保留部分内容或 compaction summary，无法恢复所请求的精确 anchor 与必要正文
- **THEN** resolver 继续沿 active lineage 查找符合该操作边界及协议闭合要求的可恢复 view
- **AND** 没有合法来源时明确报告不可达或不可恢复，不把 summary-only view 冒充原始 Turn、不扩大用户选择；item-only fork 仍遵守其独立合同

#### Scenario: 同一投影消息内部存在安全语义切点

- **WHEN** 一条原assistant消息中的多个语义Item存在满足消息组重建、保护载荷和工具闭合的切点
- **THEN** compaction可以在该Item边界规划，不强制保留整条LangChain消息或整个Turn；原声明顺序及工具执行关系不因摘要被重排

#### Scenario: 从 Goal Turn 发起历史操作

- **WHEN** 用户定位或 Fork 一个 Goal 推进的 Turn，随后尝试使用普通用户消息编辑入口
- **THEN** 读取和 Fork 指向同一个真实根，编辑入口拒绝该任务根，不重新运行原 Goal 或外部操作

### Requirement: 所有 Turn anchor 操作共享解析器

系统 SHALL 由同一个 backend resolver 经 `RolloutCheckpointSaver` 实现 `turn_id -> active-lineage source view -> source checkpoint/channel state -> canonical item/content-part boundary`。Turn 入口的 fork、rewind 和 replay 不得各自扫描 JSONL 或按最大物理序号猜测来源。仅 item 的 `view_prefix_fork` 另按本 capability 的全分支有效 view 定位合同处理，不能将该语义用于放宽 Turn 入口。

#### Scenario: replay 复用 Turn resolver

- **WHEN** 用户以 `turn_id=turn-5` 编辑用户输入并发起 replay
- **THEN** 业务层先用统一 resolver 得到可恢复的 source view、精确 checkpoint/channel 状态及 root 对应的 `before` item boundary，再执行 rewind 与新的用户 acceptance
- **AND** 即使历史在 Turn 中间发生过 compaction，新 view 仍保留精确有序 membership，并核验 tool protocol closure，不把边界扩大为完整 LangChain message

### Requirement: Logical pruning 不破坏 active view

系统 SHALL 在精确 SessionThread owner 下通过 SQLite retention_refs 检查 active view、checkpoint、fork、审计和 pinned 关系后，才能标记旧 canonical item 范围为可 pruning。普通 pruning 只改变逻辑有效范围；物理 JSONL 回收必须是显式离线 compaction。

#### Scenario: Rewind 后清理旧后缀

- **WHEN** 旧 branch 没有 checkpoint、fork 或 retention 引用
- **THEN** 系统可以在 SQLite 中标记旧范围为可回收，并保持 active view 的显式 membership 完整

#### Scenario: 被 checkpoint 保留的历史

- **WHEN** 旧范围仍被历史 checkpoint 的 view 引用
- **THEN** pruning 必须拒绝该范围，并保留原始 canonical item

### Requirement: task 上下文初始化复用统一 fork 创建流程

`task` SHALL 在当前 owner Session 内创建 durable delegated child，并通过可选 `context` 对象选择历史初始化方式。省略 `context` 或 `context.mode=empty` MUST 保持空历史，仅使用本次冻结的任务 seed/reference；不得为实现空历史而捕获、复制或初始化父 Thread 的 rollout。

`context.mode=last_completed_turn_fork` SHALL 沿实际调用 `task` 的精确 parent Thread 选择最近完成的安全上下文，保留 requirement「Fork 支持三种独立模式」的 active-lineage、已完成 internal 来源及空来源行为。`context.mode=view_prefix_fork` SHALL 支持仅提交 `item_id`，并支持可选 `view_id` 与 `anchor_mode=inclusive|before`（默认 inclusive）；其定位、冻结和错误语义消费 requirement「Fork item 定位与前缀捕获保持一致」。来源固定为当前 execution admission 的 Thread，不接受模型覆盖为 main/sibling、其它 Session 或任意 URI。工具 schema MUST 按 mode 约束字段：empty/last_completed_turn_fork 不接受前缀 selector；view_prefix_fork 必须提供 item_id，且不要求模型查询或提交整体 history revision。未知 mode/字段、来源覆盖、无锚点或非法方向在委派前明确拒绝。本工具不暴露 `full_rollout_copy` 或额外资源继承选项。

task 的自动 item 定位 SHALL 在包含本次 task tool-call 的 canonical 调用记录已提交后进行。定位得到的最新 view 可以包含截止点之后的 task 调用或其它新增消息，但这些后缀 MUST NOT 进入所选可见前缀、目标当前执行或首个模型请求；若用户选定的锚点本身导致协议不闭合则明确拒绝。不得要求模型预知 task 调用落盘后的 revision，也不得将活跃 task 移入副本以满足边界。

是否为委派与是否继承上下文 SHALL 为两个独立维度。继承模式 MUST 复用既有 fork source preflight/capture、有效前缀选择、正文依赖闭包、物化、完成证明及清理内核，不新增 task 专用消息复制器、第二 journal 或恢复 writer。创建 owner MUST 在同一 `ThreadCreationRecord` 冻结任务、来源选择、实际 view/revision/anchor、委派身份与 member；先完成上下文物化及证明，再在同一 Session control 事务发布 child catalog、member 并创建初始 execution intent。MUST NOT 先公开创建 idle fork，再补登记成员、委派或发送 seed。

子 Thread 首个模型请求 SHALL 在继承的有效上下文之后消费本次冻结的任务 seed/reference，新的初始 execution 属于 child。来源已封存历史保持原 ID、时间、hash 与仍留存、属于复制范围的原字节；来源 Job、准入、未完成 task/tool-call、队列和自动续跑不得成为目标的活跃执行。父 Thread 正在执行时不得取消父执行、复制未闭合工具组或扩充冻结前缀来伪造安全点。默认额外资源不继承、必需正文依赖按既有资源合同处理；Goal 不进入 child 上下文初始化。

同一 parent Session/Job/tool-call/subagent-type 派生的 delegation key SHALL 收敛到同一 child、member、初始 intent 和 Job。请求 preimage MUST 包含调用方原始上下文选择，区分自动定位与显式 view；改变模式、item、方向、显式 view 或任务输入须报冲突。后端解析出的实际 view、revision、锚点、前缀与 capture SHALL 冻结在既有创建/捕获记录中，不能反向补成调用方重试时必须重新计算的输入。首次冻结后，重试和启动恢复只能消费原冻结选择或已有 capture，MUST NOT 重新选择 latest；原 capture 无法完成或完整性不符时沿原记录明确失败或中止。物化前后、发布及绑定的中断和故障沿同一原 owner 恢复或定点中止；发布前不可见，发布后不得倒删或创建第二个 Job。整个 Session 删除仍按原创建 holder、gate 和清理流程排空该操作。

普通公开 fork SHALL 继续创建 idle child，不登记 delegation/member、不自动执行或回报。`task` 的初始执行及后续结果回报沿既有 binder 与精确 parent Thread 路由。Goal 的实现迁移由 `add-workspace-persistent-tasks` 负责；本 requirement 仅消费其主线程归属、目标、预算、状态与续跑业务机制，不绑定现有 `GoalRuntimeService` 或另建 Goal 执行链。

#### Scenario: 默认 task 不读取父历史

- **WHEN** 模型省略 `context` 创建委派，父 Thread 已有历史或尚未物化 rollout
- **THEN** child 首个请求只有其自身初始来源与任务 seed/reference，父历史不进入；不建立 fork capture，也不为父初始化 rollout

#### Scenario: last_completed_turn_fork 使用调用者的安全前缀

- **WHEN** 一个 child Thread 正在调用 task，main 和 sibling 均有更晚历史
- **THEN** 新 child 仅继承调用者最近完成的安全上下文及本次任务，不继承 main/sibling、正在执行的 task 调用或父执行权

#### Scenario: task 调用落盘后仅凭 item 创建前缀分支

- **WHEN** 模型提交 `context={mode:view_prefix_fork,item_id:I}`，本次 task 调用已追加到来源历史并推进整体 revision
- **THEN** 后端在实际 caller Thread 定位并冻结 I 的最新有效 view 前缀，child 首个请求包含该前缀及自己的 seed/reference，I 之后的 task 调用和新增消息不进入；不因模型未提供新 revision 而失败

#### Scenario: task 显式 view 与方向不被自动替换

- **WHEN** task 提交 view_prefix_fork、item_id、view_id 和 before，另一个分支中存在更新的同 ID item
- **THEN** 仅从指定 view 截取不含锚点的有效前缀；指定 view 不可用、item 不在有效上下文或前缀不闭合时明确拒绝，不改选更新或更旧的 view

#### Scenario: 非法 task 选择在委派前拒绝

- **WHEN** task 提供未知 mode、无 item 的 view_prefix_fork、empty/last_completed_turn_fork 携带 selector，或覆盖来源 Thread/Session/URI
- **THEN** 工具 schema 在调用委派服务前明确拒绝，不产生 child/member/初始 intent

#### Scenario: 重试不追随父上下文变化

- **WHEN** 同一 delegation key 已冻结创建意图，此后父 Thread 追加历史或切换 active view
- **THEN** 重试及恢复使用原 frozen point/capture；相同输入返回同一 child，改变上下文选择报冲突，不重新捕获 latest

#### Scenario: 上下文与委派一起发布

- **WHEN** 创建在 staging、物化、catalog/member 发布或初始执行绑定边界中断
- **THEN** 原记录恢复或定点中止，未物化的 child 不可见；发布时 child、published member 与初始 intent 同事务可见，恢复不产生无归属 child、第二个 intent 或 Job

#### Scenario: 公开 fork 保持空闲分支语义

- **WHEN** 用户通过既有 fork API 创建同 Session child
- **THEN** 目标保持 idle，无 delegation/member、初始执行和自动回报，不因 task 复用创建内核而改变行为

### Requirement: Fork 测试 fixture 对单次操作施加固定期限

所有触发 fork 的测试 fixture SHALL 对单次 fork 操作施加固定 60 秒的单调绝对期限：浏览器场景从用户确认提交开始，API 场景从发出请求开始，直接服务调用从进入调用开始；fixture setup、弹窗中的用户思考时间和 fork 完成后的独立聊天不计入。操作完成以服务端可证明目标已 durable/published 的完成结果为准；跨 Gateway 场景中 `pending` 回执不算完成，必须等到 owner 确认。

同一次未完成操作的 HTTP 请求、phase wait、重试和恢复 MUST 共用最初的单调 deadline，不能在每个阶段、连接或重试时重新获得 60 秒。目标已完成后发起的独立幂等验证属于新操作，重新取得固定 60 秒。单次预算不可禁用或延长，测试套件总预算独立管理。

达到 deadline 时测试 MUST 明确失败并保留包含 target、operation/key、最后阶段、elapsed 与 `backend_state=unknown` 的诊断；不得据客户端超时推断后端已经停止、取消或回滚。为覆盖阻塞事件循环的同步工作，fixture 的外部 watchdog MUST 独立于被测进程观察同一个绝对 deadline，在写入并持久化该诊断后终止当前隔离测试运行；不得引入生产 deadline 协议或伪造失败后的成功结果。

耗时或性能优化短期不能完成时，实施 MAY 按用户裁定保留具名 TODO 并继续后续功能，记录原始命令、结果和未验证范围，等待其它功能完成后人工优化。对其它 OpenSpec 依赖不大的独立复杂边缘流程 MAY 采用相同延期方式，保留原验收与断言，待主体功能完成后人工处理。延期 MUST NOT 放宽本 requirement 的测试保护或把失败记为通过，也不豁免历史保真、目标/资源归属、授权、并发一致性及发布恢复合同。

#### Scenario: 一次 fork 的重试和恢复共用 deadline

- **WHEN** 同一次 fork 在初次请求、phase wait 或恢复请求中耗尽 60 秒
- **THEN** 测试明确失败并记录 `backend_state=unknown`，不能重置预算或将后端继续运行误报为已取消；若在 deadline 内恢复完成，则只以 durable/published 结果判定成功

#### Scenario: 已完成操作的幂等验证重新计时

- **WHEN** 一次 fork 已得到 durable/published 完成结果，随后测试独立重放同一幂等请求核验结果身份
- **THEN** 重放拥有新的固定 60 秒期限，原操作创建时间不会使它立即过期

### Requirement: rewind、compaction、fork 与 delegated thread 的边界不可混同

rewind、compaction 与 checkpoint branch MUST 只重建其 selected `SessionThread` 的 execution active view、source state、ToolSet applied binding 和 graph checkpoint；不得影响同一 Session 的 sibling thread。`history_replay` 是同 owner 的只读历史投影，遵守下述历史 view 合同，不属于 execution active view 重建。fork 按显式目标创建新 Session main 或既有 Session 的新 child，保留历史 local ID并以目标归属解析；其创建范围由本 spec 的 fork 合同定义。新 delegated execution 则在 parent Session 创建 child SessionThread，不得用 context fork 或新的 product Session 伪装。

#### Scenario: child thread rewind 不影响 main thread

- **WHEN** delegated child thread 从某个 item anchor rewind
- **THEN** 只有该 child thread 新建或切换 active view；main thread 的 canonical prefix、assembly、ToolSet binding、checkpoint 和 Turn ordinal 保持不变

### Requirement: history replay 使用只读 view selector，不替换 execution head

`history_replay` MUST 在所选 `(session_id, thread_id, checkpoint_ns)` owner 下创建不可变历史 view，并返回显式 `history_view_id`。它复用所选 source Turn、root 和 ordinal；不得创建 execution、切换 namespace 的 active branch、改变 branch status/head 或恢复当前 CSM/source、ToolSet/applied epoch。历史 view 和其 control snapshot 归现有 view owner，不维护第二个 execution head。

`get_tuple` 使用该 selector 时 MUST 校验 owner 和 `history_replay` view 类型后只读投影；`put` 或其它执行写入使用历史 selector 时 MUST 在任何持久化前明确拒绝。普通执行调用仍解析唯一 execution active branch/head。已有 rewind/compaction pending transition 的 target view、branch 和完整 payload 不得因历史读取改变或被重绑。`runtime_notice_consumed` 不是 seal 前持久化的 pending transition：同一接受 Turn 的 preparation 只可从该 Turn 冻结的 `RuntimeNoticeAcceptanceRef` 在内存中构造消费候选，不得将候选写成可由其它 owner 接管的 pending 状态；若该候选使本次 assembly 新增被排除的 selected ref，首个成功 seal 才在同一 SQLite 事务写入 consumption transition、acceptance ref、assembly 与 epoch。若没有新增排除 ref，则仍引用本次 acceptance，沿用已应用 epoch，不创建 consumption transition。消费事实和 `RuntimeNoticeAcceptanceRef` 归原接受 Turn，不得由 `history_replay` 重绑或转交后续 acceptance。`runtime_notice_consumed` 不作为 source restore/fork lineage boundary。

#### Scenario: 历史读取不替换当前执行状态

- **WHEN** 同 owner 已有 rewind/compaction pending transition，或已有与接受 Turn 绑定的 `runtime_notice_consumed` transition，调用方创建 `history_replay` 并用返回的 `history_view_id` 执行 `get_tuple`
- **THEN** 返回所选历史 projection，原 Turn/root/ordinal 复用且不新增 execution/model-call/dispatch；execution active branch/head、当前 CSM、ToolSet/applied epoch、rewind/compaction pending transition 和已提交 notice consumption fact 均保持不变，notice consumption 不触发 source restore

#### Scenario: 历史 selector 拒绝写入而新 Turn 可以继续

- **WHEN** 调用方对历史 selector 执行 `put`，或随后通过正式 acceptance 创建新的真实 Turn
- **THEN** 历史写入明确失败且没有持久化副作用；新 Turn 使用原 execution branch 的独立 root/acceptance/execution identity，只能从自身冻结的 acceptance selection 构造瞬时 notice-consumption candidate，并在自身首个成功 seal 中按原唯一 owner guard 原子提交；不得复用旧 Turn/execution 的消费候选或放宽 branch guard

### Requirement: Checkpoint 区分 canonical view 与 request-only assembly

checkpoint SHALL 将可恢复的 canonical context view、LangChain message projection 和某次请求的 `ContextAssemblySnapshot` 分开引用。checkpoint 可以记录当次请求应用过的 request-only prompt contribution 或独立 `ToolSetRef` 的 assembly reference、版本和 hash，但不得把合并后的 system/developer wire message、ToolSetSnapshot 或 tool definition 当作 canonical history 写回 view，也不得用当前 middleware 配置伪造旧 assembly。

精确恢复仍留存的原请求时，已选 ToolSetRef manifest identity（snapshot id、source revision、length、hash token、schema/policy version 和绑定 policy）必须作为 `context-plan-hash:v2` 的一部分逐字段校验。工具 schema/config 或 policy 变化生成新的 plan/hash。原请求退役后，checkpoint 仍可按原控制态恢复 canonical 历史，后续执行的新请求由当前配置参与组装。`ContextContribution.contribution_kind=tool_set` 非法。

#### Scenario: checkpoint 恢复动态 system context

- **WHEN** 某次执行使用了 skill 说明或 workspace/environment prompt，但这些内容没有被提升为 canonical item
- **THEN** checkpoint 恢复 canonical view 时不新增历史 message。显式恢复原请求使用保存的 assembly/request-only reference，分别报告请求已退役和冻结来源不匹配。

#### Scenario: checkpoint 恢复持久化系统通知

- **WHEN** 中断提醒或 compaction notice 已通过 append intent 成为 canonical system notice
- **THEN** checkpoint 的 view 可以引用该 canonical `runtime_notice` item；若它位于首个任务输入之后，当次请求只能按plan ordinal投影为独立user wire item，并与canonical identity保持可追踪但不互相替代，不得提升为中途system

### Requirement: Turn root、execution 和 finalization 在分支操作中保持稳定

分支操作必须使用统一的 `Turn.status` 闭合集合 `open | active | completed | completed_empty | interrupted | cancelled | failed | unknown`。合法转移为 `open -> active|cancelled|failed|unknown`、`active -> completed|completed_empty|interrupted|cancelled|failed|unknown`；只有显式 `resume_turn` 才允许 `interrupted -> active`，以及 reason=`execution_lost` 的 `unknown -> active`，且必须创建新的 execution。其它 terminal outcome 不可转移。`completed_empty` 是唯一的无 canonical output 正常终态名称；普通 `cancelled` 是吸收态；fork imported history 另由快照归属策略标记不可恢复，不改写原状态，两者均不能执行原 Turn 的 `resume_turn` 或 `dispatch_replay`，必须返回 `turn_not_resumable`；新执行只能通过独立的 `replay_as_new_turn` 创建新的 Turn。

Turn.status 转移表冻结为：

| 当前状态 | 允许的下一状态 | 条件 |
|---|---|---|
| `open` | `active`, `cancelled`, `failed`, `unknown` | acceptance 已提交后由执行启动或明确控制结果收敛 |
| `active` | `completed`, `completed_empty`, `interrupted`, `cancelled`, `failed`, `unknown` | terminal convergence 一次提交 |
| `interrupted` | `active` | 仅显式 resume，必须新建 `execution_id` |
| `unknown` | `active` | 仅 reason=`execution_lost` 的显式 resume，必须新建 `execution_id` |
| `completed`, `completed_empty`, `cancelled`, `failed` | 无 | terminal；对原 Turn 的 `resume_turn` 或绑定原 `turn_id` 的 `dispatch_replay` 不发生状态转移；`cancelled` 均返回 `turn_not_resumable`，新执行只能由独立 `replay_as_new_turn` 创建新 Turn |

回放操作必须分离：`history_replay` 只生成 projection，不创建 execution；`resume_turn` 只按上表复用允许恢复的原 Turn；`dispatch_replay` 表示把 Provider dispatch 绑定到原 `turn_id`，对普通 `cancelled` 和所有 fork imported historical execution 都返回 `turn_not_resumable`；`replay_as_new_turn` 才是显式的新 Turn 创建操作，创建新的 Turn/root/acceptance/initial execution 并以 `replay_of_turn_id` 保存 lineage。`replay_as_new_turn` 后续可以进行 Provider dispatch，但不是原 Turn 的 `dispatch_replay`，同一 API 语义不得同时返回错误并创建新 Turn。fork imported history 不允许任何同 Turn resume 或 dispatch replay；快照不因该拒绝重写源历史状态。

checkpoint、branch 和 view SHALL 保存 Turn 的 `turn_id`、owner-thread-global 且不可重排的 `turn_ordinal`、不可变 origin `source_branch_id`、原 acceptance 身份及存在时的 `accepted_ingress_id`、`acceptance_idempotency_key`、`root_input_item_id`、execution/model-call lineage 和 `final_item_id` 引用。在同一 `(session_id, thread_id)` owner namespace 内，派生 branch/view 只能复制既有 Turn/item 的引用，不得复制或重新编号 TurnRecord；无新用户输入的 continue/resume 只有在 Turn.status 转移表允许时才继续原 Turn并创建新的 execution/model-call identity。`history_replay` 是唯一可以复用 source Turn/root 的历史 projection，不创建 execution；显式 `replay_as_new_turn` 必须创建新的 Turn/root/acceptance/initial execution，并在 active view 登记新的 `logical_turn_ordinal`，source history 可以作为前缀复制或引用但 source Turn/root 不能成为新 Turn 的 root，并用 `replay_of_turn_id` 关联。跨 owner fork MUST 保留历史 local ID、root、业务序号和 acceptance 事实，以目标资源根及冻结 namespace binding 区分全局归属；不逐项 remap 或重算历史 admission/hash。复制历史不可恢复，fork 后新输入 MUST 在目标选定 thread 创建新的 Turn/root/acceptance/execution 和当前 branch；新业务序号不得与已导入历史冲突。retry/resume 不得复用已经提交的 output item identity；没有成功 finalization 时不得以最后一个 assistant item 替代 `final_item_id`。`context_view_turns.logical_turn_ordinal` 是 view-local 唯一顺序，必须和 owner-thread-global `turn_ordinal` 分开；上述新 Turn 操作不能被解释为绑定原 Turn 的 `dispatch_replay`。

#### Scenario: resume 不创建伪造 Turn

- **WHEN** 用户从被中断的 execution 执行 continue/resume，且没有提交新的用户输入
- **THEN** 新 branch/view 可以继续原 Turn 的 root，并记录新的 execution/model-call lineage，不创建第二个 `TurnRecord`、`root_input_item_id` 或全局 `turn_ordinal`

#### Scenario: 新用户输入创建新 root

- **WHEN** pending runtime notice 之后提交一条普通用户输入
- **THEN** 系统创建新的 `turn_id`、全局递增的 `turn_ordinal`、新的 root input item 和新的 origin `source_branch_id`；pending notice 只能通过 ambient/assembly relation 参与请求，不改变新 Turn 的 root

#### Scenario: 同一 owner thread 内 history_replay 复用 Turn 但不隐式执行

- **WHEN** 从已有 Turn 的 inclusive 或 before anchor 在同一 `(session_id, thread_id)` 内创建 branch/view
- **THEN** 新 history view 复用原 `turn_id`、`turn_ordinal`、`source_branch_id` 和 `root_input_item_id`，并为该 view 登记自己的 `logical_turn_ordinal`；复制或加载 view 不产生新的 execution，`history_replay` 也不产生 execution，只有符合 Turn.status 转移表的显式 `resume_turn` 才新增 execution/model-call lineage

#### Scenario: 同一 owner thread 内 replay_as_new_turn 创建新 active Turn

- **WHEN** 从已有 Turn 的 inclusive 或 before anchor 在同一 `(session_id, thread_id)` 内明确选择 `replay_as_new_turn`
- **THEN** 新 active view 可以复制或引用 source history 作为上下文前缀，但必须登记新的 target-local `turn_id`、新的 `user_input` root、acceptance、initial execution 和新的 view-local `logical_turn_ordinal`；source Turn/root 仅作为前缀或 lineage，不能成为新 Turn 的 root
- **AND** 新 Turn 的 Provider dispatch 绑定新 `turn_id`，该操作不是 source Turn 的 `history_replay`、`resume_turn` 或 `dispatch_replay`

#### Scenario: 跨 owner fork 保留 local ID 并创建新归属

- **WHEN** 从 source thread 通过任一 fork 范围创建新的 target main 或 child
- **THEN** 历史 local ID、root/acceptance、时间及 hash 保留，读取只落到目标本地 snapshot；target 的全局身份由新归属确定，旧执行不可恢复，新输入或 replay_as_new_turn 才创建新身份

#### Scenario: root lookup 与 view 顺序分离

- **WHEN** 同一 Turn 出现在两个不同 fork lineage 的 view 中
- **THEN** resolver 先按 view lineage 定位 `context_view_turns`，再解析同一个 `root_input_item_id`；每个 view 可有不同 `logical_turn_ordinal`，不得按 `MIN(item_sequence)`、wire role 或 view 第一条 item 创建第二个 root

### Requirement: 跨 Session copy 必须冻结 source 后再写 target

适用独立副本的 Fork SHALL 在来源端固定精确 thread/view/checkpoint revision、SQLite 一致读取范围、JSONL committed byte 上界、所需正文清单及必要资源引用。source read guard 只覆盖来源捕获；来源 snapshot 完整发布后释放，后续只消费冻结文件/manifest，不回读当前 source、隔离节点或磁盘扫描补齐。删除先关闭 source 准入时捕获失败；捕获先行时删除等待 guard 释放。同 Session 共享前缀的保留与发布按「同 Session 的用户子 Thread Fork 默认共享冻结前缀」执行。

`full_rollout_copy` 的完整快照 MUST 使用 SQLite 一致快照及分块文件复制。来源持有共享前缀时，捕获 owner 按来源的已提交历史索引和冻结引用读取选中的原字节，写入独立制品及其实际 locator，不能复制祖先整库。两个前缀模式 MUST 按「前缀 Fork 的来源捕获只读所选范围及必要依赖」冻结所需事实和正文。三种模式均不得全量解析历史 JSON、累计全部 item、relations 或 identity mapping，或逐项重算业务 hash。允许分块字节完整性校验。正文内存 MUST 由固定缓冲区和有界批次控制，不随历史正文大小增长；target 第一次历史读取和发送也必须先按索引与输入预算选择，再读取所需正文，不能把全量加载推迟到首次发送。

target 创建/发布与 source gate/guard 阶段 MUST 分离；同 Session 两个 thread 复用同一 Session gate并按阶段使用，不递归取得两个 gate。跨端由 source owner 导出冻结 artifact、target owner 流式接收并 staging/发布，复用统一 Gateway 路由，不把远端业务库真实路径或数据库连接交给调用端。source/target 任一失败按原 operation 和回执恢复，禁止双端同时持锁或事务。

workspace managed attachment 目录及其原件版本 MUST NOT 进入 source/thread staging 重复复制。仅当统一资源目标处理结果要求 target 保活或导入时，才由附件 owner 建立精确 operation 绑定的 claim/预留；已有独立 workspace 生命周期的可读引用不建立多余 copy claim。claim 在释放 source guard 前完成必要保活，target catalog 发布前不提前授权预留引用。

资源保留/导入必须继续兑现原目录 owner 的 attachment claim/settlement、精确关联及工作副本释放合同：需要 claim 的操作预登记 claim ID/hash 与 publication preimage，状态为非终态 `preparing|published_pending_attachment_commit` 或终态 `committed|aborted|target_deleted`；finalizer 与 target 删除竞争目标 gate。finalizer 先行则完成保留并进入 committed，删除按正常引用释放；删除先行则释放 reserved 或已 committed 的精确 target 引用并进入 target_deleted。未发布失败只释放本 operation 预留。无 claim 的复用不创建 settlement record；不扫描 digest 补 claim，不按 digest 合并目录身份、不复用其它操作 claim、不在非终态 record 下隔离目标、不让恢复复活 target。

#### Scenario: source capture 与删除双顺序

- **WHEN** capture 先取得 source read guard，或删除先关闭 source fence
- **THEN** 前者完成冻结后释放 guard，source 可删除而 target 只读 snapshot；后者明确失败且零可见目标，不从隔离节点补读

#### Scenario: 源并发追加不污染快照

- **WHEN** source 在冻结 SQLite revision 和 committed offsets 后新增 item 或切换 view
- **THEN** target 只消费原冻结范围；数据库、JSONL 和 detail 不混用不同修订，旧 bytes/hash 不变

#### Scenario: 磁盘快照复制与后继读取有界

- **WHEN** 对已提交历史进行完整复制、删除独立 source 并在 target 读取历史及发送新消息
- **THEN** 复制使用固定缓冲和有界批次，无全量 JSON 解析、item/relations 累积或逐项 remap；历史字节/hash 保持，后继读取和首次请求按索引与输入预算选择正文，失败 staging 可定点删除；验收不设固定数据体积或专门的大数据峰值内存门

#### Scenario: 复用附件不复制字节且不留保活空窗

- **WHEN** 同工作区 target 复用已有 managed attachment 目录，source 的精确 Thread 关联随后释放，工作副本释放与 target 发布并发
- **THEN** 原目录 owner 复用稳定目录身份，按其锁、占用及 claim 事实建立精确目标关联或必要保活；预留不提前授权，删除/恢复仅结算本操作关联与 claim，不按 digest 合并目录或从 live 内容补造过去版本

#### Scenario: 跨端中断与目标删除按原回执收敛

- **WHEN** 远端传输中断、发布响应丢失，或资源 finalizer 与 target 删除竞争
- **THEN** 未发布 staging 清理；已发布目标按既有 operation 查询真实结果，删除先行时释放精确预留且不得复活；无双端 gate/事务，无本地同名目标回退

### Requirement: Fork 必须提前解析正文引用并区分来源审计

`view_prefix_fork` SHALL 在发布前沿 typed 正文引用确定必要依赖，固定引用的完整 owner、local ID、revision/hash/length。复制型目标读取依赖并形成独立可读的本地正文集合。同 Session 引用型目标核验依赖的原提交及保留事实，由原 owner 读取选中正文时校验其字节，发布时不为引用重读整个前缀。依赖可以位于所选 view 可见前缀之外，其存在不增加可见成员或模型输入。顺序仍由选中 view 的 membership/selection 决定。base/delta、multipart、tool protocol 与所选 assembly 所需 detail 按各 owner 合同核验。缺失、版本漂移或越权明确失败。

引用遍历 MUST 去重、防环并按索引、有界批次和固定缓冲执行，不把所有引用正文同时保存在内存。摘要的 provenance、纯 lineage/audit 只保存事实，不无限展开被摘要替代的历史；正文中的普通 URI 字符串不当作 typed 依赖，不扫描替换。附件或其它资源引用消费统一目标处理入口，不因此隐式激活技能、恢复 Goal 或访问源会话。

#### Scenario: view 外正文依赖可在目标本地解析

- **WHEN** 选中 item 引用同 view 外的正文，且该正文又有必要 typed 引用
- **THEN** 发布前解析并保留所需依赖，复制型目标只物化一次重复依赖，引用型目标共用冻结依赖；源 view 清理后目标仍可读，依赖不自动成为额外可见消息

#### Scenario: 摘要来源不复活完整旧上下文

- **WHEN** 摘要 S 只以 provenance 指向大量已压缩 item
- **THEN** target 继承 S 和选中成员，不读取或加入所有被摘要历史；缺失的必需正文引用与可保留的审计来源有不同结果

### Requirement: Fork 来源与目标必须使用统一资源 URI

fork SHALL 用资源 URI 定位 source thread 及 target 容器，用并列结构化字段表达 view/revision、anchor、范围、资源继承和 `new_session_main|new_child_thread` 创建意图。source Session 入口明确规范化为其 catalog main thread；显式 child 来源不得回退 main。target 不存在时 URI 指向已有 Workspace/Session 容器，发布后返回新目标的完整身份与 URI；不覆盖、合并或恢复既有 thread。既有生成策略明确要求新 Session 时 MUST 显式传 new_session_main，不受消息 UI 的 subthread 默认值影响；委派仍按既定 seed/任务合同创建 child，不因此隐式继承整条 main history。

URI 的 kind/模板及规范化只由统一寻址 owner 登记；Session/Thread/Workspace 容器均为领域目标，不伪装为文件目录。目标固定 Gateway、Workspace 和目标 Session，不依赖当前激活工作区。当 `new_child_thread` 的目标 URI 是某个已存在 Thread 时，owner 必须核验该 Thread 属于 URI 中的 Session；该 Thread 只用于定位目标 Session，不建立新 Thread 的 parent-thread 关系。source URI 独立保留来源 Thread 与 fork context lineage；不得从目标 URI 推导 source lineage 或目标 parent-thread。跨端操作要求 source 读取/导出和 target 创建/导入的对应授权；send/read/wait grant 不能升级为 fork 授权。不可达、不支持或目标 fence 已关闭时明确失败，无本地同名回退。

发布回执 MUST 返回由创建 intent 冻结的 `target_gateway_id`，以及 `session.workspace_id`、`session.session_id`、`thread_id` 和对应 URI。接收方后端使用统一 URI grammar 核验 URI 与固定目标和发布身份一致；客户端消费结构化身份匹配已登记的 Gateway/Workspace 路由，不自行拆解 URI 推导路由。缺少身份、目标未登记或登记不唯一时明确报错，不使用当前激活目标补全。

#### Scenario: 同 Session 默认目标是新 subthread

- **WHEN** 用户未修改目标，从当前 main 或 child 的消息底部发起 fork
- **THEN** 在该来源所属 Session 创建新 child，来源关系指向精确 source thread；不新建导航子 Session，不复用旧 child，不自动执行或回报

#### Scenario: 本地和跨端目标共用创建意图

- **WHEN** 用户显式选择本地/远端 Workspace 的新 Session main，或已有 Session 的新 child
- **THEN** 同一 fork 合同在指定目标端 staging 和发布，返回真实新目标 URI；目标不可达、未授权或不支持时明确失败，不改变默认工作区

### Requirement: Fork 引用资源必须按统一目标处理合同复用或迁移

fork SHALL 具名消费 `virtual-resource-addressing` requirement「资源目标处理必须复用 owner 事实并单点决策」。附件、工具输出、detail、技能来源及可选业务资源都走同一检查入口；生命周期与实际副作用仍由其领域 owner 执行，不按模式名维护附件/调试等平行复制矩阵。

默认继承所选上下文正文，不额外复制资源；同一权威工作区存储域内可读的共享资源按属性复用，不把不复制误报为不可用。只有生命周期需要时建立目标保活；显式选中的跨域资源按目标能力导入或复用目标已有内容。未选择跨域附件等额外资源时保留历史引用并明确 unavailable 原因，不借 source URI在线补读。运行必需正文不能按可选附件遗漏处理。

从引用型子 Thread 制作独立副本时，Fork SHALL 按冻结选集处理继承附件，由附件 owner 按独立目标的实际生命周期登记必要保活。

#### Scenario: 同工作区共享附件默认复用

- **WHEN** 用户保持默认继承选项，同工作区 source item 引用已有共享附件
- **THEN** target 跳过正文复制和逐项身份重造，由 owner 核验可读性及必要保活；原正文引用可展示可用，不恢复其它资源或运行态

#### Scenario: 冷分支中的继承附件随独立副本保留

- **WHEN** 同工作区的引用型子 Thread 仍只读共享前缀，用户从它创建独立 Session 副本并删除来源 Session
- **THEN** 目标按照自己的资源处理回执用原附件引用读取正文，附件保活不依赖来源 Session 或其 Thread 的运行目录

#### Scenario: 跨域附件未选择继承

- **WHEN** target 位于不同存储域且用户未选附件继承
- **THEN** target 仅保留正文和历史附件引用，明确标记未继承，不下载附件、不读取源 URI、不伪造可用目标引用

### Requirement: 消息 fork 弹窗与侧边会话共用创建机制

消息底部 fork 按钮 SHALL 打开包含来源、目标、继承选项的界面。默认显式绑定点击 item 所属的 source view，以 `inclusive` 的 `view_prefix_fork` 截止该 item；展示时的整体 revision 仅为观察信息，最终冻结按「Fork item 定位与前缀捕获保持一致」执行。默认 target 为该 Session 新 subthread，引用冻结前缀，不额外复制资源/Goal/调试或运行态。界面显示来源、截止消息和目标，URI 可在定位详情中查看；不能默认扩大到完整 Turn 或最新消息。item-only 是没有显式 view 时的定位默认值，不覆盖消息按钮已经明确选择的展示 view。

确认时 MUST 校验原绑定；源新增消息或切换激活工作区不能改变本次范围和目标。按锚点的 Fork 合同检查协议。合法工具 Item 选点直接使用精确锚点。其它协议冲突展示错误和可选择安全锚点，保持原选择。创建成功后默认在主窗口右侧侧边栏打开该新 subthread，保留主会话选择且等待用户输入；关闭侧边对话只关闭展示。侧边会话新建、消息 fork 和已有 fork 创建入口消费同一合同，打开已有 thread 不再次 fork。显式创建独立 Session 或远端目标时按返回的精确归属导航，不将其误挂入当前 Session。

#### Scenario: 消息按钮默认创建可聊天侧边分支

- **WHEN** 用户点击已提交消息的 fork 按钮并接受默认值
- **THEN** 弹窗展示截至点击 item 的 view 前缀及当前 Session 新 subthread；确认后出现真实 catalog child，在右侧侧边栏可读继承正文并发送新消息，不启动旧执行或改动主线程聊天

#### Scenario: 选择未变而工作区切换

- **WHEN** 弹窗打开后用户切换工作区或源新增后续消息
- **THEN** 指定 view、点击锚点、前缀成员与目标保持原绑定，无关尾部追加不因整体 revision 变化而单独失败；无法证明前缀一致时明确失败，后续消息不进入副本

### Requirement: Fork item 定位与前缀捕获保持一致

`view_prefix_fork` SHALL 接受仅有稳定 item 身份的范围选择，view 为可选显式约束；inclusive 默认包含该 item，before 排除该 item。来源必须先由入口确定精确 `(session_id, thread_id)` 及所属存储域。自动定位 MUST 只在该 Thread 的所有已提交分支/view 中查找，不局限 active view 或其祖先链，不跨 Thread、Session 或存储域查询裸 item ID。复制保留的相同历史 ID 不赋予跨 owner 定位能力。

自动候选 SHALL 是包含该 item 且将其选入有效上下文的 view；仅有 hidden/backing membership、压缩 provenance 或物理 JSONL 记录不能成为候选。后端 MUST 按来源 owner 的 view 创建/发布持久单调顺序选出最新候选，不按墙钟、item 物理序号、checkpoint 最新时间或 ID 字符串猜测。显式指定 view 时仅校验该 view，不转入自动查找。无候选、item 未提交或未选入有效上下文、view 不属于精确来源时明确拒绝，不以其它 Thread 的同 ID item 补齐。

选定 view 后 SHALL 冻结截至锚点的精确有序成员和所需正文依赖，并核验归属、已提交的完整性事实和该操作适用的工具协议边界。读取正文时继续校验 hash/length。用户工具 Item Fork 按「用户可从已提交的工具参数或结果创建分支」处理前缀中的缺失结果。空白处快捷 Fork 按其独立的同 view 上界选点合同解析一次确定锚点。确定锚点之后，协议或正文校验失败保持该候选和请求范围。锚点之后的结果、调用、消息与任务不进入可见前缀。必要 backing 按原正文依赖合同处理，后缀成员不凭借共享 backing 进入目标模型输入。

定位、前缀冻结和 source capture SHALL 使用同一一致性快照，或由既有来源 owner 的相应保护覆盖直至捕获完成；source 生命周期准入和删除 fence 保持原合同。不得存在先查 revision、释放保护、再按当前来源捕获并因无关追加失败的窗口。整个 history revision 严格相等不是前缀一致性的业务条件，MUST NOT 通过简单移除所有校验、将 `==` 改为 `<=` 或把旧 revision 自动改填当前值实现。后端须证明所选 view、锚点、有序成员和依赖与实际 capture 一致；不能证明时明确拒绝。

调用方可选的整体 revision 仅记录其观察位置，不是前缀冻结凭证；后端回执、创建记录和 capture manifest SHALL 保存本次一致快照实际取得的 view/revision、锚点、方向、前缀与完整性事实。固定后的 capture revision、SQLite/JSONL committed 边界、正文 hash 及来源/目标 owner 校验仍须严格一致，不能把接受外部过期观察 revision 的规则用于放宽已冻结原件校验。完整磁盘复制及 rewind/replay/compaction 等其它操作的 revision/CAS 规则不因本 requirement 改变。

首次冻结后，同一 idempotency/tool-call 身份的重试和启动恢复 SHALL 复用原 view、锚点、方向、前缀和 capture；父新增 view、切换 active 分支或追加消息不触发重选 latest。改变调用方 selector 返回冲突。已冻结但捕获未完成时只能按原记录继续并核验原前缀，或由原 owner 明确失败/中止，不可重新定位。捕获、物化、证明、发布、清理和恢复复用既有 fork owner 与日志，不增加独立消息复制器、恢复链或未经必要性分析的复杂凭证系统。

#### Scenario: 跨非 active 分支选取最新有效 view

- **WHEN** 来源 Thread 的 active view A 与非祖先分支 B 的 view 均将 I 选入有效上下文，B 的提交创建顺序更新，调用方仅提供 I
- **THEN** 自动选择 B；即使另一个 Thread 的同历史 ID item 所属 view 更新，也不影响选择

#### Scenario: backing item 不构成有效候选

- **WHEN** 较新 view 只将 I 保留为 hidden backing 或 provenance，较旧 view 将 I 选入有效上下文
- **THEN** 自动选择最新的有效上下文候选；只有 backing 且无有效候选时明确拒绝

#### Scenario: 显式选择不追随自动最新 view

- **WHEN** 调用方指定 view A 和 I，另有更新候选 B
- **THEN** 只冻结 A 的 I 前缀；A 无效时拒绝，不替换为 B 或回退其它 view

#### Scenario: inclusive 与 before 使用相同来源

- **WHEN** 所选 view 有效顺序为 S、C、I、E，调用方分别选择 inclusive 和 before
- **THEN** 可见前缀分别为 S、C、I 与 S、C；E 始终被排除，before 仍要求 I 是来源有效锚点，正文 backing 不改变可见成员

#### Scenario: 最新候选失败不回退旧 view

- **WHEN** 最新有效候选截至 I 的前缀切开 tool-call/result group 且不符合用户工具 Item Fork 的冻结条件，或必需正文缺失，即使旧候选可以通过校验
- **THEN** 明确返回协议边界冲突或正文不可用错误，无可见目标，不回退旧 view、不移动 I、不加入 I 后的结果

#### Scenario: 无关尾部追加不制造 revision 竞态

- **WHEN** 来源在定位与捕获期间尝试追加 I 后的消息，或提交方携带的观察 revision 已因 task 调用追加而过期
- **THEN** 原 owner 保护或同一快照保证捕获选定前缀一致；不单因整体 revision 变化失败，也不混入后缀；已冻结 snapshot 的 revision/hash 校验仍保持

#### Scenario: 冻结后重试与故障恢复不换来源

- **WHEN** 创建在定位冻结、capture、物化或发布/绑定边界中断，随后父 Thread 新建更晚候选或切换分支
- **THEN** 重试/恢复继续原记录及 capture，收敛到原 child/member/initial intent/Job，或定点中止；删除沿原 holder/fence 清理，不重选 latest、不复活删除目标

#### Scenario: 同键更改 selector 在 HTTP 入口明确冲突

- **WHEN** 调用方沿公开 fork 或目标创建 transfer 入口复用原 idempotency key，但改变显式 view、item、方向或模式
- **THEN** 沿原创建 owner 拒绝该请求并返回 HTTP 409，保留同一请求的 request_id；原创建意图、capture 和目标身份不变，不重新定位或创建第二个目标；内部完整性 RuntimeError 仍作为服务端故障暴露，不归类为客户端状态冲突

### Requirement: 压缩后所有执行和查询投影使用同一权威view

active view selection SHALL 是当前有效上下文的唯一权威；Graph messages、Agent Context、replay、fork、历史及模型请求都必须通过原上下文owner解析其明确view。应用compaction时必须保存与checkpoint恢复一致的view绑定及必要channel版本，旧内存messages不得重新追加已排除成员。不得再维护按 `_summarization_event` 消息offset切割的独立有效上下文或空模型回复驱动的压缩续跑链；过去checkpoint事实保持不可变，但不作为当前读写的兼容fallback。

#### Scenario: 应用候选后Graph保存旧内存通道
- **WHEN** view已切换为摘要与保留尾部，下一Graph checkpoint仍携带压缩前messages
- **THEN** 原owner依据已提交view及其恢复绑定核对／拒绝过期输入，不复活旧成员、不重复追加summary；后续真实请求及Agent Context显示同一selection

#### Scenario: replay穿过多个压缩边界
- **WHEN** 原Thread多次压缩后从合法历史anchor执行replay
- **THEN** 使用该anchor解析得到的权威来源view及原协议闭合事实，不按最新event的旧数组索引截另一份历史；新分支和当前查询均沿原owner恢复

### Requirement: 用户可从已提交的工具参数或结果创建分支

Thread Transcript SHALL 为已提交的 `tool_call` 参数区域和已提交的 `tool_result` 结果区域分别提供 Fork 操作。动作使用该区域的 canonical Item、其实际展示 view 和精确来源 Thread，默认 `inclusive`。来源 Turn 或工具仍在运行时，已提交且属于有效上下文的工具 Item SHALL 可用。流式草稿、未完成的参数及展示专用事件不能充当锚点。若用户选择明确合并显示的一组同类成员的整组动作，来源 owner SHALL 按该组在同一 view 的有效上下文顺序取最后一个成员。共享 assistant 消息不改变单个工具区域的选点。

来源 owner SHALL 在原预检和捕获边界识别冻结前缀内缺少匹配终态结果的完整调用。资格限于用户显式工具 Item Fork、按「Transcript 空白处快捷 Fork 选择最近合法 Item」解析到工具 Item 的操作，以及子分支对已冻结关系的继承。调用身份 MUST 可按来源 owner、ModelCall 和工具调用身份唯一解析。配对复用项目已有的载体归并规则，作用域为实际截点内的已选成员。经过原身份验证的同一真实调用或结果的 stream 与 checkpoint 载体可归并。截点外载体不能替换或屏蔽截点内记录。若前缀内没有匹配结果，截点外结果和尚未提交结果均按本次快照缺失处理。归并后仍重复、歧义、身份或顺序冲突、孤立结果、参数不完整及必要正文缺失 MUST 明确拒绝。受保护消息组无法合法投影所选成员时 MUST 返回明确错误。快捷和高级入口均在合法时保留精确选点。

目标 SHALL 通过现有 Fork 创建链路冻结前缀、锚点和缺失结果关系，随原创建记录及捕获证明恢复。目标创建完成后等待新输入。继承工具在目标历史中可显示「分支截点尚无结果」，不能显示为目标正在执行的工具。随后原线程新增结果不改变冻结关系，原 Job、工具 attempt 和运行句柄仍由原线程持有并结算。所有后续目标请求均可使用仍然可见的冻结关系，按「工具 Item Fork 的缺失结果在请求投影中闭合」处理。后续合法视图变更保留所选继承调用的冻结关系，隐藏或压缩掉该调用时停止投影其回执。新产生的普通调用仍执行各操作原有配对校验。

工具 Item 预检和创建后的 Workbench 打开 SHALL 遵守现有交互延迟预算。预检计时至完整选点响应，打开计时至正确目标 Thread 的 Composer 可输入，源工具等待和外部 Provider 等待分别记录。

#### Scenario: 工具运行时从参数创建分支

- **WHEN** 已提交的响应依次含文本 A、调用 B 和调用 C，两个工具仍在运行，用户右击 B 参数并创建分支
- **THEN** 目标截至 B 参数，保留 A 和 B，排除 C，准确记录 B 缺少结果，目标可输入新问题，原线程继续运行
- **AND** B 参数仍是流式草稿时，该操作暂不可用

#### Scenario: 从先返回的并发结果创建分支

- **WHEN** 已提交顺序为 A、调用 B、调用 C、结果 B，结果 C 随后才提交，用户选中结果 B
- **THEN** 目标截至结果 B，保留 B 的真实结果并冻结 C 缺少结果的关系。结果 C 在预检后、捕获时或捕获后提交均不进入该前缀

#### Scenario: 合并显示区以所属组的末项为锚点

- **WHEN** 参数区明确提供 B、C 整组 Fork，另有各自的工具参数动作
- **THEN** 整组动作以该参数组在来源 view 中的最后一个成员 C 截止，单独点 B 仍以 B 截止，卡片内后来显示的结果不改变参数动作

#### Scenario: 截点后的 checkpoint 载体不替换已选结果

- **WHEN** B 已有有效的 stream 结果，等价的 checkpoint 载体出现在该结果之后，用户选中较早的结果创建分支
- **THEN** 分支保留截点内 B 的真实回执，不补请求专用缺失回执，也不读入后一载体。若两个经过验证的等价载体均入选，模型请求只投影一个结果。身份冲突的两条结果明确拒绝

#### Scenario: 来源追加结果后恢复冻结分支

- **WHEN** 源线程在捕获完成后提交结果，目标重启并重试同一创建操作或再次发送消息
- **THEN** 复用原锚点和缺失结果关系，读取本地冻结前缀并可继续聊天，原结果和工具执行只在原线程结算

#### Scenario: 缺失结果与损坏协议按证据区分

- **WHEN** 参数或结果在所选 view 的归属不明、结果的调用身份冲突，或选中结果在前缀内缺少其原本的声明
- **THEN** 来源 owner 拒绝发布，保持原选择和历史，返回具体冲突

#### Scenario: 原工具等待不拉长预检或目标打开

- **WHEN** 源工具仍被测试闸门阻塞，用户通过真实 Workbench 完成参数 Fork
- **THEN** 完整预检响应和可输入的目标 Composer 均在各自现有预算内到达，源工具可以在目标首个请求发出后继续等待

### Requirement: Transcript 空白处快捷 Fork 选择最近合法 Item

Thread 编辑器的 Transcript 空白处 SHALL 提供「分支到子线程」和「分支到子会话」，沿现有快捷 Fork 创建目标。Transcript 两侧留白、消息间隙和尾部留白属于此入口。消息、工具、链接、输入控件与嵌入编辑器沿用自身菜单，Composer、状态栏、滚动条和右侧资源区不归此入口。

打开菜单时 SHALL 固定当前 Thread、当前展示 view 和点击处的候选上界。同一行侧边留白以该行在主时间线的已提交 Item 为上界，行间或尾部留白以前方最近的已提交时间线位置为上界。工具卡随调用行承载时，卡片内归并的后到结果不改变该行及相邻留白的位置。要以结果为边界，使用结果区域的精确菜单。若原历史窗口能证明本位置确为可见时间线尾部，则可使用该窗口已发布的尾部边界。前端只用已渲染节点、历史窗口的稳定引用和已有位置关系表达上界。像素、DOM 序号、尚未加载的占位空间、流式草稿及当前线程末尾均不能替代这个上界。菜单打开过程中不发起 Fork 预检。在 Transcript 容器通过键盘打开菜单时，使用当前阅读位置的同一边界规则。

用户选择目标后，来源 owner SHALL 在现有预检中从上界开始，沿同一 view 的有效上下文顺序选择不晚于上界的最近合法 Item 边界。允许向前跳过不具备锚点资格或协议能力明确不支持的位置。命中工具 Item 时消费该 Item 的用户 Fork 规则。归属、授权、来源失效、索引和正文完整性错误必须保留为失败，禁止以更早候选掩盖。没有可定位上界或合法 Item 时禁用动作或返回可见的无法分支原因。具体 Item 的右键仍沿该 Item 的选点合同。

现有 Fork 预检 SHALL 区分精确 Item、同类整组及空白处上界。只有空白处上界使用向前寻找最近合法边界的规则，整组使用同一 view 的已核实成员。预检结果返回来源 Thread、实际截止 Item、方向和来源 view。快捷创建按返回结果显式提交具体截点与用户已选目标，正式捕获复核该位置与所选前缀，不重新搜索上界或整组。预检与首次提交之间允许无关追加。原截点失效时返回实际错误，由用户重新选择。提交、回执丢失后的重试和恢复使用原目标与选点。活动视图切换、滚动、尾部追加和后台结果到达不会把本次操作换到较新的位置。快捷命名沿原明确意图，在目标发布后使用实际截止点。

#### Scenario: 从消息旁边和消息间空白处创建分支

- **WHEN** 用户在历史段的某条消息旁留白或它与下一条消息间的留白打开菜单，再选择子线程或子会话，来源继续追加回复
- **THEN** 从该位置对应的上界向前选择最近合法边界，在正确容器发布所选目标。后续回复和下一条消息不进入分支

#### Scenario: 从工具等待期间的 Transcript 尾部创建分支

- **WHEN** 完整调用 B 已提交，源工具仍等待结果，Transcript 尾部对应的最新合法位置是 B 的参数
- **THEN** 空白处快捷分支使用 B 作为截止点，目标可在源工具返回前输入新问题

#### Scenario: 归并结果不抬高空白处的候选上界

- **WHEN** 提交顺序为调用 B、调用 C、结果 B，Workbench 将结果 B 收到调用 B 原位置的工具卡内，用户分别从 B 和 C 之间的空白处及 B 的结果区域分支
- **THEN** 空白处的目标截至调用 B，排除 C 和结果 B。结果区域的目标可截至结果 B 并包含调用 C。两种位置都不依赖卡片最后一个展示成员

#### Scenario: 预检后的实际截点失效

- **WHEN** 空白处预检已经选出可提交的实际截点，真正提交前所选 view 或成员变得不可用，即使同一 view 之前还有另一个可用位置
- **THEN** 当前提交返回来源错误，不创建不同范围的目标。用户可重新打开菜单选择其它位置

#### Scenario: 空白处前方缺少可用边界

- **WHEN** Transcript 为空、当前历史窗口没有可证明的上界，或来源已失效
- **THEN** 显示无可用分支位置或实际来源错误，不创建空会话，也不跟随当前线程末尾

### Requirement: 前缀 Fork 的来源捕获只读所选范围及必要依赖

系统 SHALL 在一个受来源生命周期和冻结 revision 保护的读范围内，先以索引确定所选 view 的有效前缀及其精确依赖，再按 locator 读取本次校验、复制或资源处理需要的原正文。`view_prefix_fork` 和 `last_completed_turn_fork` SHALL 共用这一前缀捕获合同，并适用于新 Thread 与新子会话。系统 MUST 按逻辑成员与 typed 依赖确定读取集合，即使这些正文在物理文件中不连续或位于锚点之后。同 Session 共享前缀的捕获 SHALL 沿「同 Session 的用户子 Thread Fork 默认共享冻结前缀」保护并登记精确冻结选集和必要依赖。

前缀捕获 MUST NOT 读取、hash 或复制无关的 JSONL 正文与 detail，遍历来源 rollout 目录收集未引用文件，或全量备份、复制与审计来源 rollout SQLite 或会话控制库。系统只读取已选定的元数据及必要的 owner、revision、提交边界与完整性事实。暂存文件和跨端制品 SHALL 只包含发布与恢复所需的前缀数据、去重后的依赖和回执；不得先捕获整份来源再裁剪。

预检与捕获 SHALL 按来源身份、有效 membership、冻结 lineage、截止范围或必要依赖定位查询候选。明确指定 view 时直接校验该 view。仅提供 Item 时保留按同一 Thread 下全部已提交有效 membership 选择最新 view 的语义，再验证该 view 的截止点。checkpoint seed、可保留的历史 checkpoint、资源及控制记录查询 MUST 受各自冻结范围约束，不得利用全表枚举或展开无关分支来寻找候选。固定锚点、有效候选和依赖时，SQLite 查询工作量 MUST NOT 随无关历史线性增长。候选共享同一 view 或 channel 时，系统 SHALL 复用同一冻结选集的成员闭合结论。

#### Scenario: 从旧模型回复创建新子会话

- **WHEN** 用户选中早期的最终回复，来源已追加无引用关系的后续消息
- **THEN** 系统完成新子会话发布，回复及必要依赖保留原字节，后续消息的正文没有被读取、校验或复制，来源两个数据库均未整库复制

#### Scenario: 所选消息依赖物理位置更晚的正文

- **WHEN** 选中前缀的合法 typed 引用指向锚点物理 offset 之后的正文，二者之间存在无关数据
- **THEN** 系统定点捕获该依赖并核验 owner、revision、hash 和 length，跳过中间无关正文，依赖不自动进入目标的可见成员或选集

#### Scenario: 精简制品独立于来源完成恢复

- **WHEN** 复制型前缀制品封存后来源 Thread 删除或追加，或目标持有完整冻结制品后来源服务离线，目标第一次发布中断
- **THEN** 原操作沿已捕获的回执从可达的冻结制品恢复，目标发布后可从本地读取历史。若完整制品仍在不可达的远端，仅沿原操作处理不可达状态，禁止补读现行历史或提前发布

#### Scenario: 固定前缀不随无关历史增长扩大捕获

- **WHEN** 固定锚点、有效候选及必要依赖，增长无关正文、checkpoint、分支和来源会话控制记录，再通过真实 Fork 入口预检及发布
- **THEN** 无关正文读取字节与整库备份次数均为零，SQLite 查询只承担索引定位与固定范围工作，来源暂存和跨端业务数据不包含新增无关数据；完整复制模式仍按其合同保留整个已提交快照

### Requirement: 前缀 Fork 复用同次选点和冻结依赖

同一次来源预检 SHALL 共用一个 rollout 读快照和选点结果生成锚点与资源投影。快捷分支 SHALL 只取该动作需要的事实。空白处预检按其上界规则返回最近合法位置，精确选点遇到冲突时可返回同 view 的安全替代坐标供用户明确重选。实际捕获 SHALL 按原模式复核具体坐标及工具边界。按「Fork item 定位与前缀捕获保持一致」区分调用方观察 revision 与后端冻结 revision，无关尾部追加不得单独导致 Item 前缀捕获失败。已冻结操作 SHALL 核验原 revision、回执及所采用的冻结制品或持久引用。

捕获 SHALL 基于同一冻结范围确定必要依赖。共享封存内容与 checkpoint base/delta 的正文读取、解码、重建与物化 MUST 按唯一冻结对象计，身份由 owner、类型、对象 ID 和版本确定。各引用仍须按自身的身份、版本和用途验证。先作为审计证据遇到、随后被确认为必需正文的对象 SHALL 在同一选集中提升并保留原字节与历史 hash。目标 SHALL 消费已冻结的精确选集及 checkpoint 种子坐标来建立新 head，核验冻结身份、依赖和目标归属。复制型目标物化本地历史，共享前缀目标经持久引用读取历史。目标 MUST NOT 重跑来源选点与闭包计算，或先完整拷贝再裁剪回收。

复制型入口发布前 MUST 将文件集合、长度和摘要与冻结证明核对。本地成功路径在所需写入和复制时完成校验，冷恢复和远端导入仍核验原冻结回执与采用的文件，包括首次打开才会使用的历史正文。共享前缀入口在发布前核验原 owner 对完整冻结选集的提交和保留事实，沿现有读取合同核验所读正文，不为引用发布重新遍历和哈希已有完整前缀。任一入口在发布前发现必要依赖缺失或损坏时明确失败，沿原操作处理恢复。

#### Scenario: 快捷分支预检复用已验证的截止点

- **WHEN** 用户从最终回复触发快捷分支，后端确定安全截止点并投影本动作所需资源
- **THEN** 同一次预检在同一 rollout revision 直接复用该截止点，保留其工具安全性和资源处理语义，在适用交互预算内返回完整响应

#### Scenario: 长前缀中的多个请求共用封存依赖

- **WHEN** 所选历史增长，多个历史请求和 checkpoint 复用同一封存内容节点或基础状态，目标完成发布并首次打开、续聊
- **THEN** 必要引用核验随引用数增长，共享正文的读取、重建和物化按唯一依赖计。目标直接消费并核验冻结制品或受保护的冻结引用。首屏按历史窗口、首个后续请求按输入预算读取所需正文，均不触发迁延到该阶段的全历史扫描或重算

### Requirement: 跨端 Fork 文件清单可按冻结位置分页

所有跨端 Fork 模式 SHALL 共用与当前操作及制品摘要绑定的冻结文件清单分页。每页直接定位到游标对应的记录，每个分块直接查找文件名对应的清单成员。内联和分块正文只读清单声明的文件与字节范围。每次请求 MUST NOT 重扫制品目录、从头跳过前页条目、通读整份清单或制品以重复校验，或查询当前来源。鉴权、内容校验、单页及分块内存边界和发布恢复仍按现有合同执行。

#### Scenario: 多页制品在传输中断后保持顺序

- **WHEN** 目标拉取多页清单，未发布时传输中断，并以同一捕获回执重试
- **THEN** 同次导入按游标推进，页与分块各自只访问请求范围。未发布暂存按原规则清理，重试可从首个游标重新获取同一冻结清单；目标经校验完整接收后沿原操作发布
