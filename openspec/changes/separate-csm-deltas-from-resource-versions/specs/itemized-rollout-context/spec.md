## MODIFIED Requirements

### Requirement: 缓存保持型 source overlay 必须保留稳定基线与增量
对于已经进入某次 sealed request 的 workspace instruction、skill metadata/body 或其它可变 runtime source，系统 SHALL 以已应用的来源建立缓存保持型 overlay。首次已应用的完整正文是 `base_ref`；后续源变化只能追加有序 `delta_ref`，每个 delta 必须记录 `from_revision`、`to_revision`、diff algorithm/version、diff hash、source reference、`source_overlay_epoch` 和稳定幂等键。`ContextRequestPlan` MUST 分别携带 `history_view_revision` 与 `source_overlay_epoch`，并同时携带 base 与 delta refs；projector 保留稳定 base，按封存选择的应用顺序编码 delta。revision 字段只保存相应 owner 的冻结引用，不编码进 v4 模型来源块。middleware 不得通过编辑既有 LangChain message、system prompt 或 canonical base item 实现该行为。

每个 `included=true` 的 `base_ref`/`delta_ref` 都必须展开为完整的 source integrity manifest，而不是只保存 ref 字符串：至少包括 `source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、assembly-bound `contribution_id`/`contribution_ordinal` 和 plan-bound `plan_ordinal`。`contribution_id` 必须唯一解析对应的 `ContextContribution`，不能由 overlay ref、detail_ref 或 ordinal 推断。optional overlay omission 仍保留 tagged ref、plan ordinal、omission/loss、availability 和可得 source identity，但 contribution_id、detail、正文 length/hash 与 contribution ordinal 可以 null/未分配，且不得被应用为 delta；若 omitted entry 保留 contribution_id，必须与 manifest 一致。base 的 hash/length 覆盖完整 source body；included delta 的 `diff_hash` 覆盖规范化 diff body，同时另有其 source body `content_hash`/length，`from_revision`/`to_revision` MUST 与实际选定的基准应用和目标 owner 冻结引用相符；相同目标引用再次被选用时，以本次封存的应用位置区分。included manifest 缺失或与 sealed snapshot 不一致，恢复必须返回 `source-mismatch`/`detail-unavailable`；omitted entry 只恢复 omission/loss metadata，均不得读取当前文件猜测 overlay。

需要跨 checkpoint 或后续请求恢复的 delta MUST 追加为 `semantic_kind=runtime_notice`、`turn_scope=ambient`、`payload_kind=structured_content` 的 canonical item，并通过 `supersedes`/`materializes` relation 连接来源应用；只对当前 request 有效的 delta 可以保持 request-only，不能因此伪造 canonical item。overlay item 不得成为 Turn root/member，也不能因 wire role 为 `user` 而改变 Turn 顺序。多个已经封存的变化保留有序应用记录，尚未进入请求的中间观察不进入该顺序。普通更新的 seal 只校验当前可见基准、此次目标绑定和产出的新字节，不回读同版本的历史应用或重放旧补丁来决定是否可提交。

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

- **WHEN** A、B、C 已相继被不同请求封存；另一个 Thread 在 A 后只完成 B 的观察，随后直接封存 C
- **THEN** 前者保留 A base、A→B、B→C 的封存顺序，后者只追加 A→C。每个应用按其封存位置和稳定幂等键恢复；不要求重新读取当前文件

#### Scenario: source overlay 只在合法新 prefix epoch 物化

- **WHEN** 首次组装、实际compaction、rewind重建或ToolSet hard rebase已建立合法新prefix epoch，并且该边界的reconciliation决定以activation snapshot中已发布的tracked revision C替代可见base+delta链
- **THEN** 系统创建以C为完整base的新`source_overlay_epoch`；`root_eligible`可按owner声明合并到唯一新root，`tail_only`保留独立user-role item。旧A base与增量只作为不可变审计记录，不在新active plan中重复应用，也不修复或伪造旧sealed assembly

#### Scenario: source 未进入 request 时不制造 diff

- **WHEN** workspace skill 的 `SKILL.md` 在当前 request 中从未被加载或使用，随后只发生 body 变化
- **THEN** 系统不为该未使用 source 额外注入 delta；只有已进入 request 的 skill metadata/body 才建立 base/delta lineage

#### Scenario: source 详情不可用时显式失败

- **WHEN** overlay 需要的 source revision/detail 被删除、越权或 hash 校验失败
- **THEN** 普通历史仍可读取已提交 canonical item 和安全 provenance，但 exact replay/依赖该 overlay 的新 assembly 返回明确的 source-mismatch 或 detail-unavailable，不静默使用当前 source

#### Scenario: 续聊准备按可见应用位置核验

- **WHEN** 固定当前前缀和本次选用的基准、正文规模，在同 Thread 增加无关的历史应用和分支，再准备普通来源更新
- **THEN** 基准定点读取和新来源校验不随无关历史线性增长。真实 Fork 普通预检以完整 HTTP 响应、打开目标以正确 Composer 可操作、后继首次续聊以捕获真实 Provider dispatch 为终点，适用既有交互预算并单列上游模型等待
