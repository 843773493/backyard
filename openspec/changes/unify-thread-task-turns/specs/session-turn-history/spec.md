## MODIFIED Requirements

### Requirement: Rollout 是聊天历史的唯一权威来源

系统 SHALL 直接从会话 rollout 的 `index.sqlite` 和 `rollout.jsonl` 读取聊天历史。正常读取只接受 canonical 格式4语义 Item 与原 storage owner 登记的当前 SQLite 结构；历史读取不得单独固定 schema 版本或把未发布的旧开发结构当作兼容来源。元数据和 JSONL envelope 必须一致，旧版、未知版本或未完整发布的来源明确拒绝并保留原件，不运行已退出支持的 v1→v2 importer。上下文边界由 SQLite context view 表达，不创建物理 segment。Trace、日志和旧 turn projection MUST NOT 作为 `/bootstrap` 或 `/history` 的数据源，也不得在 rollout 缺失时静默回退。

#### Scenario: 旧 Trace 不能伪造历史

- **WHEN** 会话只有旧 Trace 文件而没有有效 rollout
- **THEN** 历史 API 返回可诊断的 rollout 缺失或损坏错误，不返回旧投影中的 Turn

### Requirement: Turn 是默认分页边界

系统 SHALL 将真实任务根、显式 steer 的独立非 root 输入、工具活动和模型最终状态组织为完整 Turn；内部消息和工具记录不得把 Turn 拆成独立的主时间线分页项。

默认分页完整性 SHALL 指真实 Turn envelope 与成员归属不被拆散，不代表一页必须交付该 Turn 的所有正文。过程内部的 activity_outline 和选中 Item 正文可以有界续读，响应明确所覆盖成员与未加载范围；不产生伪 Turn、不以详情片段替换整个 Turn，不影响主时间线分页坐标。

#### Scenario: 工具活动保持完整

- **WHEN** 一个 Turn 包含 assistant tool_call、多个 tool_result 和最终 assistant 响应
- **THEN** 任意历史方向的结果都不会拆分这个 Turn

#### Scenario: 大型 Turn 的内部详情分页
- **WHEN** 一个 Turn 的工具活动或中间文本超过详情单页预算
- **THEN** 主时间线仍展示同一个 Turn，内部轮廓与正文分片补读且保留既有成员，未加载内容不被当作已删除或完整交付

#### Scenario: 多条补充输入属于原 Turn

- **WHEN** 原 Turn 先后接受多条 steer，部分已应用、部分未应用
- **THEN** 历史沿原成员身份保留各输入及其应用结果，不合并正文、不新增 Job／Turn、不覆盖 root；正文继续沿原有界窗口按需加载

### Requirement: Turn acceptance identity 在历史层保持 thread-local 唯一

历史服务和 Turn resolver SHALL 使用原 owner 的任务 acceptance 校验 Turn。`acceptance_idempotency_key` 在目标 SessionThread 唯一；真实用户 ingress 存在时维持其原一对一关系。相同 key 不一致时保留原历史；同一来源重试不产生第二个 Turn。

#### Scenario: 重复 acceptance 不产生第二个历史 Turn

- **WHEN** 同一 SessionThread 收到相同 `accepted_ingress_id`、`acceptance_idempotency_key` 和 payload hash 的重试
- **THEN** resolver 返回原 Turn 的 root 和 initial execution，历史分页仍只显示一个 Turn

#### Scenario: acceptance identity 冲突不修改历史

- **WHEN** 同一 `accepted_ingress_id` 被不同 acceptance key 使用，或同一 key 的 payload hash/origin branch 不同
- **THEN** 服务返回可诊断的 acceptance idempotency conflict，不创建、重编号或覆盖任何 Turn/item

#### Scenario: 同一非用户任务重试后查询历史
- **WHEN** 自动触发方重试已接受的同一派发，随后从目标 Thread 历史加载
- **THEN** 返回唯一 Turn 与原根身份，历史保留真实来源与独立可见资格

### Requirement: Internal execution history 使用独立 envelope 和 typed display coordinate

