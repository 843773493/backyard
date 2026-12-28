## MODIFIED Requirements

### Requirement: 缓存保持型 source overlay 必须保留稳定基线与增量
对于已经进入某次 sealed request 的 workspace instruction、skill metadata/body 或其它可变 runtime source，系统 SHALL 以已应用的来源建立缓存保持型 overlay。首次已应用的完整正文是 `base_ref`。后续同一有效来源的差异更新追加有序 `delta_ref`。完整更新、清空与再次激活沿原来源协议记录实际动作，不伪造补丁或不存在的目标版本。每个差异更新必须记录 `from_revision`、`to_revision`、diff algorithm/version、diff hash、source reference、`source_overlay_epoch` 和稳定幂等键。`ContextRequestPlan` MUST 分别携带 `history_view_revision` 与 `source_overlay_epoch`，并同时携带 base 与 delta refs。projector 保留稳定 base，按封存选择的应用顺序编码 delta。revision 字段只保存相应 owner 的冻结引用，不编码进 v4 模型来源块。middleware 不得通过编辑既有 LangChain message、system prompt 或 canonical base item 实现该行为。

同一活动执行中的应用位置以已采用且仍合格的内存前驱为准。持久应用与依赖在原事务中按序发布，读取可达切点时以实际已提交范围为准。原合同允许的历史应用在请求退役后仍有效。确定未发、已关闭的私有输入不可继承。未确认发送时不得凭提交位置推断已发送。来源和补丁的独立完整性依据不能扩展为逐普通 Item 或整份请求的摘要要求。

