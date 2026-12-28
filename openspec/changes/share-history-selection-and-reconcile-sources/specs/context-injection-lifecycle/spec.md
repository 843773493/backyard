## MODIFIED Requirements

### Requirement: 已提交上下文前缀必须保持字节级稳定

系统 SHALL 把 Provider profile 下按 plan ordinal 排序并序列化的 wire context item frames 作为稳定前缀边界。在同一 prefix epoch 内，新 sealed assembly 必须完整保留选定的合格父 assembly 的冻结 context bytes，并且只能在其后追加新 item。不得修改旧 item 的 role、正文、content block、空白、编码、顺序或序列化。同一 epoch还必须绑定完全相同的 Provider projection profile、ToolSetRef和影响 root/tool visibility的 policy hash。首次组装、实际压缩、回退和 ToolSet 强制重建可建立新 epoch。换代本身不授予重写来源或提升角色的资格。此外，模型路由明确选择不同 Provider profile（包括真实失败后的 fallback）且没有实际compaction时，MUST 以 `provider_changed` 建立仅重投影的 epoch，仅复用合格前驱范围内的正文、角色、来源身份及顺序，不重新观察来源、编译 root、刷新 view 或伪造 ToolSet change。

从完整请求已退役的旧切点继续执行时，按 `itemized-rollout-context` 的保留规则使用仍可验证的历史重建新请求。

跨执行续写的合格前驱 MUST 屏蔽仅属于已结束执行且无已派发依据的请求内控制帧。不得仅因 seal 较新而选其完整内容为父前缀。原 seal 和精确重放不变。原前驱 owner 只复用仍合格的连续前缀，再追加合法新尾部，不为确定未派发的帧建立清理 epoch。派发未知沿原恢复合同，不把失败、终态或 seal 单独当作已派发证明，也不因此重发原请求。跨 Provider 重投影只消费同一合格范围。

实际模型选择后的容量准备 MUST 先区分重投影与正文替换。纯provider_changed保留上述冻结内容合同。若较小窗口必须改变active history，系统 SHALL 显式经原compaction owner应用适用候选或完成阻断生成，登记compaction原因并生成新view／plan／assembly和请求身份。两类原因可由原epoch owner在同seal记录，但不得以provider_changed名义偷偷替换正文或重新观察来源。候选ready本身不改变view、epoch或已封存请求。

#### Scenario: 普通 source 更新只追加后缀

- **WHEN** 已提交 assembly 后 AGENTS、Skill、团队状态或其它 runtime source 发生变化
- **THEN** 目标及工具兼容、合格范围未截断时，下一次请求以合格父请求的冻结上下文字节为前缀，只在尾部追加实际变化的来源。确认失效时按下述来源规则处理

#### Scenario: 普通 canonical item 只追加后缀

- **WHEN** 真实用户消息、assistant/reasoning、tool call或配对 tool result在当前 ToolSet与 active view下提交
- **THEN** owner保持当前 prefix epoch，并按 canonical ordinal只在父 assembly尾部追加对应不可变 item frames

#### Scenario: 重复 dispatch 复用同一字节

- **WHEN** 按原对账、准入和来源规则允许精确重试同一 sealed assembly
- **THEN** 系统复用已封存的 item 顺序和 Provider serialization，不重新投影、合并或格式化上下文

#### Scenario: 回退保留目标检查点的有效请求前缀

- **WHEN** 回退开启新 prefix epoch，且目标检查点引用的封存 assembly 与本次请求使用相同 Provider profile 和 ToolSet 兼容键
- **THEN** 系统沿目标 assembly 的发送顺序复用仍有效的连续前缀，从第一条不再有效的帧开始重建。仍在回退边界内且切点内冻结的版本、正文、角色、追踪和替换关系均相同的帧保持原字节与消息分组，包括由已冻结资源派生的 MCP 指引。等价的完整 root 保留原封装，内部 epoch 原因不触发 `activate` 到 `restore` 的改写。对当前来源的变化只追加相对于切点的净更新或失效说明，旧 assembly 保持不可变。