顶层 history envelope MUST 仅在有效 include 包含 `internal` 时填充 `internal_executions: InternalExecutionHistoryDTO[]`；有效 include 与默认 Web 集合以「内部 execution history 由持久 admission 独立加载」为准。每个 `InternalExecutionHistoryDTO` 的字段固定为 `execution_id`、`job_id`、`session_id`、`thread_id`、`status`、`created_at`、`updated_at`、`display_items` 和 `response_items`；不得套用 `TurnDetailDTO`，也不得增加 `turn_id`、root/final Turn 字段或把内部 execution 映射成 synthetic Turn。DTO 的 `session_id/thread_id` 表示该条 durable execution/admission 的真实历史 scope，`execution_id/job_id`、状态和时间也沿该历史事实投影；fork 不将这些字段重写为目标身份。请求路径、顶层 `page.thread_id` 和 cursor 绑定本次读取的目标容器；reader MUST 先验证目标 snapshot 与数据库当前 owner 一致，再以目标本地冻结 namespace binding 校验每条历史 scope，禁止重定向读取来源。再次 fork 可保留更早来源的精确历史 scope，不把所有继承记录强制归到直接来源。`response_items` 只表示该 `execution_id` 下本页命中的内部输出 history，跨页完整性由同一 history cursor 保证，不声明单页已包含该 execution 的全部输出。

`TurnHistoryLoadRequest` SHALL 接受可选 `execution_id`（1–256 字符）以读取同一目标容器中、属于选定 view 的单个 internal execution；继承 execution 仍须通过上述历史 binding 校验。请求 MUST 只使用 `tail` 或 `before`，不得同时提供 `turn_ids`、`tool_call_ids`、`anchor_turn_id`、`turns`、`before_turns` 或 `after_turns`；显式 `include` MUST 包含 `internal`。唯一 history reader MUST 在 SQL/索引边界联合约束目标 Session、thread、选定 view/checkpoint 和 execution，保持原分页硬上限与独立 envelope。非活动轮廓的原 execution 查询继续使用 `TurnCursorDTO.query_mode=execution`；显式 activity_outline 查询使用统一 `query_mode=activity`，其入口与续读约束消费「活动轮廓与 Item 正文回补使用同一有界历史合同」。两种模式均 MUST 冻结精确 `execution_id` 及首次请求的目标 owner/view/checkpoint；续读选择器或归属冲突必须明确拒绝，不切换目标，不启动 runtime。调用方不得用 DTO 的历史 scope 替换请求目标或 cursor owner。原 execution_item_ids 被统一的 item_ids 替换；该定点请求保持单个 execution、最多四项、tail 且无 cursor，沿同一 snapshot 验证成员，不放宽上述禁止混用的 Turn／工具／窗口选择器约束。

#### Scenario: 精确报告读取和有界续页

- **WHEN** 用户从 child 报告引用请求其来源 thread 的 `execution_id`，再以同一选择器和游标向前续读
- **THEN** 每页只返回该 owner/view 中同一 internal execution 的有界内容，runtime 保持 cold，不创建 Turn、Job 或 graph，main 与 sibling 历史不变

#### Scenario: execution 选择器不能混用或改变游标绑定

- **WHEN** 请求混用 execution 与 Turn/tool/window 选择器、使用非 tail/before 方向、显式 include 缺少 internal，或续页更改 execution、Session/thread、view/checkpoint
- **THEN** 系统明确拒绝请求，不返回其它 owner 的内容，也不重新解释为默认历史读取

每个 `display_items` 元素 MUST 使用 `InternalExecutionDisplayItemDTO={kind,text,item_id,item_sequence,logical_item_ordinal,created_at,provenance}`。`item_id` 和 `item_sequence` 必须指向当前 canonical display carrier item 的稳定 identity 与物理坐标；`kind` 为 `generated_session_result`。`provenance` 是 typed source identity object，仅允许有值时出现的 `source_session_id`、`source_thread_id`、`delegation_id`、`source_execution_id`、`source_item_id`，不得携带 run/generator/control ID 或分支正文。普通 Turn history、SSE 与 Web 默认展示不得把这些 provenance ID 当可见文本；Web 对生成回报只展示安全 `text` 和“会话生成”标签，不展示私有 prompt、source branch 正文或可由其推导的内容。

