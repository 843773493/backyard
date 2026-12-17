## MODIFIED Requirements

### Requirement: Compaction 创建 SQLite context view

系统 SHALL将compaction表达为SQLite中新的context view和控制事件，不创建新的JSONL segment或控制记录。摘要和保留的canonical item继续作为不可变item追加到rollout.jsonl，新的view通过item range/reference选择摘要和保留范围。实际compaction是source/root重建的prefix epoch边界；compaction事务提交view及`PendingPrefixEpochTransition(reason=compaction)`，但pending记录没有wire bytes且不是applied epoch。下一次真正model-call preparation可以精确复用source base/delta，也可以从activation coordinator冻结的ResourceRegistry内存snapshot取得tracked published revision并物化为完整source，然后把source decision、首个新epoch assembly seal与transition消费原子提交。普通任务切换不建立 prefix transition；旧通知消费记录不作为 source checkpoint、压缩或 fork lineage 边界。snapshot不可用时保留compaction view/transition但不产生半assembly或dispatch，且不读取文件、网络或其它provider。首个实际对话任务根（用户或业务任务）之后的 summary/source 完整或增量内容必须保持独立user-role item。source/detail失效不能被解释为物化理由来修复旧sealed assembly；精确恢复仍显式失败。

后台生成 SHALL 只登记冻结替换提案，ready不构成compaction。应用时原owner必须核对当前selection、替换覆盖和全部尾部，并原子记录候选唯一消费、summary Item、新view和pending transition；尾部纯追加不一律使候选失效。未采用候选不属于fork历史；fork默认只物化选定的真实view，在目标第一次执行前走统一容量准备，不依赖父Thread候选，也不改变父view。

候选覆盖、采用与首个新 epoch 请求 SHALL 保持同一有效边界。覆盖之外、仍对保留尾部或本次接续有效的已提交来源 MUST 按原生效位置保留，不因其是 `runtime_notice` 或不属于普通 Turn membership 而被静默丢弃。覆盖内仍有持续对话意义的来源须纳入原摘要覆盖或沿原合同保留，不能两边都不包含。尚未到生效边界的提醒不提前消费；已结束的请求内控制不写入摘要正文。CSM 对跟踪来源的原物化规则不变。

#### Scenario: 压缩后继续运行

- **WHEN** compaction 成功提交并开始下一轮 Agent 执行
- **THEN** 新checkpoint引用包含摘要和必要尾部item的SQLite context view并登记pending compaction transition，后续item继续追加到同一个rollout.jsonl；下一次model-call preparation若精确复用source overlay或从冻结Registry activation snapshot物化tracked published完整user-role revision，都必须与首个新epochassembly及transition消费原子提交，不得修改旧item、请求期读源或用当前文件修复旧assembly

#### Scenario: 压缩后读取原始历史

- **WHEN** 调用方请求 compaction 之前仍未被 pruning 的历史
- **THEN** reader 通过 SQLite 旧 view 读取原始 item，且不把 compaction 控制事件作为模型请求 item 或用户消息

#### Scenario: compaction 前的 source overlay 保留审计 lineage

- **WHEN** `AGENTS.md` 或已应用的 skill source 在 compaction 前有 base A 和 A→B 增量
- **THEN** compaction的新epoch可以继续精确引用A与A→B，也可以按明确materialization policy从冻结Registry activation snapshot取得并引用B的完整revision；仅owner声明`root_eligible`且实际新epoch重建时可合并唯一system root，`tail_only`仍为独立user-role item。A与A→B的item/provenance保持可审计，不被物理覆盖或删除；source/detail失效作为旧assembly明确错误，不能触发静默重建或当前源读取

#### Scenario: 摘要不覆盖接续提醒

- **WHEN** 候选只替换较早的历史，保留尾部包含仍有效的已使用提醒，或首个新 epoch 请求正是此前已提交提醒的合法接续边界
- **THEN** 候选覆盖不冒认该提醒，首个新请求仍在正确位置使用它一次；不把保留尾部的来源误当成已摘要，也不更改上一封存请求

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

### Requirement: history replay 使用只读 view selector，不替换 execution head

`history_replay` MUST 在所选 `(session_id, thread_id, checkpoint_ns)` owner 下创建不可变历史 view，并返回显式 `history_view_id`。它复用所选 source Turn、root 和 ordinal；不得创建 execution、切换 namespace 的 active branch、改变 branch status/head 或恢复当前 CSM/source、ToolSet/applied epoch。历史 view 和其 control snapshot 归现有 view owner，不维护第二个 execution head。

`get_tuple` 使用该 selector 时 MUST 校验 owner 和 `history_replay` view 类型后只读投影；`put` 或其它执行写入使用历史 selector 时 MUST 在任何持久化前明确拒绝。普通执行调用仍解析唯一 execution active branch/head。已有 rewind/compaction pending transition 的 target view、branch 和完整 payload 不得因历史读取改变或被重绑。历史通知消费的已封存事实只可由原历史引用读取，不得由 `history_replay` 改绑或转成新执行边界。

#### Scenario: 历史读取不替换当前执行状态

- **WHEN** 同 owner 已有 rewind/compaction pending transition，或当前历史包含旧版已封存的通知消费事实，调用方创建 `history_replay` 并用返回的 `history_view_id` 执行 `get_tuple`
- **THEN** 返回所选历史 projection，原 Turn/root/ordinal 复用且不新增 execution/model-call/dispatch；execution active branch/head、当前 CSM、ToolSet/applied epoch、rewind/compaction pending transition 和旧封存事实均保持不变，历史读取不触发 source restore

#### Scenario: 历史 selector 拒绝写入而新 Turn 可以继续