#### Scenario: 采用压缩摘要时保持未变的 system

- **WHEN** 采用摘要后重建前缀，新 system 的来源协议、完整来源顺序、身份、版本、正文、追踪和替换关系均与前驱一致
- **THEN** 新 epoch SHALL 沿用前驱 system 的模型可见封装字节，不因 `activate`／`restore` 重编码。新 epoch 和来源 provenance 仍如实封存，不修改旧 assembly。来源有实际变化时仍编译当前有效 system。

#### Scenario: 稳定前缀校验失败

- **WHEN** 新 assembly 的父前缀证据与合格父 assembly 不一致，或已发现长度、已有 hash 或字节冲突
- **THEN** 系统阻止 Provider dispatch 并返回明确的 stable-prefix violation，不以 cache miss 或重新组装静默继续

#### Scenario: 已组装 thread 切换 Provider profile

- **WHEN** SessionThread已有sealed assembly，用户或控制面把desired model/provider projection profile改为不同值，但既没有本次实际模型路由的明确选择，也没有实际compaction、rewind或有效ToolSet hard rebase
- **THEN** owner保持原applied profile和assembly，返回`provider-profile-change-requires-rebuild`且不dispatch。不得静默继续使用旧模型、绕过路由授权创建epoch或用no-op ToolSet变化伪造rebase

#### Scenario: 跨 Provider fallback 保留冻结上下文

- **WHEN** 实际路由选中的 Provider 在请求或流迭代阶段失败，原重试策略与当前授权均允许且结果已核实可重试，随后选择不同协议或 profile 的候选，且本次不需要实际compaction
- **THEN** owner 在原采用边界一起确定 `provider_changed` epoch 和新 profile 请求，旧 assembly 保持不可变。root 正文及 provenance、合格前驱的 canonical/source 帧保留正文、角色和顺序。当前尝试仍需的新增输入按实际目标单独核验，只转换投影并按原合同追加新 item。失败和成功请求均保留各自的请求身份及原合同要求的完整性依据。工具循环后再次选择候选以及进程重启恢复仍能读取全部历史，不因上次失败的 profile 锁死

#### Scenario: 合法边界应用 pending Provider profile

- **WHEN** desired profile已变化，随后实际compaction、rewind或有效ToolSet hard rebase建立合法新epoch
- **THEN** owner把新profile、对应projection bytes和首个新epochassembly原子applied并保存旧/新profile provenance。initial assembly则可直接采用当时desired profile

#### Scenario: 合法重建边界

- **WHEN** 首次组装、实际上下文压缩、rewind 重建 active view或 ToolSet hard rebase发生
- **THEN** 系统创建新的 prefix epoch并记录 `initial`、`compaction`、`rewind`或 `toolset_changed`原因。新 epoch内的后续请求重新遵守字节级稳定约束

#### Scenario: ToolSet 变化不得沿用旧 epoch

- **WHEN** 下一次模型请求的 ToolSetRef或工具 policy hash不同于当前 applied binding
- **THEN** 系统不得在旧 prefix epoch继续 seal或只追加工具切换文本，必须先执行 ToolSet hard rebase

#### Scenario: 小窗口fallback需要真实压缩

- **WHEN** 实际fallback模型的容量不足以容纳旧冻结输入，而可用候选能够适配
- **THEN** 原owner先显式应用compaction并按新预算封存该候选模型请求，保留compaction与provider_changed真实原因。旧失败请求和assembly保持不变，新正文拥有新的请求身份

#### Scenario: 仅后台候选完成

- **WHEN** 当前请求仍在运行，后台摘要候选ready
- **THEN** 不替换当前请求正文、不推进source applied revision或prefix epoch，只在下一合法请求准备边界按真实预算决定应用

### Requirement: Root system 与 post-user source role 必须按位置确定