Turn summary/detail MUST 投影必填非负 `root_logical_item_ordinal`，从选定 view 的 `context_view_turns.root_input_item_id` 对应真实 canonical root membership 读取；有可见 canonical 成员的 Turn 可以使用其 hidden backing root 的原坐标，坐标本身不授权显示 root 正文。每个 internal display Item 的必填非负 `logical_item_ordinal` 从同一 view 的可见 display-only membership 读取。两个字段只是既有 `context_view_items.logical_item_ordinal` 的只读投影，不产生第二排序账本。Web MUST 以该共同 view 坐标合并完整 Turn 的 root anchor 和 standalone notice；Turn 自身成员仍按显式 logical membership 展示，不因 notice 插入而拆散或改归属。缺少对应 membership/ordinal 必须明确报 projection 错误，不用活动首尾、物理邻接、墙钟或默认值补顺序。Turn ordinal 与 internal item sequence 仍分别服务于各自分页，不直接互比。

每个 Turn summary/detail MUST 携带本次真实读取快照的 `source_view_id` 和 `source_view_revision`；分页、detail 和客户端镜像合并保留各行自己的 binding，不用页面当前 head 覆写旧行。消息操作首次请求原样携带该 binding 和点击 item，来源已漂移时明确拒绝，不按 item 猜祖先或悄悄选择最新 view。

`source_view_revision` MUST 表示该精确 Session/thread 的 rollout `database_meta.history_view_revision`，不是单个 view 的局部版本，也不是 Turn `revision` 或 `projection_epoch`。同一 owner 的正常写入可以在保持 projection epoch 时将 pinned view 写时复制为 successor；客户端判断迟到快照时 MUST 使用该 owner 的历史版本，不能因 view ID 不同就丢失新旧顺序。不同 owner 的版本不得比较；接受较新快照也不得替旧行伪造新的 binding。相同 binding 的正文丰富度合并与较新 binding 的完整替换仍遵守原合同，旧响应不能回写正文、internal execution 或分页游标。

共同坐标的唯一 owner MUST 是现有 view membership writer：`context_view_items` 以 `(view_id,item_id)` 标识成员，并在同一 view 内为 canonical 与 display-only 成员统一分配非负、唯一的 `logical_item_ordinal`；不得为展示另建计数器。新成员由该 owner 在同一权威事务中追加，已存在成员幂等重入不得重编号。固定 `view_id/history_view_revision` 的读快照中序号与可见性 MUST 稳定；成员变化必须推进 history revision，使旧游标 stale。派生 view 与 rewind MUST 只继承显式选中的源成员、保持其相对逻辑顺序，可在新 view 中重新分配局部序号，不能按物理 sequence 重排已选源成员；fork MUST 保留所选历史item local ID和相对逻辑顺序，并以目标归属/冻结view binding定位目标本地成员；新目标view由owner创建，不能用源物理sequence猜选中范围。

同一选定 view 中，按 `context_view_turns.logical_turn_ordinal` 排列的可见 Turn，其 root membership ordinal MUST 严格递增；membership owner 在建立或变更 view 时维持此不变量。重复 ordinal、缺少 root 成员或两种 Turn 顺序冲突 MUST 明确报 projection integrity 错误，不由客户端 tie-break、重新排序或默认值掩盖。相同 display identity 的分页重影只做幂等去重，若带回不同坐标必须报错。新增 DTO 坐标只投影现有成员顺序，不改变 Provider selection、plan ordering 或执行准入的权威规则。

#### Scenario: 零活动及交错提交使用共同 view 顺序

- **WHEN** 视图包含无可展开活动的 Turn、早于首个 root 的 notice、位于 root 与首个活动之间的 notice，或多个 Turn 的物理 item sequence 交错
- **THEN** history 返回各自真实 membership ordinal，Web live 终态投影与刷新后的 standalone notice/完整 Turn root 次序一致；`item_count=0` 和 diagnostic `first_item_sequence`/`last_item_sequence` 不改变位置，同一 notice 不重复且不成为 Turn 成员

#### Scenario: view 成员顺序完整性与派生

- **WHEN** history 读取派生、rewind 或 fork 后的 view，或数据中出现重复序号、缺少 root 成员、root 顺序与 Turn ordinal 冲突
- **THEN** 合法 view 返回目标局部成员坐标且保持所选成员相对顺序；损坏 view 明确失败，不用物理序列恢复或静默重排；同一 revision 的重复读取与重复分页 identity 坐标一致

#### Scenario: internal history 保持 execution-scoped 且不伪造 Turn

