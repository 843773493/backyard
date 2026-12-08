## MODIFIED Requirements

### Requirement: Web 历史以 rollout JSONL 和 SQLite 为唯一来源

系统 SHALL 直接从当前格式4会话 `index.sqlite` 和 `rollout.jsonl` 读取 Web 历史摘要、详情、Turn 边界和 cursor 定位。格式4 item-line 是正常生产 history 的唯一事实源；格式1／2的旧记录退出支持，不能进入 `/bootstrap`、`/history` 或正常 checkpoint/provider 路径。Trace、日志和旧 turn projection MUST NOT 作为历史数据源，也不得在 rollout 缺失时静默回退。

#### Scenario: 当前格式fixture从rollout读取

- **WHEN** 测试数据使用当前格式canonical Item 写入 rollout
- **THEN** 历史 API 从当前SQLite view/index 和 JSONL offset 组装完整 Turn，且不读取 Trace、旧 projection 或 v1 artifact 作为事实来源

#### Scenario: 正常 history 拒绝 v1 artifact

- **WHEN** `/bootstrap`、`/history` 或正常 checkpoint/history service 打开 `rollout_format_version=1` 的 session
- **THEN** 系统返回 `unsupported_rollout_format_version`，不调用 v1 reader、不生成旧格式内容投影、不创建当前格式view，也不把该 session 当作可运行的 history/provider/checkpoint 输入

#### Scenario: 旧 Trace 不能伪造历史

- **WHEN** 会话只有旧 Trace 文件而没有有效 rollout
- **THEN** 历史 API 返回可诊断的 rollout 缺失或损坏错误，不返回旧投影中的 Turn

#### Scenario: 当前工具记录从rollout读取

- **WHEN** 测试经 RolloutCheckpointSaver 正常入口提交用户 root、tool_call、tool_result 和最终 assistant_output canonical items
- **THEN** history API 按当前SQLite view/membership 与 JSONL offset 组装所选可见完整 Turn，Trace 文件是否存在不影响结果

#### Scenario: v2 fixture 从 rollout 读取
- **WHEN** 旧格式2 fixture 被交给当前历史入口
- **THEN** 明确拒绝未支持的 canonical 版本并保留原件；当前格式fixture必须通过真实格式4 writer 构造，不只改版本号。

#### Scenario: v2 工具记录从 rollout 读取
- **WHEN** 旧格式2工具记录被交给当前 history/provider 入口
- **THEN** 拒绝旧记录，不沿旧复合数组生成内容；当前工具记录各自引用真实格式4 call/result Item，不依赖 Trace。

### Requirement: 所有 rollout 数据访问使用唯一 RolloutCheckpointSaver

系统 SHALL 通过 `RolloutCheckpointSaver` 作为 checkpoint、Web history、fork context、Turn 状态和 `ContextRequestPlan`/`ContextAssemblySnapshot` 的唯一业务层入口。Saver MUST 在正常运行时只使用当前格式4 reader 解析已提交 SQLite view/range，验证 branch/view lineage，并提供 projection、detail、full 三种模式；未发布的格式1／2及其离线转换已退出支持，旧 reader、importer 和专用历史物化入口 MUST 删除；旧数据在写入前明确拒绝并保留原件。业务 service、middleware adapter、LangChain/Provider projector 只能消费 Saver 返回的已提交 plan/snapshot 与显式 runtime contribution，不得直接扫描 `RolloutStorage`、`AppendWriter` 或内部 context reader，也不得自行组合低层 SQLite 和 JSONL primitive。未 sealed 的内存 ledger 不是业务层可消费的恢复事实。

Saver 返回的 `ContextRequestPlan` 结构必须包含 `plan_id`、`plan_state`、可空的 `assembly_id`、`refs[]`（ContextRef registry）、`tool_set_refs[]`（ToolSetRef registry）、`contributions[]` 和唯一有序的 `selection[]`。`create_context_plan` 先在 owner-thread namespace 产生唯一 `plan_id` 和 `plan_state=unsealed`；在 Saver 成功 seal 前 `assembly_id=NULL`、`selection=[]`，未 seal plan 不是可恢复/可 dispatch 的 sealed assembly，且不存在 `ContextSelectionEntry` 或 `plan_ordinal`。ContextRef 在 draft 只按 `(session_id, thread_id)` 加 item/plan registry identity 解析，不携带 assembly binding；最终 request-only `detail_ref` 也不得在 draft 解析物理 assembly path。Saver 只有在 source/manifest 完整校验、必要 detail 已解析/物化后分配 thread-local `assembly_id`、生成 selection/ordinal 和 sealed detail manifest，并提交 `ContextAssemblySnapshot`；seal 成功后 plan 与 snapshot 的 `plan_id`/`assembly_id` 逐字段不可变且一对一。plan 创建幂等和 seal 幂等使用不同的 owner-thread-scoped keys，冲突分别返回 `plan-idempotency-conflict` 和 `assembly-idempotency-conflict`；空 selection 只有在已分配 assembly 的 sealed snapshot 中合法。

