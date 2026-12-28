## MODIFIED Requirements

### Requirement: 用户可从已提交的工具参数或结果创建分支

Thread Transcript SHALL 为已提交的 `tool_call` 参数区域和已提交的 `tool_result` 结果区域分别提供 Fork 操作。动作使用该区域的 canonical Item、其实际展示 view 和精确来源 Thread，默认 `inclusive`。来源 Turn 或工具仍在运行时，已提交且属于有效上下文的工具 Item SHALL 可用。流式草稿、未完成的参数及展示专用事件不能充当锚点。若用户选择明确合并显示的一组同类成员的整组动作，来源 owner SHALL 按该组在同一 view 的有效上下文顺序取最后一个成员。共享 assistant 消息不改变单个工具区域的选点。

来源 owner SHALL 在原预检和捕获边界识别冻结前缀内缺少匹配终态结果的完整调用。资格限于用户显式工具 Item Fork、按「Transcript 空白处快捷 Fork 选择最近合法 Item」解析到工具 Item 的操作，以及子分支对已冻结关系的继承。调用身份 MUST 可按来源 owner、ModelCall 和工具调用身份唯一解析。配对复用项目已有的载体归并规则，作用域为实际截点内的已选成员。经过原身份验证的同一真实调用或结果的 stream 与 checkpoint 载体可归并。截点外载体不能替换或屏蔽截点内记录。若前缀内没有匹配结果，截点外结果和尚未提交结果均按本次快照缺失处理。归并后仍重复、歧义、身份或顺序冲突、孤立结果、参数不完整及必要正文缺失 MUST 明确拒绝。受保护消息组无法合法投影所选成员时 MUST 返回明确错误。快捷和高级入口均在合法时保留精确选点。

目标 SHALL 通过现有 Fork 创建链路冻结前缀、锚点和缺失结果关系，随原创建记录及捕获证明恢复。目标创建完成后等待新输入。继承工具在目标历史中可显示「分支截点尚无结果」，不能显示为目标正在执行的工具。随后原线程新增结果不改变冻结关系，原 Job、工具 attempt 和运行句柄仍由原线程持有并结算。所有后续目标请求均可使用仍然可见的冻结关系，按「工具 Item Fork 的缺失结果在请求投影中闭合」处理。后续合法视图变更保留所选继承调用的冻结关系，隐藏或压缩掉该调用时停止投影其回执。新产生的普通调用仍执行各操作原有配对校验。

工具 Item 预检和创建后的 Workbench 打开 SHALL 遵守现有交互延迟预算。预检计时至完整选点响应，打开计时至正确目标 Thread 的 Composer 可输入，源工具等待和外部 Provider 等待分别记录。

#### Scenario: 展示领先于可用锚点

- **WHEN** 工具卡已显示参数但尚无已提交的调用锚点，随后仅调用锚点提交，结果仍在后台排队
- **THEN** 先不提供该区域的可执行 Fork 操作。原调用锚点提交后参数区域可分支，结果区域待自己的锚点提交后才可用。原菜单和已冻结分支不因结果迟到改变选点，缺失回执不能冒充执行中断或真实结果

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

### Requirement: Fork 支持三种独立模式

系统 SHALL 将上下文范围、目标创建意图和资源继承选项作为三个独立维度，所有入口共用一次 fork 操作：

1. `view_prefix_fork`：默认只提交稳定 item anchor，由来源 owner 在精确来源 Thread 的所有分支/view 中定位最新包含该 item 且将其选入有效上下文的 view；也可显式指定 view。定位后冻结截至该 item/content-part anchor 的有效前缀，支持 `inclusive|before`；不是从物理 JSONL 开始或最近边界机械截取。
2. `last_completed_turn_fork`：沿精确 source thread 的 active lineage 自动选择最近已完成的任务 Turn 的安全结尾。没有任务 Turn 时的已完成内部来源与空来源行为按下文保留。取得安全截止点后消费同一个 `view_prefix_fork` 内核，不保留第二套复制实现。
3. `full_rollout_copy`：对选定 source thread 的已提交 rollout、SQLite 历史索引/checkpoint/view/branch 及声明的历史正文文件建立独立磁盘快照；不是整个 Session 或 Workspace 的无差别复制。