- **WHEN** 客户端显式请求 include `internal` 并读取一次 internal execution
- **THEN** history envelope 的 `thread_id` 标识请求目标，`InternalExecutionHistoryDTO` 保留经目标本地 binding 校验的真实历史 session/thread、execution/job、状态和时间；其中 `display_items` 坐标指向目标本地的真实 runtime notice carrier，`response_items` 只属于同一 execution
- **AND** 响应不含 `turn_id`，不构造 `TurnDetailDTO`、用户 root 或 final response，不改变任何 completed Turn
- **AND** 首屏及 around 的内部执行摘要保留普通思考／工具的轻量活动身份，即使没有模型提供的安全摘要也能展开；未请求思考、参数和结果正文时不打开这些 canonical 正文，不把“没有正文投影”当成“没有活动”

#### Scenario: Web 只呈现安全的生成回报

- **WHEN** Web 渲染 `generated_session_result` display Item
- **THEN** 可见内容仅为安全固定文案和“会话生成”标签；DOM 不包含来源 ID、run/control ID、模型 prompt 或 source branch 正文

该 envelope SHALL 只投影独立非对话业务的可公开运行记录。具有任务 acceptance 的 Goal、自动化工作和协作回复仅出现于对应 Turn 历史。

### Requirement: 历史摘要不 materialize 完整消息

历史投影 SHALL 识别统一的 `Turn.status` 闭合集合 `open | active | completed | completed_empty | interrupted | cancelled | failed | unknown`；`completed_empty` 是唯一的无 canonical output 正常终态名称。`completed` 才能通过 `final_item_id` 返回正常 final response，`completed_empty`、`interrupted`、`cancelled`、`failed` 和 `unknown` 不得伪装成成功响应；普通 `cancelled` 及 fork 导入的全部历史 Turn（无论原 status）均不可对原 Turn 执行 `resume_turn` 或 `dispatch_replay`，请求必须返回 `turn_not_resumable`。导入历史保留原 status，不为此取消 source 执行。`history_replay` 只能在同一存储 owner 的 history view 中复用 source Turn/root 且不创建 execution；已导入历史经目标本地索引和冻结 namespace binding 核验原 scope，不回读 source。若需要重新执行，只能由独立的 `replay_as_new_turn` 创建新的 Turn/root/acceptance/initial execution，在 active view 登记新的 `logical_turn_ordinal`，并记录 `replay_of_turn_id`；source history 可以作为上下文前缀，但 source Turn/root 不是新 Turn 的 root；新输入也创建新的 Turn。

#### Scenario: history_replay 与 replay_as_new_turn 分离

- **WHEN** 历史服务从某个 Turn/view/anchor 执行 `history_replay`，或调用方明确选择 `replay_as_new_turn`
- **THEN** `history_replay` 只在同一存储 owner 的不可变 history view 中登记并复用 source `turn_id`、`root_input_item_id` 和历史 ordinal，不创建 execution；它返回 `history_view_id` 并按 checkpoint-context-branching 的只读 selector 合同读取，不替换 execution active branch/head，也不改变已有 pending transition；`replay_as_new_turn` 则在 active view 登记新的 target-local Turn、已接受的任务根、acceptance、initial execution 和新的 `logical_turn_ordinal`
- **AND** `replay_as_new_turn` 可以复制或引用 source history 作为上下文前缀，但 source Turn/root 只能作为前缀或 lineage，不能成为新 Turn 的 root；对普通 cancelled 或 fork 导入的任意历史 Turn，原 Turn 的 `dispatch_replay` 仍返回 `turn_not_resumable`，不能由该错误响应隐式创建新 Turn

`tool_summary`、`thinking`、final pointer 和受界限的最终 `visible_text` SHALL 从 SQLite item/index projection 读取。中间完整 `assistant_output` item、tool_call 参数和 tool_result 只在显式 include 时按 item offset 读取目标 `rollout.jsonl` 记录；普通分页不得扫描整个 rollout 文件、恢复完整 canonical item 集合或 materialize 完整 LangChain checkpoint，也不得把 request-only system context、缓存保持型 source delta 或 pending runtime notice 当作历史 Turn message；这些上下文只能通过 assembly/provenance reference 在授权详情视图中展开。`visible_text`、`reasoning` 和 `summary` 均不得包含 encrypted reasoning 或未授权工具 payload。