每个 `ContextSelectionEntry` 必须带 `assembly_id`、`plan_ordinal`、tagged-union `ref`、`selection_kind`、`included`、omission 时的 `omission_reason`、`loss[]`、visibility/protection/availability、base/delta role 和 overlay epoch。只有 `included=true` 的 entry 才强制 source revision、logical `content_length` 和恰一个 `content_hash`；其中 included=true 的 request-only entry 还必须带解析为 `{session_id,thread_id,assembly_id,detail_id}` 的最终 `detail_ref`，有 contribution-backed source 时还必须带 `contribution_ordinal`。`included=false` 只允许 optional omission，仍保留 tagged source ref、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 source identity；source revision、length、hash token、detail_ref、contribution_ordinal 可以为 null/未分配，已知 metadata 必须逐字段等于对应 manifest。`selection_kind=canonical_history|request_only|overlay_base|overlay_delta` 时 `ref` 恰为一个 `ContextRef{session_id,thread_id,ref_type,ref_id}`；`selection_kind=tool_set` 时 `ref` 恰为一个独立 `ToolSetRef{ref_type=tool_set,ref_id=tool_set_snapshot_id}`，不把 `tool_set` 解释为 ContextRef 类型。ContextRef 的 assembly binding 不在 ref 本体中，而在 sealed entry/manifest 的 `assembly_id` 中；draft request-only ref 不解析 assembly detail，omitted request-only entry 不拥有最终 `detail_ref`。included entry 的 length/hash/source 一律按权威矩阵从对应 manifest 读取，不得从当前 source/registry 回退；被 selection 绑定且 included 的 `ContextContribution.request_only` 必须为 `true`，omitted entry 不分配 `contribution_ordinal`，ToolSetRef 永不绑定 contribution ordinal。selection 中存在的字段必须与对应 registry/detail manifest 完全一致；缺项、重复、union 类型与 selection_kind 不匹配或顺序绑定不一致返回 `plan-order-integrity`，canonical/tool-set source 不一致返回 `source-mismatch`，request-only detail 不可用/不一致返回 `detail-unavailable`。`refs[]`、`tool_set_refs[]` 与 `contributions[]` 只是 registry，selection 才是 history、LangChain 和 native Provider 共同消费的顺序权威；Provider 只把 included ToolSetRef 投影到 tools/tool-config，history 只保留策略允许的 ToolSetRef metadata，不将工具定义拼成 canonical message；optional omitted canonical/request-only/tool_set entry 在 restore/history 中只保留 omission/loss，分别跳过正文、detail 和工具定义，不从当前 source/registry 回退。

矩阵明细见 `itemized-rollout-context` 的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」；本节不再复述。history/restore 仍 SHALL 在 restore 之前按该权威矩阵校验，矩阵外组合返回 `plan-order-integrity`，不得改变 entry 生命周期。

included/omitted 各 selection 行的字段归属见权威矩阵，本节不复述。history/restore 的 capability 义务是：included 且 contribution-backed 的 request-only/overlay entry 必须以非空 `contribution_id` 在同一 `(session_id, thread_id, plan_id)` 唯一解析到该 entry 的 `contribution_manifest`，再由 manifest 读取正文/detail 并逐字段校验；普通非 contribution-backed 的 included request-only 只按同 assembly 的 `detail_ref`/source manifest 读取和校验，不要求 `contribution_id`/`contribution_ordinal`。restore/history/projector 不得根据 ref_id、detail_ref、hash 或 ordinal 搜索/猜测另一 contribution。