每个source owner SHALL用typed `root_placement=root_eligible|tail_only`声明根指令资格，CSM不得从路径、文本或`extensions`推断。每个合法prefix epoch的最顶层root context SHALL至多投影为一个`wire_role=system` source item。无可继承历史的首次组装、实际压缩或 Provider 可见 ToolSet 强制重建时，compiler MAY把仍在active view且被owner声明`root_eligible`的受信来源当前完整状态按确定顺序合并成该新root。`tail_only`来源，包括默认外部MCP工具指引，只能作为user-role数据。除此之外，第一个实际进入模型选集的任务输入之后任何 source完整内容、delta或恢复 SHALL作为独立逻辑item追加，按本spec的来源消息分组合同投影为`wire_role=user`消息，不得改写、合并或前插旧前缀。新epoch物化必须记录base/delta lineage并避免重复选择，旧canonical item和sealed assembly保持字节不变。wire role不能改变canonical source identity、scope或Turn归属。多个逻辑source item允许共享一条新wire消息，不改变其独立生命周期。

#### Scenario: 首次组装 root context

- **WHEN** Session/branch 在第一个任务输入前组装基础说明、初始 AGENTS 和 Skill metadata
- **THEN** 系统将这些初始贡献编译为一个最顶层 system wire item，并封存其 source provenance

#### Scenario: 用户消息后加载完整 Skill

- **WHEN** 模型在真实用户消息之后调用 `skill_load` 并读取完整 Skill activation
- **THEN** activation 作为新的 ambient source item追加到上下文尾部并投影为 user role，不前插或合并进 root system item

#### Scenario: 回退复用原位置，压缩可整理有效来源

- **WHEN** 回退或 Fork 有可用前缀，或摘要已实际替换原上下文
- **THEN** 前者保留切点内原 root 和分组，新增来源变化按尾部 user 消息分组。后者只在真实重建时合并当前有效且具备 `root_eligible` 资格的来源，`tail_only` 仍按原合同独立或分组发送，旧链不重复投影

#### Scenario: Provider 原生工具 role

- **WHEN** Provider 协议要求 tool call 或 tool result 使用其原生 role/item type
- **THEN** 系统保留该协议 role。post-user user-role 规则仅约束 CSM source item

#### Scenario: ToolSet hard rebase 重编译条件化 root

- **WHEN** ToolSet变化使一个仅在特定工具 policy下启用的初始 instruction source改变 included状态
- **THEN** assembly compiler只在新的 `toolset_changed` epoch按owner的`root_placement`重编译最顶层root system item。`tail_only`和真实用户/工具协议事实仍保留其原有顺序与role，旧sealed assembly不变

### Requirement: Rewind 与 compaction 必须遵守模式和恢复 role

系统 SHALL在rewind时从目标checkpoint恢复版本化tracking registration，按snapshot、tracked、untrack语义重建active view，并提交`PendingPrefixEpochTransition(reason=rewind)`。compaction提交summary/view时登记对应`reason=compaction` transition。pending transition没有wire bytes且不是applied epoch。下一次真正model-call preparation需要恢复/物化tracked source时 SHALL在同一owner事务中保存实际采用的净变化或完整基准、seal首个新prefix epoch assembly并消费transition。失败保留已提交view/transition但不追加半成品、不应用epoch或dispatch。同epoch或`tail_only`恢复/物化source必须保留独立逻辑item并按来源分组合同投影为user消息。只有符合前述根指令编译条件时，`root_eligible`受信source的完整有效状态可合并唯一system root。

任何会用于继续执行的 rewind、compaction、replay 或 Fork 目标 view SHALL 在创建 view 或 pending transition 前验证该操作适用的工具协议边界。用户工具 Item Fork 的准入及其子分支已冻结的缺失关系按 `checkpoint-context-branching` 的「用户可从已提交的工具参数或结果创建分支」处理。其它新切断的配对 SHALL 返回 `tool-protocol-boundary-conflict`，保持旧 view 与 transition，返回最近安全锚点元数据。所有 Provider dispatch 均要求实际封存请求已经合法配对。

#### Scenario: 有排队写入时回退

