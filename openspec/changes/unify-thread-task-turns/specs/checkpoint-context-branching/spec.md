## MODIFIED Requirements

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
2. `last_completed_turn_fork`：沿精确 source thread 的 active lineage 自动选择最近已完成的任务 Turn 的安全结尾；没有任务 Turn 时的已完成内部来源与空来源行为按下文保留。取得安全截止点后消费同一个 `view_prefix_fork` 内核，不保留第二套复制实现。
3. `full_rollout_copy`：对选定 source thread 的已提交 rollout、SQLite 历史索引/checkpoint/view/branch 及声明的历史正文文件建立独立磁盘快照；不是整个 Session 或 Workspace 的无差别复制。

公开输入、DTO、工具、前端、测试和文档 MUST 将原历史前缀范围名 `history_prefix_fork` 统一替换为 `view_prefix_fork`，不保留旧名 alias、双模式或旧 remap 链。target 必须是新建且为空的 thread namespace；默认在来源所属 Session 内创建 subthread，也允许指定新 Session 的 main thread。来源与目标可以位于不同工作区或 Gateway，寻址与授权遵守本 spec 后续要求，不直接打开远端 SQLite 或使用 send/read/wait grant。

安全默认范围模式的统一名称 SHALL 为 `last_completed_turn_fork`，替换原模式名 `context_fork`；此重命名只调整范围模式及其消费者，不改变本 requirement 已有的 completed internal 来源和空来源行为，也不机械重命名独立的 Session kind、创建 purpose 或来源 lineage。公开 schema、工具、API、DTO/生成类型、界面、持久化模式及其测试 SHALL 同批迁齐，不保留新旧模式 alias 或双读；历史验收记录中的旧名只代表当时事实，不能作为新名称合同已实施的证据。

复制的历史 item/message/Turn/tool-call/execution/model-call/assembly/detail 等 local ID、历史时间、内容 hash 和已封存请求 hash MUST 保留。全局引用 MUST 由当前资源所属 Gateway/Workspace、`(session_id,thread_id)` 及 local ID 联合解析，不以裸 local ID 跨 owner 查找。target 创建自己的 Session/thread ID、资源根、创建时间及 copy-origin 归属 metadata；历史正文中的原 owner 和 URI 是原执行事实，不为迁移重新生成或字符串替换。当前存储归属与历史执行 scope MUST 分离，并通过冻结的来源 namespace 绑定在目标本地解析、核验；该绑定不是授权读取源会话的重定向。MUST NOT 为每个历史实体重新分配身份、累积逐项 identity mapping 或重算历史业务 hash。

完整快照保留 JSONL、历史工具输出正文、声明的 detail/附件正文文件和历史请求快照原字节；工作区 managed attachment 目录与其原件版本不纳入 thread 目录重复复制，附件及其它引用资源消费 requirement「Fork 引用资源必须按统一目标处理合同复用或迁移」。view 前缀按索引选择和必要正文依赖复制原记录；目标文件布局改变时只由目标索引记录真实 offset，不修改正文、local ID 或 hash。新 branch/view 和后续新输入的身份由 target owner 正常创建。

plan registry MUST 只保存真实创建的 plan 注册，保留原 initial/draft/sealed manifest、revision、creation hash、seal input hash 和 seal hash，不生成空 draft/creation hash 的目标伪注册，不为复制重算历史摘要。目标本地冻结 namespace binding MUST 只授权历史 reader 校验原执行 scope；create/revise/seal 等写入仍校验当前数据库 owner，后继新请求由目标 owner 正常创建。旧历史 remap 专属的 registration-origin、provenance/source-manifest 分支及其写入器 MUST 随旧链物理下线，不迁移旧开发数据；这不删除资源 owner 按统一资源合同执行的真实附件导入。

源 Job、领取锁、连接、执行准入、未完成工具执行和自动续跑状态 MUST NOT 恢复为 target 活跃状态。复制范围通过轻量快照归属 metadata 标记为不可恢复的历史执行；不得把原历史状态批量改写为 cancelled、改写 final item 或伪造目标执行事实。对 imported history 的 `resume_turn|dispatch_replay` MUST 返回 `turn_not_resumable`；明确的 `replay_as_new_turn` 或新用户输入才创建新 target Turn/root/acceptance/execution，并记录来源。Goal、调试方案、终端和浏览器等额外资源默认不继承，且不因模式名为 full 而自动恢复。