其中 included `canonical_history` ref 的 `content_length` 必须等于 `item_catalog.payload_length`，included request-only/overlay ref 的 `content_length` 必须来自同一 assembly 的 sealed detail/contribution source manifest，included `tool_set` ref 的 `content_length` 必须来自同一 plan/assembly 的 ToolSetSnapshot manifest；三者都不能用 JSONL line offset/length、wire message 长度或当前文件长度替代。included request-only contribution 的 `content_hash` 必须覆盖 `{ "contribution_kind": <kind>, "body": <typed body> }` 的 JCS bytes；敏感正文由同一 detail manifest 保存并校验内部 content_hash；默认外部投影按访问策略隐藏正文与该 hash。optional omitted entry 不要求正文完整性字段，且不得由 history 从旧 message、当前 source 文件或 refs registry 重新拼接；history/restore 只展示或标记 omission/loss。included selection manifest 不完整时返回 `source-mismatch`/`detail-unavailable`，required source 的 omitted/unavailable detail 直接拒绝 seal/dispatch。

history/restore 在消费 selection 前必须校验每个 ToolSetRef 的 `tool_set_snapshot_id`、`source_revision`、`content_length`、`content_hash`、`tool_set_schema`/`tool_set_schema_version`、`tool_policy_version` 与同一 `tool_set_manifest[]` 的 `tool_policy` 逐字段相等，并把这些 manifest identity 纳入 `context-plan-hash:v2`。schema/config、policy 或 source revision 变化不得静默复用旧 plan；应报告 `plan-hash-mismatch`/`source-mismatch`，不可用 manifest 报告 `detail-unavailable`。`ContextContribution.contribution_kind` 不允许 `tool_set`，不保留旧迁移 quarantine 例外；history 不把 contribution 或 ToolSetRef 伪造成 message。

#### Scenario: Saver 提供已提交 selection 给历史读取

- **WHEN** history/restore 请求一个已 sealed 的 ContextAssemblySnapshot
- **THEN** 读取面使用 Saver 返回的同一 `selection[{plan_ordinal, ref}]` 和 manifest，不从低层 storage、当前 source 或 registry 重建顺序

#### Scenario: 复杂 view 仍使用同一入口

- **WHEN** active view 包含多级 rewind、replay、fork 或 compaction lineage 与显式 membership
- **THEN** Saver 仍使用同一当前格式内部reader 和已提交 SQLite context view/selection 解析流程，不切换到旧 Trace、v1 reader 或 rollout 前缀扫描

### Requirement: 正常历史 reader 只服务当前语义 Item 格式

正常history、checkpoint、Provider与fork入口 SHALL 同时核验原metadata和JSONL envelope版本，只接受已完整提交的格式4语义Item及其目标SQLite结构。旧格式、未知版本、版本不一致或转换未完成 SHALL 按原错误出口明确拒绝，保留原件，不开启旧reader、Part兼容解析、Trace回退或即时转换。

按用户确认退出未发布的v1→v2转换支持，删除旧转换及专用入口／测试；保留旧数据原件，不在普通查询中补链。其它有序SQLite结构迁移保持原owner和既有合同，本次退出不授权改写真实Home。

#### Scenario: 当前格式文本历史
- **WHEN** history读取格式4的assistant_output Item
- **THEN** 按Item身份和view成员关系返回安全文本投影，缺正文只沿原locator补读，不通过Part reader解释

#### Scenario: 旧格式或未完成转换
- **WHEN** 元数据／JSONL为旧版、不一致，或目标转换尚未发布
- **THEN** 明确报告格式／结构不匹配或转换未完成，原文件保留，不创建可运行的半成品view，不自动重写数据

#### Scenario: 旧转换命令不再作为修复建议
- **WHEN** 当前程序拒绝旧格式来源
- **THEN** 明确说明不支持转换并保留原件，不提示运行已删除的命令，不启动旧 reader 或 staging

### Requirement: Turn 是默认分页边界

历史加载必须使用统一的 `Turn.status` 闭合集合 `open | active | completed | completed_empty | interrupted | cancelled | failed | unknown`；其中 `completed_empty` 是唯一的无 canonical output 正常终态名称。普通 `cancelled` 及 fork 导入的全部历史 Turn（无论原 status）只能作为不可运行历史读取，不能由历史加载触发 `resume_turn` 或 `dispatch_replay`；对原 Turn 的这两种请求必须由业务层显式返回 `turn_not_resumable`。导入保留原 status、final item 和业务 hash，以目标本地冻结 namespace binding 核验历史归属，不把原历史批量改成 cancelled，不为此取消 source 执行。若需要重新执行，只能由独立的 `replay_as_new_turn` 创建新的 Turn/root/acceptance/initial execution，在 active view 登记新的 view-local `logical_turn_ordinal`，source history 可以作为上下文前缀但 source Turn/root 不能成为新 Turn 的 root，并记录 `replay_of_turn_id`，不能把新 Turn 创建操作混入原 Turn 的错误响应。

