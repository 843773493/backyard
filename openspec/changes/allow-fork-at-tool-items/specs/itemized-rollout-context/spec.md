## ADDED Requirements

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

## MODIFIED Requirements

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