Turn标题的`item_count` MUST只统计同一history revision、显式属于该Turn且被projection标记为`expandable_activity`的逻辑成员：每个可见 reasoning/summary Item 计1，每个独立 tool_call Item 计1，每个匹配 tool_result Item 计1，非 final 普通文本／媒体等显式可展开过程 Item 各计1，可见且以`turn_scope=turn_member`归属该Turn的`compaction_summary`计1，其它扩展类型只有显式声明相同activity语义才计数。聚合`tool_summary`行、DOM容器和checkpoint/provider carrier不另计；任务根、final response、transport chunk、encrypted-only无正文标记、request-only contribution、CSM source/隐藏runtime notice及仅有存储metadata的记录均不计。相同持久 item_id无论被多少carrier引用只计一次，正文相同但identity不同的可展开成员分别计数。每个成员的`elapsed_ms` MUST由后端按logical order计算：首个成员相对 Turn 首次实际开始时间，后续成员相对前一个计数成员；`duration_ms` 从首次实际开始到权威 Turn 终态；排队耗时分开计算。开始前取消的 Turn 不应有运行耗时。时间缺失、倒退或membership revision不一致必须返回显式projection错误，不得由Web钳零、补默认值或使用物理相邻item代替。

#### Scenario: 默认摘要只读取轻量投影

- **WHEN** 前端请求默认的最新 Turn 摘要
- **THEN** 服务从 SQLite 轻量 Item projection 和有界目标 JSONL offset 读取 user、thinking 安全摘要、tool summary 与 final response，不 materialize 完整 LangChain message list，也不读取 tool_result 正文

#### Scenario: 显式详情读取目标 item

- **WHEN** 用户只为当前 Turn 请求 tool_call 和 tool_result
- **THEN** 服务只定位并读取该 Turn 命中的 item 记录，不扫描整个 rollout 文件或其它 Turn

#### Scenario: source overlay 只在详情视图展开

- **WHEN** `AGENTS.md` 或已使用的 skill source 存在未物化的 base/delta overlay，用户请求默认 Turn history
- **THEN** summary 不把 overlay diff 当作 assistant/user 文本；获得授权的 provenance 详情请求才可按 assembly/source reference 返回其版本、来源和有界 diff 摘要

#### Scenario: 聚合工具行与上下文压缩按逻辑成员计数

- **WHEN**一个Turn含一条可见reasoning、一个tool_call、一个tool_result、一条Turn-member compaction summary和最终response，Web把call/result渲染为一个聚合工具行
- **THEN**后端`item_count`为4，聚合行不产生第五项、final不产生第五项；每项elapsed按logical order给出，刷新后不得按DOM节点数或物理sequence重算

工具摘要 SHALL 包含本规范「工具历史保留声明关系和可持久执行摘要」允许的轻量事实；默认不为恢复同批或执行关系读取完整参数／结果。final 输出组全部成员不计为过程活动，工具 call/result 合行不改变两项业务计数。

## ADDED Requirements

### Requirement: 对话任务的过程、来源与结果使用同一 Turn 投影

历史与活动快照 SHALL 校验目标资源、SessionThread、`turn_id`、`execution_id` 和 canonical Item 关系。项目 SHALL 使用已有 Turn summary/detail 合同交付安全触发类型、可公开的来源摘要和根身份、运行阶段、权威计时及结果。非用户任务根不进入 `user_messages`，root 仅用于 backing 时维持原用途。具有来源引用不增加 Item 计数，不暴露私有 prompt、控制 ID 或未授权执行的内容。

排队以接受／领取相关事实表达，运行耗时表示 Turn 从首次实际开始到最终结束的墙钟时长，恢复沿用最初起点，可以包含轮内等待时间，不累加并发子项或重新计列排队。不使用提交、页面挂载、首次 token、回执或最近工具开始替代任务起始时间。恢复更新当前 execution 与运行阶段，已有可信统计仍绑定同一 Turn；未知或损坏沿原计时与投影错误合同传递。实际开始后的快照可以给出无 Item 的活动 Turn 状态。只有 Turn 的权威最终 Item 按最终回复展示，已收敛的部分结果及旧 attempt 保留其原义。

#### Scenario: Goal 在首个 Item 前重连
- **WHEN** Goal 的独立 Turn 已实际开始，用户刷新时模型尚无正文
- **THEN** 初始快照能从同一 Turn 返回真实活动身份、状态和可信的开始边界；流接续后补到同一过程，历史不会新增第二行

#### Scenario: 恢复后旧执行的事件迟到
- **WHEN** 同一 Turn 已恢复到新 execution，旧 execution 的已提交输出或终态事件随后到达
- **THEN** 它只更新旧执行的事实及确有归属的历史成员，不能替换当前执行、结束 Turn 或制造第二个 final