- **WHEN** 原视图仍有未落盘的尾部更新和压缩观察，用户请求回退
- **THEN** 原控制入口停止旧代接纳，等到目标切换所需的提交位置和依赖完成，锁内复核精确切点后提交新视图。只恢复切点可见的来源。旧代的确认、候选和迟到工具结果均不能改写新视图

#### Scenario: rewind anchor 切入 tool 调用组

- **WHEN** rewind anchor保留assistant tool-call group却排除其中任一匹配terminal result
- **THEN** 系统返回`tool-protocol-boundary-conflict`，不改变active view、不创建pending prefix epoch transition，并向调用方返回可重选的安全anchor metadata

#### Scenario: snapshot 被 rewind 移除

- **WHEN** snapshot activation item 位于 rewind cutoff 之后
- **THEN** 该 item 从 active view 消失，系统不读取文件、不重新追加也不创建 tracking registration

#### Scenario: tracked revision 被 rewind 移除

- **WHEN** rewind 目标 checkpoint 仍包含 tracked registration，但其最新已注入 revision 不在重建后的 active view
- **THEN** 下一次模型准备从冻结的 Registry 快照取得已发布版本，按切点内最后可见应用计算净变化。不存在可沿用基准时才按首次激活或获准的缺口恢复规则建立基准。与首个新请求和 transition 消费一起采用并原子提交。必要快照不可用时保留 view 与待处理状态，不追加或派发，不读文件、网络或其它 Provider

#### Scenario: 回到自动来源首次登记之前

- **WHEN** AGENTS 或自动 instruction 来源首次在 input checkpoint 之后的 preparation 登记，而 rewind 目标控制快照尚无该来源。自动 instruction 包括 Agent 基础说明、运行时身份、CSM 协议、Skill catalog metadata 及已启用工具的团队、Todo、Filesystem、compact 规则
- **THEN** 原 owner 仅保留该自动来源已有的 tracking 声明，清空后来观察、applied revision 与选择序号。下一次 preparation 从所属 owner 的本次冻结发布版本重新装配。已有 untracked 声明不得自动激活。Skill 正文等显式激活来源仍按目标历史边界停用，不因 root 资格、source ID 前缀或重复 register 恢复。旧 canonical item、assembly 与 request hash 保持不变

#### Scenario: untrack 状态参与 rewind

- **WHEN** rewind 目标 checkpoint 位于一次 untrack 之前或之后
- **THEN** 系统分别恢复该 checkpoint 当时的 tracked 或 untracked 状态，不使用进程当前内存状态覆盖 checkpoint 因果顺序

#### Scenario: 显式snapshot转换参与rewind

- **WHEN** Skill由tracked显式切换为snapshot，随后rewind到转换前或转换后的checkpoint
- **THEN** 系统分别恢复当时的tracked或snapshot状态。转换后的snapshot不自动恢复被移出的正文，不能因历史上曾tracked而重新启用追踪

#### Scenario: 编辑回退到模式转换前的 Turn

- **WHEN** 正常执行已产生多个 Turn 及 tracked／snapshot／untrack 转换，用户从正式编辑入口回退到指定 Turn 输入之前，包括连续回退
- **THEN** canonical 内容与 activation 引用沿来源 checkpoint 和精确 cut 恢复，追踪控制态沿该 Turn 输入前的冻结 state header 恢复。两种 checkpoint 身份由同一 owner 的 typed intent 与控制事件绑定并在同一事务校验提交，不使用最新来源 checkpoint 的后续模式覆盖历史控制态，也不改写旧 assembly 或封存追踪字段

#### Scenario: compaction 物化 tracked source

- **WHEN** active source 为 `A(base) + A→B(delta) + B→C(delta)` 且 compaction 实际重建上下文
- **THEN** 当覆盖范围包含完整更新链且保留尾部不依赖中间版本时，压缩先提交 view 和待处理变化，下一次真正model-call preparation把以C为完整内容的新revision、首个compaction epoch assembly与transition消费原子提交。`root_eligible`只在新root投影一次，`tail_only`保留独立逻辑item并按来源分组合同投影为post-user消息，旧链保留审计引用

#### Scenario: compaction 处理 snapshot 或 untracked 内容