默认 `last_completed_turn_fork` MUST 只沿显式 source thread 的 active lineage 选最近已完成且边界仍属于有效视图的任务 Turn。已完成并具有最终回复的 Turn 以最终 Item 为边界；`completed_empty` 以已提交的任务根 Item 为边界。两者均核验原 checkpoint 的正文依赖及工具协议闭合。没有任务 Turn 时可使用该 thread 已完成且与 checkpoint/view 精确绑定的 internal execution/admission。空 rollout 可创建空 target。缺少真实来源、required 正文或可恢复状态时明确失败，不回退 main、sibling 或全局最新 checkpoint。选中 item 必须已提交且目标前缀满足 tool protocol closure；source 后续有执行或追加时，不得混入冻结前缀，也不得取消 source 来伪造成功。

已注册且仍 active 的全新 Session/thread 尚未物化 rollout 时，显式选择 fork 来源且未携带历史 view/item selector 的入口 SHALL 在同一来源生命周期保护及唯一 rollout 写锁下初始化真实空 rollout，再冻结其 view/revision。普通历史浏览 MUST 保持只读；携带历史 selector 时不得用新空 view 替代原来源，既有目录损坏或历史文件被删除时也不得自动重建。空来源没有 item anchor，UI 的默认 `view_prefix_fork` 不可提交；用户可显式选择 `full_rollout_copy` 创建 idle 空分支，`last_completed_turn_fork` 继续使用既定空上下文合同，不伪造 Turn、execution 或消息。

#### Scenario: view 前缀保留摘要及边界前仍有效成员

- **WHEN** 冻结的 view 为 `[摘要 S, 保留 C, 新增 D, 新增 E]`，用户 inclusive 锚定 D
- **THEN** target 的可见上下文为该 view 中的 S、C、D，顺序保持，E 不进入；C 不因物理上位于压缩边界前而丢失，必要正文依赖另行解析

#### Scenario: 默认有效上下文与显式锚点共用内核

- **WHEN** `last_completed_turn_fork` 在显式 source thread 解析出最近完成的安全锚点，或 UI 直接提供同一 view/revision/item
- **THEN** 两入口取得相同有效前缀及依赖，使用同一 capture、资源检查、staging 和发布合同，不另建 context 专属复制器

#### Scenario: 初始任务没有回复也保留真实根

- **WHEN** source child 的 seed Turn 已正常结算为 `completed_empty`，任务根仍属于有效视图且原 checkpoint 可复制
- **THEN** fork 以该根冻结前缀，保留原 Turn、准入及执行事实；目标保持空闲

#### Scenario: 全新空会话显式选择完整复制

- **WHEN** 用户打开尚无 rollout 的全新会话，从会话入口选择 fork 来源并显式切换为完整复制
- **THEN** 普通打开及历史读取不创建 rollout，来源选择冻结真实初始化的空 view/revision；目标发布为空闲分支，首次聊天仅创建目标的新 Turn，main 历史保持为空

#### Scenario: 缺失历史不被空来源初始化掩盖

- **WHEN** fork 来源请求携带无法解析的历史 view/revision，或已物化来源的目录、索引或锁文件缺失
- **THEN** 明确拒绝，不初始化替代历史、不创建目标，也不返回伪造的空来源

#### Scenario: 未提交或协议不完整的锚点拒绝创建

- **WHEN** 点击 item 尚未提交、修订不可读取，或截止点切开 tool-call/result group
- **THEN** fork 明确失败且无可见 target；可以返回安全锚点 metadata，但不自动移动点击位置、不加入后续 item 或合成结果

#### Scenario: 完整快照不重写历史执行

- **WHEN** source 包含正在运行或中断的 execution，用户选择 `full_rollout_copy`
- **THEN** target 保留冻结时的历史正文、ID、状态和 hash，当前目标执行状态为空；旧执行只读不可 resume，新输入创建目标的新执行，source 继续原运行

#### Scenario: 新输入与重跑产生新目标事实

- **WHEN** fork 发布后用户发送消息或明确执行 `replay_as_new_turn`
- **THEN** target 新建 Turn/root/acceptance/execution 和自己的当前请求，不复用历史准入 key，不恢复旧 Job，不重算旧 plan/request hash

### Requirement: 用户操作使用 Turn anchor，compaction 使用语义 Item anchor