系统 SHALL 以完整 Turn 作为默认加载和分页单位。Turn 必须由 `TurnRecord.root_input_item_id` 表示它已接受的任务输入起点；真实任务根、显式 steer 的独立非 root 输入、工具活动和最终状态 MUST 保持在同一个 Turn 中。历史顺序使用当前 context view 的 `logical_turn_ordinal`，不使用会跨 branch/view 保持不变的全局 `turn_ordinal` 重排；root lookup 必须沿 view fork lineage 解析到同一个 TurnRecord。`pending_next_turn` runtime notice、request-only prompt、缓存保持型 source delta 和其它仅上下文输入不得创建 Turn、占用 root 或把一个 Turn 拆成独立分页项；overlay 正文只通过按需的 assembly/provenance 详情查看；默认历史允许返回不含正文的上下文存在性标记，标记关联实际请求边界且不占用 Turn、用户输入或活动计数。

存在性标记的展示锚点 SHALL 与任务根分离：首次派发的 System Prompt／初始内部用户角色注入标记位于 transcript 起点、第一个实际使用它的 Turn 根之前；打断提醒实际被后续请求使用后的标记位于后续实际使用它的新任务输入之前。标记属于原历史页的 metadata，不创建更早的伪 Turn，不因提醒产生于旧 execution 就归回旧轮次，也不只挂在 assistant response 内部。实时与纯历史加载遵守同一锚点；未派发使用的 pending 提醒不冒充已使用上下文。

完整 Turn 分页指保留真实 Turn 分组边界，不要求重新展示选定 view 已隐藏的成员。某 Turn 仍有可见 canonical 成员时，root 可仅保留为 hidden backing identity/排序坐标，summary/detail 只返回选中可见正文；不得因 root hidden 遗漏保留的回答，也不得为了分页把 root 加回可见历史或模型输入。普通完整 view 的原读取行为保持不变；具体分组和坐标规则复用 `session-turn-history`，不增加第二条 reader。

默认分页完整性 SHALL 指真实 Turn envelope 与成员归属不被拆散，不代表一页必须交付该 Turn 的所有正文。过程内部的 activity_outline 和选中 Item 正文可以有界续读，响应明确所覆盖成员与未加载范围；不产生伪 Turn、不以详情片段替换整个 Turn，不影响主时间线分页坐标。

#### Scenario: 多条补充输入属于原 Turn

- **WHEN** 同一活动执行先后接受多条显式 steer
- **THEN** 历史保持一个原 Turn envelope，保留原 root 和各独立输入的身份、顺序及应用结果，不合并正文或创建额外 Job；未应用正文可供历史阅读，但不因加载或恢复进入 Provider 选集

#### Scenario: 工具调用中的 Turn

- **WHEN** 一个 Turn 包含多个工具调用和工具结果
- **THEN** 默认 summary 返回一个 Turn，工具数量和状态作为 Turn 内摘要

#### Scenario: pending runtime notice 位于新 Turn 之前

- **WHEN** 被中断 execution 产生 pending runtime notice，随后用户提交普通输入
- **THEN** 历史以新用户输入的 `root_input_item_id` 开始新 Turn；notice 通过 ambient/assembly relation 参与请求，不成为用户消息或 Turn root；实际派发使用后，默认 metadata 返回位于新用户消息上方的轻量标记，右键才读取对应冻结正文

#### Scenario: 缓存保持型 source delta 不污染历史分页

- **WHEN** `AGENTS.md` 在两个普通用户 Turn 之间从 revision A 变为 B，并追加了 A→B 的 ambient `runtime_notice` delta
- **THEN** 默认历史只按已接受的真实任务根返回原有 Turn，不新增一条用户消息或独立 Turn；默认页可返回该 delta 的轻量存在性标记；用户明确选择查看后才通过冻结 assembly/provenance reference 读取正文

#### Scenario: 大型 Turn 的内部详情分页
- **WHEN** 一个 Turn 的工具活动或中间文本超过详情单页预算
- **THEN** 主时间线仍展示同一个 Turn，内部轮廓与正文分片补读且保留既有成员，未加载内容不被当作已删除或完整交付

#### Scenario: 无可公开正文的自动任务仍有可读过程
- **WHEN** 目标 Thread 接受一个内部触发任务，其根只允许公开来源摘要，且该 Turn 已产生工具结果
- **THEN** 摘要、工具结果和后续最终输出由同一个 Turn envelope 返回，默认响应不包含任务私有正文，Item 定点补读不揭露该正文