- **WHEN** compaction 遇到 active view 中的 snapshot 或 untracked Skill 内容
- **THEN** 系统只能使用已提交 item/detail决定是否携带，不重新读取 `SKILL.md`，CSM 不执行自动恢复

## REMOVED Requirements

### Requirement: 撤回已封存记忆时重建后续派发前缀

**Reason**: 删除记忆终止其当前效力。用户仍可在已有对话和获准的分支中讨论当时的信息。
**Migration**: 按下述统一来源规则处理新请求。保留旧请求及既有换代记录的历史含义，不回填此前没有派发的内容。新写入停止使用 `memory_source_withdrawn`、`user_instructions_withdrawn` 和 `resource_source_withdrawn`。

## ADDED Requirements

### Requirement: 来源停止生效保留可见历史并增量通知模型

来源 owner SHALL 发布当前有效集合及确认的变化。CSM MUST 比较选定切点已经采用的状态和当前发布状态。已合法派发且仍在该切点可见的帧允许随获准的后续请求继续发送。删除记忆、停用指令、资源确认消失、离开团队均只终止对应来源的当前效力。不得为此删改历史、主动触发 Turn、开启独立前缀代次或重新读取已失效正文。删除、停用与 Fork 的用户说明 MUST 明示旧对话可能保留并继续向模型提供已有内容。 失效只针对已生效、仍在范围内的具名来源或成员，按既有来源协议表达。若成员没有独立模型可见身份，按同一逻辑来源追加精确差异或完整替换。不得用空白观察、可选省略、取消追踪或一次预览代替撤销。

本变更对 `agent-memory` 的「共享记忆由后端存储并经 CSM 发布」限定如下。禁止使用已撤回记忆约束当前记忆查询、有效视图、重新激活和新引入的正文。已获准继续发送的历史帧只能作为过去事实。历史记忆来源帧及其更新、失效说明 MUST NOT 成为聊天压缩或后续记忆提取的对话证据，不得通过重新提取、复制或更换受众恢复已撤回条目。真实用户消息仍沿原取材规则核验。仅在目标有权接收选定历史的范围内允许复用，当前操作无权传送该历史时明确拒绝，不为此引入逐条清洗历史的写入路径。

#### Scenario: 删除聚合帧中一条记忆

- **WHEN** 一条已派发的记忆与另一条有效记忆及 Skill 同处一帧，用户删除第一条并继续对话
- **THEN** 实收请求保留原帧的分组和字节，仅在尾部明确标识该条记忆已失效。其他来源不重发为新基准。继续发送、重开和再次观察同一失效均不重复追加
- **AND** 无该历史的新会话不加载已删除记忆，也不出现无来由的失效说明

#### Scenario: 跨端撤回结果未知或有效视图过期

- **WHEN** 个人记忆更正回执丢失、消费端仍有旧快照，或者派发前观察失效，项目记忆仍有效
- **THEN** 仅沿原观察与写入回执核实受影响条目。不得以旧快照继续激活、不生成虚假的永久删除，也不撤销独立的项目来源。若旧规则仍在可见前缀中且原合同允许继续，明确标记当前不可用。无法保证必要授权或说明时阻止该次派发。模型准备和发送不发起远端查询
- **AND** 重新连接、进程重开、普通 404 或迟到旧回执不解除未确认限制。确认删除后不能重新激活，确认仍有效后按实际可见基准恢复，不重复发布相同状态

#### Scenario: 保留历史不能重新生成已删除记忆

- **WHEN** 自动提取、聊天压缩或独立副本读到原记忆帧和随后停止生效的说明
- **THEN** 原帧仍可在获准的原历史中查看。提取器不得据此写回当前库，摘要不得据此重建偏好或指令。真实对话中的既往进度可以作为当时事实保留

#### Scenario: 更新、停用和重新启用

- **WHEN** AGENTS.md、用户指令或记忆从 A 更正为 B，随后被停用，最后重新启用，每一步均有新的合法采用
- **THEN** 按来源合同依次追加净更新、一次失效说明和新的有效基准。只支持完整更新的来源追加替换，禁止改写原帧或从失效状态继续应用旧差异