每个 `included=true` 的 `base_ref`/`delta_ref` 均须能从不可变引用解析完整的 source integrity manifest，无需逐请求展开或复制。字段至少包括 `source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、assembly-bound `contribution_id`/`contribution_ordinal` 和 plan-bound `plan_ordinal`。`contribution_id` 必须唯一解析对应的 `ContextContribution`，不能由 overlay ref、detail_ref 或 ordinal 推断。optional overlay omission 仍保留 tagged ref、plan ordinal、omission/loss、availability 和可得 source identity，但 contribution_id、detail、正文 length/hash 与 contribution ordinal 可以 null/未分配，且不得被应用为 delta。若 omitted entry 保留 contribution_id，必须与 manifest 一致。base 的 hash/length 覆盖完整 source body。included delta 的 `diff_hash` 覆盖规范化 diff body，同时另有其 source body `content_hash`/length，`from_revision`/`to_revision` MUST 与实际选定的基准应用和目标 owner 冻结引用相符。相同目标引用再次被选用时，以本次封存的应用位置区分。included manifest 缺失或与 sealed snapshot 不一致，恢复必须返回 `source-mismatch`/`detail-unavailable`。omitted entry 只恢复 omission/loss metadata，均不得读取当前文件猜测 overlay。

需要跨 checkpoint 或后续请求恢复的 delta MUST 追加为 `semantic_kind=runtime_notice`、`turn_scope=ambient`、`payload_kind=structured_content` 的 canonical item，并通过 `supersedes`/`materializes` relation 连接来源应用。只对当前 request 有效的 delta 可以保持 request-only，不能因此伪造 canonical item。overlay item 不得成为 Turn root/member，也不能因 wire role 为 `user` 而改变 Turn 顺序。已采用变化保留有序记录，记录存在本身不提供派发或跨执行继承资格，尚未进入请求的中间观察不进入该顺序。普通更新的 seal 只校验当前可见基准、此次目标绑定和产出的新字节，不回读同版本的历史应用或重放旧补丁来决定是否可提交。

同一 `prefix_epoch` 必须保留合格前驱的冻结前缀。按 `context-injection-lifecycle` 确认来源变化和派发资格，按请求保留规则读取旧切点。只有首次确立基准、获准且已提示的真实基准缺口、实际采用压缩或有效 ToolSet 强制重建才可物化相应来源。Rewind 或 Fork 本身只选择切点和恢复控制状态。已有可用基准时一律比较净变化。已确认的来源失效不等于历史证据损坏。仅路由变化按原语义重投影。

#### Scenario: `AGENTS.md` 变化不破坏稳定缓存前缀

- **WHEN** request A 已使用并 seal 了 `AGENTS.md` 的 revision A，随后文件变为 revision B
- **THEN** 下一次普通 request 继续引用 A 作为 base，并追加带 A→B provenance 的 delta。不得直接把 system base 替换为 B，也不得把未标注来源的 `HumanMessage` 当作 delta

#### Scenario: 回到被隐藏更新之前

- **WHEN** 目标切点只保留 A，曾经发送过的 A→B 已被隐藏，当前发布版本为 C
- **THEN** 保留 A，追加 A→C。若当前仍为 A 则没有来源增量。若当前仍为 B，按新分支的采用身份计算 A→B，不把旧应用从隐藏后缀移回

#### Scenario: 非 rewind 的只读 history view 不物化 source base

- **WHEN** history projection、history-prefix read或checkpoint restore只读取既有canonical history选择，且未执行compaction、rewind重建或ToolSet hard rebase
- **THEN** 系统不得新建prefix epoch或物化source。活动执行继续时复用当前已采用的合法前缀，冷恢复只复用已提交且有效的前缀。普通新请求的显式重建不得修改旧请求

#### Scenario: source overlay 失效必须失败关闭

- **WHEN** 当前操作仍要求原绑定且 source base/detail 缺失、本次所需的冻结证据不可读、revision/hash 不匹配，或 Provider/projector profile 与既有 prefix 不兼容且既无实际路由选择授权也无合法重建边界
- **THEN** reconciliation返回`overlay_invalid`或明确的source/detail/stable-prefix错误并阻止dispatch。不得读取当前文件后返回`overlay_materialized`

#### Scenario: 多次变化保留有序 delta 链

- **WHEN** A、B、C 已相继被不同请求采用并发送。另一个 Thread 在 A 后只完成 B 的观察，随后直接采用并发送 C
- **THEN** 前者保留 A base、A→B、B→C 的封存顺序，后者只追加 A→C。每个应用按其封存位置和稳定幂等键恢复。不要求重新读取当前文件

#### Scenario: source overlay 只在合法新 prefix epoch 物化

- **WHEN** 首次组装、已提示且获准的普通历史基准缺口恢复、实际 compaction 或 ToolSet hard rebase 已建立合法新 prefix epoch，并且该边界的reconciliation决定以activation snapshot中已发布的tracked revision C 替代可见基准和增量，且保留尾部不依赖被替换的中间版本
- **THEN** 系统创建以C为完整base的新`source_overlay_epoch`。`root_eligible`可按owner声明合并到唯一新root，`tail_only`保留独立user-role item。被替换的 A 与相应更新沿原保留规则继续供旧切点使用，不在新active plan中重复应用，也不修复或伪造旧sealed assembly

#### Scenario: source 未进入 request 时不制造 diff

- **WHEN** workspace skill 的 `SKILL.md` 在当前 request 中从未被加载或使用，随后只发生 body 变化
- **THEN** 系统不为该未使用 source 额外注入 delta。只有已进入 request 的 skill metadata/body 才建立 base/delta lineage

#### Scenario: source 详情不可用时显式失败

- **WHEN** overlay 需要的 source revision/detail 被删除、越权或 hash 校验失败
- **THEN** 普通历史仍可读取已提交 canonical item 和安全 provenance，但 exact replay/依赖该 overlay 的新 assembly 返回明确的 source-mismatch 或 detail-unavailable，不静默使用当前 source

#### Scenario: 续聊准备按可见应用位置核验

- **WHEN** 固定当前前缀和本次选用的基准、正文规模，在同 Thread 增加无关的历史应用和分支，再准备普通来源更新
- **THEN** 基准定点读取和新来源校验不随无关历史线性增长。真实 Fork 普通预检以完整 HTTP 响应、打开目标以正确 Composer 可操作、后继首次续聊以捕获真实 Provider dispatch 为终点，适用既有交互预算并单列上游模型等待

### Requirement: 历史 view 变化与运行时 source 变化必须独立重协调

请求准备 SHALL 在同一决策中分别确定可见历史、来源应用和目标投影。复用现有 `history_view_revision`、`source_overlay_epoch`、ToolSet 与策略绑定、投影 profile、`prefix_epoch` 及其原因和请求身份。沿原入口表达 `history_view_changed`、`overlay_reused`、`delta_appended`、`overlay_materialized` 或 `overlay_invalid`。一个状态发生变化不得推导其他状态也必须变化。不得以来源或策略变化伪造用户消息或开启 Turn。Gateway 联邦操作策略只在实际发现、发送、读取、等待和转送时按当前版本核验。

#### Scenario: Rewind 创建显式前缀边界

- **WHEN** 回退隐藏部分历史并登记待处理的 rewind 变化
- **THEN** 新视图立即生效。下一次真正的模型请求才采用首个 rewind 前缀、必要来源变化和待处理事实。单纯切换视图不物化来源

#### Scenario: 被隐藏的增量不跨越切点

- **WHEN** 切点在来源 A→B 后、B→C 前，现发布 D，原 B→C 已不在视图
- **THEN** 查询切点可见的 B 和当前冻结的 D，最多追加一次 B→D。不从后来的应用、缓存或当前文件补造 C。snapshot 和 untracked 不随当前发布版本自动刷新

#### Scenario: 非文本变化按真实影响处理

- **WHEN** 环境、内部扩展目标、工具定义、附件权限、投影能力或实际模型路由发生变化
- **THEN** 普通指引只在尾部更新，内部目录变化不自动改变 ToolSet。Provider 可见工具绑定确实变化时在安全边界强制重建。实际路由单独改变 profile 时记录 `provider_changed` 并重投影合格内容，不重新取源。必要附件按当前资格处理。记录真实变化原因与既有完整性依据，不允许未授权策略漂移

#### Scenario: 必要证据不一致

- **WHEN** 来源版本、工具策略、必要正文或所属视图无法对齐
- **THEN** 返回明确的 invalid、mismatch 或 detail-unavailable，保留原请求和历史，阻止混用不同切点的派发

## ADDED Requirements

### Requirement: 业务通知结清不得驱动历史前缀清洗

系统 MUST 继续通过原业务入口记录打断、提醒、任务结果及 Fork 说明。通知的业务效果由所属模块按原身份结清。新请求不得写入或依赖 `runtime_notice_consumed`，不得借此换代、删除已派发的历史或触发 CSM 重建。保留已支持旧记录所需的只读解释。

#### Scenario: 已派发的提示与未派发的执行私有帧并存

- **WHEN** A 中一条打断提示已随请求送达，另有仅封存未派发的执行私有帧，B 开始续聊
- **THEN** 保留已派发的合格前缀，打断效果不重复执行，未派发帧不跨执行继承。没有额外的清理代次，来源的 ambient 更新仍可正常追加

### Requirement: 模型投影和编码缓存可独立丢弃

投影 owner SHALL 仅复用经过验证且连续的目标前缀，独立判定业务投影与 SDK 编码的资格。身份至少区分原 owner、有效位置、目标协议、适配器、实际影响输入的选项、工具绑定与投影策略。仅缓存同一活动执行的当前和最近一个不同转换目标。两者的业务投影、编码块、索引和因缓存延长寿命的对象按实际占用去重，合计最多 16 MiB。超限先淘汰闲置项，单份超限不缓存。不得跨执行、Fork 或重启继承可变缓存。禁止缓存凭据或可变 SDK 对象，不得通过缓存改变选集、授权、模型参数、来源应用或请求身份。命中不得省略上游协议所需的完整输入。

#### Scenario: 热续跑与冷投影一致

- **WHEN** 同一合法输入分别从暖缓存、缓存淘汰、进程重开和缓存配额不足路径发送
- **THEN** 同一目标实收的上下文帧逐字节一致，其他请求参数按既有协议保持等价。冷建不新增来源变化、压缩或 epoch。真实模型窗口不足仍走容量判断

#### Scenario: 两个目标来回切换

- **WHEN** 协议、图像输入能力、工具或实际编码选项发生变化，随后切回原目标
- **THEN** 只复用各自仍匹配的连续范围，首次不匹配处按所选协议重新投影。不得穿透目标、借用其他分支的尾部或将缓存命中当作授权依据

#### Scenario: 投影进度和编码进度不同

- **WHEN** 同目标业务投影覆盖到第 8 项，已采用且连续的编码只覆盖前 5 项，本次选择了 10 项
- **THEN** 能独立追加时只投影第 9 至 10 项，编码第 6 至 10 项，按协议发送完整的 10 项。编码存在缺口时不能以最后一个块的位置推算连续范围。并发取消、过期回调或失败尝试不得让两个进度互相覆盖

#### Scenario: 尾部重新分组或协议无法独立追加

- **WHEN** 新增项改变前一组的合法编码边界，或目标无法证明独立追加与完整构造等价
- **THEN** 仅复用仍可证明的完整连续编码范围，必要时从头按已冻结的合法选择构造。不得截断工具组、遗漏媒体或改变已冻结来源分组。若同一 epoch 的稳定上下文被破坏则明确拒绝，不能借冷建掩盖冲突

#### Scenario: 缓存释放与可信历史损坏

- **WHEN** 执行结束、目标被淘汰，或验证发现权威历史与预期父位置冲突
- **THEN** 前两者在最后一个在途消费者释放后回收可丢弃引用。权威冲突必须阻止派发并报告具体范围，不得当成普通缓存未命中