系统 SHALL 继续允许用户可见的 rewind、replay 以及从历史 Turn 发起的上下文操作使用稳定的 `turn_id` 和 `inclusive`/`before` 语义；backend resolver MUST 通过 `RolloutCheckpointSaver` 读取已提交的 active-lineage source view，并解析到 `TurnRecord.root_input_item_id` 对应的 canonical item 起点。业务层和 projector 不得直接扫描 RolloutStorage、AppendWriter 或内部 context reader。内部 compaction、fork 和恢复流程可以直接使用细粒度 durable item anchor；interrupt 首先使用当前 stream 的内存 cursor/ItemDraft，只有需要跨重启恢复或审计时才保存对应的 item reference。request-only context reference 与 pending runtime notice 不属于 view，不能直接作为 durable operation anchor。Turn 入口由后端解析精确 view；消息 fork 入口固定点击 item，支持显式绑定其展示 view，后端按「Fork item 定位与前缀捕获保持一致」冻结真实来源，不要求调用方预知整体 revision，不传真实 offset 或物理 message 序号。全分支 item-only fork 定位与此处 Turn 的 active-lineage resolver 是不同的选择语义，不能借本项放宽 rewind/replay/compaction。

任何将被继续执行或编译为 Provider request 的目标 view MUST 在 tool protocol 上闭合。若解析后的 item anchor 位于 assistant tool-call group 与任一匹配 terminal tool result 之间，resolver MUST 返回 `tool-protocol-boundary-conflict`，保持原 view 且不得创建新 view、branch、checkpoint 或 prefix epoch；响应可以提供不含内容正文的前后最近安全 anchor，但不得自动移动用户选择、合成 result 或按物理序号猜测边界。read-only history 可以保留 partial/incomplete group 用于审计，但不得把它标记为可执行。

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

- **WHEN** rewind、replay、compaction 或 fork 将一个 assistant tool-call group 与其任一匹配 terminal tool result 分隔到 active view 边界两侧
- **THEN** 系统返回 `tool-protocol-boundary-conflict`，不改变原 view、不创建目标，并返回可选择的安全 anchor metadata；只有只读历史可以展示该 partial group，执行投影不得消费它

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

Turn anchor 对用户输入根和非用户任务根使用同一解析及工具闭合校验。只有可编辑的真实用户输入可走编辑后重发。重新执行自动化、委派或回报处理由对应业务 owner 重新接受并核验资格、来源及副作用；历史读取和 Fork 上下文不触发外部动作。

#### Scenario: 从 Goal Turn 发起历史操作
- **WHEN** 用户定位或 Fork 一个 Goal 推进的 Turn，随后尝试使用普通用户消息编辑入口
- **THEN** 读取和 Fork 指向同一个真实根，编辑入口拒绝该任务根，不重新运行原 Goal 或外部操作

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

### Requirement: Checkpoint 区分 canonical view 与 request-only assembly

checkpoint SHALL 将可恢复的 canonical context view、LangChain message projection 和某次请求的 `ContextAssemblySnapshot` 分开引用。checkpoint 可以记录当次请求应用过的 request-only prompt contribution 或独立 `ToolSetRef` 的 assembly reference、版本和 hash，但不得把合并后的 system/developer wire message、ToolSetSnapshot 或 tool definition 当作 canonical history 写回 view，也不得用当前 middleware 配置伪造旧 assembly。

checkpoint 在 restore/replay 时必须把已选 ToolSetRef manifest identity（snapshot id、source revision、length、hash token、schema/policy version 和绑定 policy）作为 `context-plan-hash:v2` 的一部分逐字段校验；工具 schema/config 或 policy 变化只能得到新的 plan/hash，不能从当前 registry 静默重建旧工具集合。`ContextContribution.contribution_kind=tool_set` 非法，旧值只能进入 legacy quarantine，不能成为 checkpoint 中的 Provider tool definition。

#### Scenario: checkpoint 恢复动态 system context

- **WHEN** 某次执行使用了 skill 说明或 workspace/environment prompt，但这些内容没有被提升为 canonical item
- **THEN** checkpoint 恢复 canonical view 时不新增历史 message；如需重放原请求，系统通过保存的 assembly/request-only reference 判断是否可以精确重建或明确报告 source mismatch

#### Scenario: checkpoint 恢复持久化系统通知

- **WHEN** 中断提醒或 compaction notice 已通过 append intent 成为 canonical system notice
- **THEN** checkpoint 的 view 可以引用该 canonical `runtime_notice` item；若它位于首个任务输入之后，当次请求只能按plan ordinal投影为独立user wire item，并与canonical identity保持可追踪但不互相替代，不得提升为中途system