#### Scenario: 退出团队后讨论过去的进度

- **WHEN** 获准复制的切点已有团队进度，目标 Thread 没有该团队的当前访问权
- **THEN** 保留已派发的进度背景，明确该状态仅代表当时情况。读取团队现状、获取附件字节、发送团队消息和执行工具均按当前授权决定，历史内容不能充当凭据

#### Scenario: 暂时无法确定来源状态

- **WHEN** 发布者断线、读取被拒绝或确认版本失败，未提供权威的停止生效事实
- **THEN** 不推断删除，不合成空正文。依赖该次授权或必要快照的请求明确失败，保留最后可信状态，不把旧状态当成当前许可

### Requirement: 派发资格和来源变化在原请求边界核对

派发 owner MUST 在每次物理发送交给传输前沿原准入入口核对该次目标、尝试身份、有效前驱、已发布的相关失效事实与必要授权。初发、SDK 内部重发、流失败后的回退、恢复和精确重试同样适用。若底层重试不能复核资格，应由具备该能力的原重试入口统一决定。仅使用当前已核验且未过期的本地发布状态及原操作限制，不重新读取源正文。历史传送资格不成立时拒绝该次操作，不能借命中、差分删除行或跨目标重发绕过。已确认先于准入的变化必须生效，可能已发送后发生的变化不回写该次尝试。结果未知沿原身份对账，不假定已送达或未发送，不自动重发。精确重试只允许原字节。

#### Scenario: 确认失效发生在准备与首次派发之间

- **WHEN** 待发送请求首次包含记忆 M，尚未派发便确认 M 已删除，同时历史中的已派发来源 N 停用
- **THEN** 阻止旧准备发送，关闭旧尝试并沿原冲突机制以新的请求身份重新准备，不复用旧键发送不同载荷。新请求不泄露 M，保留历史中的 N 并追加其失效说明。失败时无半次采用或新 Turn

#### Scenario: 封存与重试之间发生变化

- **WHEN** 必要的失效说明使既有请求不再满足精确重试资格
- **THEN** 明确终止该次重试，保留原证据。仅在原策略允许发起新请求时按新状态准备，不修改重试体，不重放已执行的工具

#### Scenario: 结果未知时不能绕过对账

- **WHEN** Provider 可能已经收到请求，本地尚无可靠派发结论，此时来源变化
- **THEN** 沿原操作身份核实，禁止以刷新来源、清缓存或更换目标为由再次投递

#### Scenario: 内存已采用但关闭未发送的尝试

- **WHEN** 模型此前已见 A，本次 A→B 已在内存采用或已写入，发送前确认未发并关闭，之后来源变成 C，旧写入回执晚到
- **THEN** 从 A 选择 A→C。不得携带 B 的私有内容，不得以 B 为差异基准或让 B 的失效说明冒充已送达。仍合法的用户输入和工具结果按原身份保留。重开、后继执行与 Fork 得到相同的合格范围
- **AND** 若关闭前已确定发送 B，即使响应为空或失败，也按已派发的可见事实处理。原请求结果、可自动重试资格与历史可继承范围分别判断

#### Scenario: 失效说明不能被省略或提前消费

- **WHEN** 当前可见前缀包含有效来源，已确认其失效，但新请求因容量、可选省略或派发前取消没有交付该变化
- **THEN** 不得在仍带有效旧规则且缺失必要说明的情况下发送。按原压缩与容量规则重新准备或明确失败。后续合格请求仍需表达该变化，直到旧规则已从合法新基准消失或该说明确实进入可继承前缀

#### Scenario: 取消跟踪和确认失效独立

- **WHEN** 来源保持原有效正文，仅发生 untrack、冻结为 snapshot、等价引用更新或多次观察后回到原状态
- **THEN** 不生成虚假的删除或重新激活说明。模式变更按原控制事实恢复。实际操作仍核对当前权限，不能借 snapshot 延续已撤销的操作授权