公开输入、DTO、工具、前端、测试和文档 MUST 将原历史前缀范围名 `history_prefix_fork` 统一替换为 `view_prefix_fork`，不保留旧名 alias、双模式或旧 remap 链。target 必须是新建且为空的 thread namespace；默认在来源所属 Session 内创建 subthread，也允许指定新 Session 的 main thread。来源与目标可以位于不同工作区或 Gateway，寻址与授权遵守本 spec 后续要求，不直接打开远端 SQLite 或使用 send/read/wait grant。

安全默认范围模式的统一名称 SHALL 为 `last_completed_turn_fork`，替换原模式名 `context_fork`；此重命名只调整范围模式及其消费者，不改变本 requirement 已有的 completed internal 来源和空来源行为，也不机械重命名独立的 Session kind、创建 purpose 或来源 lineage。公开 schema、工具、API、DTO/生成类型、界面、持久化模式及其测试 SHALL 同批迁齐，不保留新旧模式 alias 或双读；历史验收记录中的旧名只代表当时事实，不能作为新名称合同已实施的证据。

复制的历史 item/message/Turn/tool-call/execution/model-call/assembly/detail 等 local ID、历史时间、原有的内容 hash 和已封存请求 hash MUST 保留，普通 Item 和普通请求不补算 hash。全局引用 MUST 由当前资源所属 Gateway/Workspace、`(session_id,thread_id)` 及 local ID 联合解析，不以裸 local ID 跨 owner 查找。target 创建自己的 Session/thread ID、资源根、创建时间及 copy-origin 归属 metadata；历史正文中的原 owner 和 URI 是原执行事实，不为迁移重新生成或字符串替换。当前存储归属与历史执行 scope MUST 分离，并通过冻结的来源 namespace 绑定在目标本地解析、核验；该绑定不是授权读取源会话的重定向。MUST NOT 为每个历史实体重新分配身份、累积逐项 identity mapping 或重算历史业务 hash。

完整快照保留 JSONL、历史工具输出正文、声明的 detail/附件正文文件和历史请求快照原字节。来源为引用型 Thread 时，`full_rollout_copy` SHALL 将该 Thread 已提交的历史范围及其冻结引用内的正文物化为独立制品。前缀模式使用较窄的精确选集和必要依赖，同样在制作独立副本时物化其中的引用。源端按各冻结归属读取，目标按自身布局登记 locator，保留实际成员、历史原身份、字节与封存摘要。祖先未登记的视图、后缀和运行控制态不得进入制品。工作区 managed attachment 目录与其原件版本不纳入 thread 目录重复复制，附件及其它引用资源消费「Fork 引用资源必须按统一目标处理合同复用或迁移」。新 branch/view 和后续新输入的身份由 target owner 正常创建。

plan registry MUST 只保存真实创建的 plan 注册，保留原 initial/draft/sealed manifest、revision 及实际存在的 creation hash、seal input hash 和 seal hash，不生成空 draft/creation hash 的目标伪注册，不为复制重算历史摘要。目标本地冻结 namespace binding MUST 只授权历史 reader 校验原执行 scope；create/revise/seal 等写入仍校验当前数据库 owner，后继新请求由目标 owner 正常创建。旧历史 remap 专属的 registration-origin、provenance/source-manifest 分支及其写入器 MUST 随旧链物理下线，不迁移旧开发数据；这不删除资源 owner 按统一资源合同执行的真实附件导入。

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

fork SHALL 如实保留复制范围内历史 checkpoint 的 channel、pending_sends 和 pending_writes 作为冻结历史事实，按「pending writes 可恢复」保留任务路径、槽位、顺序、serializer、BLOB 及其校验信息。消息引用信封保留原写入指纹及所需正文绑定，不把完整消息重新塞回 BLOB。`full_rollout_copy` 保留完整快照内的历史 checkpoint；`view_prefix_fork` 及其 `last_completed_turn_fork` 入口只保留正文依赖在所选成员及必需 backing 中闭合的历史 checkpoint，不为保留引用已排除正文的 checkpoint 扩大前缀或展开摘要的 provenance。未保留的来源 checkpoint ID 仍可作为 copy-origin 审计事实，不得宣称其原快照在目标可查询。