- **WHEN** 调用方对历史 selector 执行 `put`，或随后通过正式 acceptance 创建新的真实 Turn
- **THEN** 历史写入明确失败且没有持久化副作用；新 Turn 使用原 execution branch 的独立 root/acceptance/execution identity，沿真实可用的 execution 前缀继续；不得使用历史 selector 或旧通知消费确认决定新请求选集

### Requirement: 所有 Turn anchor 操作共享解析器

系统 SHALL 由同一个 backend resolver 经 `RolloutCheckpointSaver` 实现 `turn_id -> active-lineage source view -> source checkpoint/channel state -> canonical item/content-part boundary`。Turn 入口的 fork、rewind 和 replay 不得各自扫描 JSONL 或按最大物理序号猜测来源。仅 item 的 `view_prefix_fork` 另按本 capability 的全分支有效 view 定位合同处理，不能将该语义用于放宽 Turn 入口。

编辑、重生成及真正 rewind SHALL 由现有 resolver 从冻结来源 view 中的稳定 Item／content-part 位置及 `before`／`inclusive` 方向确定有序前缀。输入读取、工具闭合验证、分支创建和 CSM source-cut MUST 消费该解析结果，不得各自按 `message_sequence` 水位筛选成员、截取整段或重选切点。物理编号仅用于定位记录，不决定有效顺序；选择非消息 checkpoint header 的原合同不替代正文前缀。若一次 Replay 先读后写，分支写入 MUST 接收本次解析的冻结引用，在现有写事务检查原范围和 active head 写入前置条件；只传 `turn_id` 再按当前 head 求值不构成复核。冲突、不可达或工具不闭合按既有规则处理，不创建新分支或后继任务，不自动移动锚点或重放工具。不另建持久顺序表或第二历史解析入口。

已派发、仍具继承资格的跨轮提醒是否位于切点内 SHALL 由原派发的冻结生效顺序和来源引用证明，不要求它具有普通 Turn membership。若原请求为“旧执行闭合尾部 → R → B 根”，`before B` MUST 保留范围内的 R，重发时不得再次从 pending 集合追加同一事件。仅登记、未使用或实际位于切点后的来源不得靠落库水位或 UI 锚点补进前缀；合法 CSM source restore 仍按原规则判断。

Turn 定位、切点校验和建分支 SHALL 通过原 owner 的索引与范围引用操作：固定锚点和必要依赖时，其查询工作量 MUST NOT 随无关历史线性增长，不得展开整个 view 或按物理跨度读取 JSONL 再过滤。为建立切点或挂接已验证范围不得预读未用正文；真正需要材料化的输出只读所选范围及闭合所需依赖。原完整性验证、正文权限和独立审计合同保持不变。

编辑、重试和重新生成成功后，公开回执 SHALL 返回接收结果、替换的消息身份及工作区文件未回退的提示。回执不包含被移出上下文的精确消息数。编辑不读取切点以后用于统计的记录；重试和重新生成仍按各自操作核验最后一条用户输入及可重新生成的回复。

会话编辑、重试与重新生成 SHALL 以精确 Session／Thread／Turn 和操作 ID 受理。原 owner MUST 在同一事务提交回退边界、恢复 checkpoint 和替换 Composer 输入。执行由原 Composer 队列领取，回执沿用其当前接收状态与身份。响应丢失可按原操作查询或重试，同一操作不得创建第二个回退或替换输入。

#### Scenario: 回退提交后在派发前退出

- **WHEN** 工作区服务在回退事务提交后、队列领取前退出
- **THEN** 恢复后的队列仍有同一替换输入，重试返回原操作的接收结果
- **AND** 若事务未提交，旧历史仍可读取，队列没有替换输入

#### Scenario: replay 复用 Turn resolver

- **WHEN** 用户以 `turn_id=turn-5` 编辑用户输入并发起 replay
- **THEN** 业务层先用统一 resolver 得到可恢复的 source view、精确 checkpoint/channel 状态及 root 对应的 `before` item boundary，再执行 rewind 与新的用户 acceptance
- **AND** 即使历史在 Turn 中间发生过 compaction，新 view 仍保留精确有序 membership，并核验 tool protocol closure，不把边界扩大为完整 LangChain message

#### Scenario: 用户输入先落库但后于旧轮工具结果生效

- **WHEN** B 在 A 执行工具时已排队，A 的有效工具结果及收尾在物理上晚于 B 的根落库，用户在 B 结束后从 B 发起 `before` Replay
- **THEN** 恢复正文、目标分支和重发的模型请求共同保留 A 的闭合工具组及有效收尾，排除旧 B 根及其后缀；CSM 以同一语义边界裁定来源，旧分支及其封存记录仍按原引用精确可读
- **AND** 扩大不属于所选范围的后缀、其它分支或归档历史，不会使定界或建分支扫描这些记录或读取其正文

## ADDED Requirements

### Requirement: 有界 Fork 不提升仅在历史可见的控制来源

有界 Fork SHALL 按原 view 定位、语义锚点和方向捕获有效上下文及具备继承资格的来源；保留已生效且位于范围内的来源顺序。仅登记未生效的父执行提醒、原请求专用重试内容、切点后的来源或必要的审计 backing MUST NOT 因复制记录而成为目标 Thread 的活动模型输入。原授权、正文依赖、闭合及 I/O 限制不变，不使用父最新 seal 替代冻结切点。

#### Scenario: Fork 锚点附近有已生效和未生效来源

- **WHEN** 来源 view 同时关联已在所选有效前缀中使用的可继承来源、仅登记的控制提醒或锚点之后的来源
- **THEN** 目标首个请求只继承范围内有资格的来源及其原相对顺序；其余来源即使有必要的历史引用也不进入目标有效选集，不复制父执行控制状态或扩大正文读取范围