#### Scenario: 从父 Thread 回报打开委派来源

- **WHEN** 已结算委派的回报明确触发父 Thread 的后续对话，且父 Thread 的读取者打开来源报告
- **THEN** 父 Turn 只公开安全摘要和原 SessionThread／Turn 绑定。来源报告按该精确 Turn 走普通历史入口和过程续页，后续报告发布不会改变已打开的来源

### Requirement: 内部 execution history 由持久 admission 独立加载

历史 loader MUST 从目标 `(session_id, thread_id)` 的持久 `ExecutionAdmission`、execution owner state 与 committed canonical items 加载内部 execution history。无 cursor 时，有效 include 由请求中明确提供的集合决定；未提供时，tail 使用配置 `initial_include`，before/after/around 使用 `anchor_include`。两套内置默认集合各加入 `internal`，并保留原消息/summary 选择；显式配置覆盖按实际集合执行，不再新增 `default_include`。continuation 未提供 include 时沿用 token 冻结的有效集合，显式提供时必须相同；不得重新按方向或当前配置计算默认。只有有效 include 包含 `internal` 时，响应才填充顶层 `internal_executions[]`。Web 的默认集合保留原 messages/summary 并包含 `internal`；明确排除时不得查询后再合并、不得把 internal execution 塞进普通 Turn summary/detail，也不得从 source completed Turn 或邻接项推断归属。

`internal_executions[]` MUST 按 execution owner 身份返回 standalone history envelope；每项不得要求 `TurnDetailDTO`、`turn_id`、root 或 final pointer。`RuntimeNoticePayload` 的 history projection 只读取 `display_part`，Provider/checkpoint 消费的 `prompt` 不得出现在 Web history。内部输出仍按该 `execution_id` 的 committed item identity/order 投影，不挂到 source Turn；普通 Turn 的分页、`item_count`、elapsed 和 `final_response` 不因内部 execution 改变。

internal admission MUST 在同一权威事务冻结真实 `source_branch_id` 与 `source_view_id`；幂等重入复用原绑定，不能改绑当前分支。其 notice 和同 execution 的 response items MUST 在既有 `context_view_items` 中明确登记为 `source_kind=display_only`；该 membership 是当前视图中可展示成员的唯一事实。checkpoint 后继、rewind 和 fork 必须按选定源成员显式继承或裁切，fork 保留历史local ID并核目标本地snapshot归属binding；不得只凭 admission 的源 view、物理 sequence 范围或时间猜测当前成员，也不得新增第二 context tree。Provider 的 canonical history selection 只消费 `source_kind=canonical`，不从全局 catalog 补入 pending notice；当前 internal execution 的私有 prompt 及其自身已提交输出仍通过 admission 绑定的执行请求恢复路径消费，工具调用与结果保持协议闭合，不因展示成员隔离而丢失。

#### Scenario: 明确排除内部 execution

- **WHEN** history request 明确提供不包含 `internal` 的 include 集合
- **THEN** 响应不填充 `internal_executions[]`。仅登记为 `pending_next_turn` 的纯回报通知不创建 Turn；明确派发父 Thread 进行后续对话的回报按任务准入，在同一历史入口返回其 Turn 和可公开的来源摘要

#### Scenario: 显式加载内部 execution history

- **WHEN** include 显式请求 `internal` 且目标 thread 存在已持久 internal admission
- **THEN** loader 从该 admission 绑定的 execution 与 committed item 坐标返回独立 `internal_executions[]`；runtime notice 的 history projection 只使用安全 `display_part`，不得返回私有 prompt 或 branch result；默认 Web 只展示安全固定文案和标签，不渲染来源 ID。模型 prompt、控制 ID 和 source branch 正文不作为展示内容
- **AND** 输出不会被并入 source completed Turn，也不会增加任何 Turn 的 item count 或 elapsed 统计

#### Scenario: 分支切换不吸收其它分支的内部记录

- **WHEN** 两个分支分别有 internal execution，随后读取一个选定视图或执行 rewind/fork
- **THEN** 只返回该视图明确登记或继承的 display-only 成员；Provider 不因全局物理序号补入另一分支的 pending prompt，目标 internal dispatch 仍消费自己的 admission 输入

独立 envelope 仅可承载无 Turn 的真实业务执行及其允许公开的项目。接受独立对话任务产生的最终回复、思考和工具 SHALL 只按其 Turn 返回，即使任务来源不是用户消息。读取公共通知不曾获得派发权限，派生进度不进入对话 Turn 统计。