历史 pending state 与目标当前执行 head MUST 分离；目标读取历史时不恢复源任务，当前续聊不 dispatch 旧 pending tools。前缀目标的新 head 必须在准备目标历史的同一事务中、收敛要保留的来源 checkpoint 前，由唯一 checkpoint owner 从精确 seed 原样继承需要的非 messages channel 值、版本和序列化事实，messages 绑定目标有效 selection，排除明确属于源执行的临时控制 channel，并以新的 checkpoint identity 保存空活动 pending state。新 head 不是原 seed 的历史副本，不改写原 checkpoint 字节；安装与恢复共用同一内核。目标首次执行创建新的 execution/checkpoint，不以清空或改写保留的历史记录实现隔离。

#### Scenario: 历史 pending state 不启动旧任务

- **WHEN** 复制范围内正文依赖闭合的 source checkpoint 包含 pending sends/writes，target 读取该历史并开始新聊天
- **THEN** 历史pending字节、顺序与hash保持可核验，目标当前运行状态不领取或发送这些旧任务，新执行只消费目标新准入

#### Scenario: 前缀排除 seed 的旧正文

- **WHEN** 精确 seed 的 messages 或 pending 引用了前缀排除的正文，但其非消息 channel 是目标后继所需状态
- **THEN** 先从完整 seed 构造独立新 head，再限定目标可读取的原历史 checkpoint 为正文依赖闭合的集合；新 head 保留所需非消息值和版本、只消费目标 selection 且没有旧活动 pending，不为保住原 seed 展开全部历史正文

### Requirement: Fork 必须提前解析正文引用并区分来源审计

`view_prefix_fork` SHALL 在发布前沿 typed 正文引用确定必要依赖，固定引用的历史 owner、local ID、物理序号或原版本定位、长度及该业务要求的 revision/hash。普通 Item 不补算正文 hash。复制型目标读取依赖并形成独立可读的本地正文集合。同 Session 引用型目标核验依赖的原提交及保留事实，由原 owner 读取选中正文时校验其字节，发布时不为引用重读整个前缀。依赖可以位于所选 view 可见前缀之外，其存在不增加可见成员或模型输入。顺序仍由选中 view 的 membership/selection 决定。base/delta、multipart、tool protocol 与所选 assembly 所需 detail 按各 owner 合同核验。缺失、版本漂移或越权明确失败。

引用遍历 MUST 去重、防环并按索引、有界批次和固定缓冲执行，不把所有引用正文同时保存在内存。摘要的 provenance、纯 lineage/audit 只保存事实，不无限展开被摘要替代的历史；正文中的普通 URI 字符串不当作 typed 依赖，不扫描替换。附件或其它资源引用消费统一目标处理入口，不因此隐式激活技能、恢复 Goal 或访问源会话。

#### Scenario: view 外正文依赖可在目标本地解析

- **WHEN** 选中 item 引用同 view 外的正文，且该正文又有必要 typed 引用
- **THEN** 发布前解析并保留所需依赖，复制型目标只物化一次重复依赖，引用型目标共用冻结依赖；源 view 清理后目标仍可读，依赖不自动成为额外可见消息

#### Scenario: 摘要的正文依赖与被覆盖历史分开处理

- **WHEN** 所选摘要引用最终派生输出，输出不在可见前缀中，来源另有被覆盖原文和中间摘要
- **THEN** 沿明确的有序正文引用保留最终输出，按冻结包装还原。引用型分支先确认保留关系，复制型分支在目标本地解析，继续 Fork 仍按原历史身份和当前归属绑定读取。不因复制输出新增可见消息、原文坐标或任务。只有审计关系的被覆盖历史不随之展开

#### Scenario: 摘要来源不复活完整旧上下文

- **WHEN** 摘要 S 只以 provenance 指向大量已压缩 item
- **THEN** target 继承 S 和选中成员，不读取或加入所有被摘要历史；缺失的必需正文引用与可保留的审计来源有不同结果

### Requirement: Fork 引用资源必须按统一目标处理合同复用或迁移

从引用型子 Thread 制作独立副本时，Fork SHALL 按冻结选集处理继承附件，由附件 owner 按独立目标的实际生命周期登记必要保活。

#### Scenario: 冷分支中的继承附件随独立副本保留

- **WHEN** 同工作区的引用型子 Thread 仍只读共享前缀，用户从它创建独立 Session 副本并删除来源 Session
- **THEN** 目标按照自己的资源处理回执用原附件引用读取正文，附件保活不依赖来源 Session 或其 Thread 的运行目录
