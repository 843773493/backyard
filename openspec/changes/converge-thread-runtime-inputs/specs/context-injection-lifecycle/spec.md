## MODIFIED Requirements

### Requirement: 已提交上下文前缀必须保持字节级稳定

系统 SHALL 把 Provider profile 下按 plan ordinal 排序并序列化的 wire context item frames 作为稳定前缀边界。在同一 prefix epoch 内，新 sealed assembly 必须完整保留选定的合格父 assembly 的冻结 context bytes，并且只能在其后追加新 item；不得修改旧 item 的 role、正文、content block、空白、编码、顺序或序列化。同一 epoch还必须绑定完全相同的 Provider projection profile、ToolSetRef和影响 root/tool visibility的 policy hash。首次组装、实际发生的上下文压缩重建、rewind重建和 ToolSet hard rebase可以建立重建前缀的新 epoch；此外，模型路由明确选择不同 Provider profile（包括真实失败后的 fallback）且没有实际compaction时，MUST 以 `provider_changed` 建立仅重投影的 epoch，复用上一 sealed assembly 的正文、角色、来源身份及顺序，不重新观察来源、编译 root、刷新 view 或伪造 ToolSet change。

从完整请求已退役的旧切点继续执行时，按 `itemized-rollout-context` 的保留规则使用仍可验证的历史重建新请求。

跨执行续写的合格前驱 MUST 屏蔽仅属于已结束执行且无已派发依据的请求内控制帧；不得仅因 seal 较新而选其完整内容为父前缀。原 seal 和精确重放不变；原前驱 owner 只复用仍合格的连续前缀，再 append 合法新尾部，不为确定未派发的帧建立清理 epoch。派发未知沿原恢复合同，不把失败、终态或 seal 单独当作已派发证明，也不因此重发原请求。跨 Provider 重投影只消费同一合格范围。

实际模型选择后的容量准备 MUST 先区分重投影与正文替换。纯provider_changed保留上述冻结内容合同；若较小窗口必须改变active history，系统 SHALL 显式经原compaction owner应用适用候选或完成阻断生成，登记compaction原因并生成新view／plan／assembly和request hash。两类原因可由原epoch owner在同seal记录，但不得以provider_changed名义偷偷替换正文或重新观察来源。候选ready本身不改变view、epoch或已封存请求。

#### Scenario: 普通 source 更新只追加后缀

- **WHEN** 已提交 assembly 后 AGENTS、Skill、团队状态或其它 runtime source 发生变化
- **THEN** 下一 assembly 的已提交 context bytes 以旧 assembly 的完整 context bytes 为前缀，并只在尾部追加新的不可变 source item

#### Scenario: 普通 canonical item 只追加后缀

- **WHEN** 真实用户消息、assistant/reasoning、tool call或配对 tool result在当前 ToolSet与 active view下提交
- **THEN** owner保持当前 prefix epoch，并按 canonical ordinal只在父 assembly尾部追加对应不可变 item frames

#### Scenario: 重复 dispatch 复用同一字节

- **WHEN** 同一 sealed assembly 因 Provider transport 或进程恢复而重试
- **THEN** 系统复用已封存的 item 顺序和 Provider serialization，不重新投影、合并或格式化上下文

#### Scenario: 回退保留目标检查点的有效请求前缀

- **WHEN** 回退开启新 prefix epoch，且目标检查点引用的封存 assembly 与本次请求使用相同 Provider profile 和 ToolSet 兼容键
- **THEN** 系统沿目标 assembly 的发送顺序复用仍有效的连续前缀，从第一条不再有效的帧开始重建。仍在回退边界内且来源版本、正文、角色、追踪和替换关系均相同的帧保持原字节与消息分组，包括由已冻结资源派生的 MCP 指引。等价的完整 root 保留原封装，内部 epoch 原因不触发 `activate` 到 `restore` 的改写。已移除或确实变化的来源仍按原生命周期规则处理，旧 assembly 保持不可变。

#### Scenario: 采用压缩摘要时保持未变的 system

- **WHEN** 采用摘要后重建前缀，新 system 的来源协议、完整来源顺序、身份、版本、正文、追踪和替换关系均与前驱一致
- **THEN** 新 epoch SHALL 沿用前驱 system 的模型可见封装字节，不因 `activate`／`restore` 重编码；新 epoch 和来源 provenance 仍如实封存，不修改旧 assembly。来源有实际变化时仍编译当前有效 system。

#### Scenario: 稳定前缀校验失败

- **WHEN** 新 assembly 的父前缀长度、hash 或逐字节内容与已提交父 assembly 不一致
- **THEN** 系统阻止 Provider dispatch 并返回明确的 stable-prefix violation，不以 cache miss 或重新组装静默继续

#### Scenario: 已组装 thread 切换 Provider profile

- **WHEN**SessionThread已有sealed assembly，用户或控制面把desired model/provider projection profile改为不同值，但既没有本次实际模型路由的明确选择，也没有实际compaction、rewind或有效ToolSet hard rebase
- **THEN**owner保持原applied profile和assembly，返回`provider-profile-change-requires-rebuild`且不dispatch；不得静默继续使用旧模型、绕过路由授权创建epoch或用no-op ToolSet变化伪造rebase

#### Scenario: 跨 Provider fallback 保留冻结上下文

- **WHEN** 实际路由选中的 Provider 在请求或流迭代阶段失败，随后选择不同协议或 profile 的候选，且本次不需要实际compaction
- **THEN** owner 在同一封存事务发布 `provider_changed` epoch 和新 profile 请求，旧 assembly 保持不可变；root 正文及 provenance、已有 canonical/source frame 的正文、角色和顺序完整保留，只转换投影并按原合同追加新 item。失败和成功请求均保留各自可重建的 request hash；工具循环后再次选择候选以及进程重启恢复仍能读取全部历史，不因上次失败的 profile 锁死

#### Scenario: 合法边界应用 pending Provider profile

- **WHEN**desired profile已变化，随后实际compaction、rewind或有效ToolSet hard rebase建立合法新epoch
- **THEN**owner把新profile、对应projection bytes和首个新epochassembly原子applied并保存旧/新profile provenance；initial assembly则可直接采用当时desired profile

#### Scenario: 合法重建边界

- **WHEN** 首次组装、实际上下文压缩、rewind 重建 active view或 ToolSet hard rebase发生
- **THEN** 系统创建新的 prefix epoch并记录 `initial`、`compaction`、`rewind`或 `toolset_changed`原因；新 epoch内的后续请求重新遵守字节级稳定约束

#### Scenario: ToolSet 变化不得沿用旧 epoch

- **WHEN** 下一次模型请求的 ToolSetRef或工具 policy hash不同于当前 applied binding
- **THEN** 系统不得在旧 prefix epoch继续 seal或只追加工具切换文本，必须先执行 ToolSet hard rebase

#### Scenario: 小窗口fallback需要真实压缩

- **WHEN** 实际fallback模型的容量不足以容纳旧冻结输入，而可用候选能够适配
- **THEN** 原owner先显式应用compaction并按新预算封存该候选模型请求，保留compaction与provider_changed真实原因；旧失败请求和assembly保持不变，新正文拥有新的请求身份

#### Scenario: 仅后台候选完成

- **WHEN** 当前请求仍在运行，后台摘要候选ready
- **THEN** 不替换当前请求正文、不推进source applied revision或prefix epoch，只在下一合法请求准备边界按真实预算决定应用

### Requirement: 生产上下文来源必须完整登记并由正确 owner 接管

系统 SHALL 维护可验证的生产上下文来源迁移闭包，并为每类来源明确唯一 domain owner以及进入统一 ContextStore mutation owner的 intent。Agent 基础说明、运行时身份/路径、条件化团队规则、Todo/Filesystem/Skill catalog/AGENTS/压缩工具说明属于 instruction/file source；Goal、委派与分支结果、内部跨Session消息、团队动态事实、终端完成、模型重试控制和 checkpoint/runtime reminder属于 runtime event source。真实用户输入与附件、assistant/reasoning/tool协议事实通过 canonical append进入 owner；ToolSet通过 switch/hard-rebase进入 owner；compaction summary由 compaction owner产生。运行时事件是否成为 CSM 来源由下述交付语义决定：仅背景发布沿 source 生命周期，对话任务根及输出通过 canonical append，独立派生不改主 CSM。其它 canonical 输入输出也不得仅因参与同一模型请求而改造成 CSM source。生产请求不得包含来源闭包之外、没有 provenance的 system/user控制内容；模型工具不得把内部消息伪造为可信用户ingress。

自动化的仅发布事件／状态和执行控制产生的打断提醒 MUST 复用现有 ContextStore 来源 writer 和 `ApplySourceLifecycleDecision` 合同，不建立第二套正文或索引写入。仅发布由原自动化入口核对目标 Thread 和来源版本，不绑定 execution；打断提醒由原控制 owner 核对被打断的 execution 和事件身份，保留需与控制事实原子提交的既有事务边界。写入本身不创建 Job／Turn，不启动模型；两类来源的归属与生效条件不得因复用 writer 而合并。

当前执行的模型重试提示 MUST 在登记时绑定其原执行和适用的请求范围，不使用供下一次接续消费的作用域。只有该范围内的合法重试才可新选入提示。已派发提示在精确重放与同 epoch 原字节续写中保持冻结；新执行不得把它登记为新来源、重复选入、显示为新的注入，或专门为移除它发起重建。未派发提示不因原执行终态、冷恢复或 membership 可读而获得跨执行资格。此规则不更改打断或总超时提醒的接续语义。

普通派生（包括自动化模型判断）SHALL 以首次冻结的来源范围为准，同时限定可继承的上下文来源及其生效位置。缓存字节复用和重新投影均不得继承范围之外才生效的来源、父执行的请求控制资格，或把范围内增量移到其因果前置 Item 之前。仅精确匹配且有资格的连续前缀可复用；没有可复用 wire 前缀时沿原派生投影，不扩大冻结范围。自动化判断的默认范围允许经原 owner 证实的空闭合正文前缀：沿同一派生准备冻结判断 Thread 的初始来源和工具定义，不生成占位 Item，不把显式无效边界、读取故障或未闭合事实当作空输入。

#### Scenario: 首次组装全部初始 instruction source

- **WHEN** Session 第一次组装模型上下文，并且一个或多个条件化 instruction source 当前启用
- **THEN** 系统把每个启用来源的 identity、revision、hash、included reason 和顺序登记到同一 sealed plan，再只在该首次边界将它们编译为唯一 root system item

#### Scenario: 内部事件触发新的模型执行

- **WHEN** Goal、委派、回报、跨 Session 通信或资源事件需要提交输入
- **THEN** 原 owner 提交明确的独立任务、继续原任务、通知或派生工作。独立任务进入目标 Turn acceptance，原任务继续沿已登记的等待关系交付，通知按原 ambient/pending 合同。来源 identity、幂等和可见资格由原 owner 发布，wire role 不决定归属

#### Scenario: 生成 Session 的 seed prompt 明确声明语义

- **WHEN** 软件为新生成的 Session构造初始 prompt
- **THEN** producer 声明冻结 seed 的来源和是否启动首项独立任务；有任务的 seed 作为目标首轮输入，背景说明仍由原上下文入口提供，真实用户身份沿原接收事实保留

#### Scenario: 压缩派生请求与主上下文分离

- **WHEN** 系统为 compaction 创建派生摘要请求并将摘要结果带回主上下文
- **THEN** 派生请求拥有自己的sealed assembly和root/control items，摘要结果由compaction owner保存为canonical compaction summary并登记pending prefix transition；CSM只在下一次model-call preparation中物化需要恢复的source，并与首个新epoch assembly原子seal，不重复登记摘要正文

#### Scenario: ToolSet 与工具协议事实保持独立

- **WHEN** tool policy改变模型可见工具，或 middleware产生工具参数错误、超时、确认/拒绝等配对结果
- **THEN** 可见工具定义只通过 ToolSet switch和 hard rebase进入 sealed plan，tool call/result通过 canonical append按 Provider协议和 domain owner持久化；两者共用 ContextStore transaction但均不作为 CSM source或按文本去重

#### Scenario: 出现未登记的请求控制内容

- **WHEN** dispatch 前发现最终模型请求相对 sealed source/ToolSet selection多出或替换了未登记的 system/user控制内容
- **THEN** 系统报告具体 producer/source差异并阻止 dispatch，不通过请求期 prompt差分、合并 system message或 synthetic fallback补造 provenance

#### Scenario: 同源状态更新且未请求执行

- **WHEN** 业务只发布一个事件或同一状态来源新 revision，没有请求接收 Thread 执行
- **THEN** 使用原上下文发布 owner，不创建 Turn 或 Job，不提前进入已封存请求。后续允许的首次实际使用按原 source 合同投影；普通再发消息不按“已用过”将来源从封存前缀中挖掉

#### Scenario: 原执行重试提示未派发便结束

- **WHEN** 模型响应触发请求内重试，携带提示的请求已经 seal，但在派发前确定取消或失败，然后开启下一 Turn
- **THEN** 后继计划、实际模型输入和来源投影不补发该提示，即使它出现在最近的 seal；原登记、失败记录及旧 seal 不改写，且不新建清理 epoch。对照同执行正常重试可选入；已实际派发的提示只随合格原前缀复用，不产生第二次选入或新标记

#### Scenario: 复用父 seal 不扩大派生范围

- **WHEN** 派生显式冻结在较早的 Item，父 seal 已在该切点之后实际应用了新来源版本或事件
- **THEN** 实际派生请求不包含后继 Item 或该晚到来源；截止前合法来源的相对位置不变，符合条件的 root／工具定义及连续前缀仍可复用

### Requirement: 可重排队列按首次领取冻结消费上下文

对话任务 acceptance SHALL 先冻结稳定身份及正文；调度队列的首次领取 SHALL 在同一 rollout 写事务分配消费顺序、发布该任务 Turn 的活动上下文位置。重排不修改准入提交，恢复同一 claim 沿用已提交的消费顺序。有持久队列的执行以现有 `dispatch_order` 排除尚未领取或后领取执行的输入和输出，继承已生效历史；准入 cursor 只校验自身接纳身份，不能把实际先执行的历史挡在外面。未领取持久任务提示不提前消费。未执行就撤回的消息仍有可读的取消历史，但不因历史展示而被当作已领取执行。

对新请求，既有上下文选集 owner SHALL 一次确定未封存尾部的可见范围与因果顺序，并将同一个有序选集用于 Provider 封存及后续生效边界投影。已符合当前执行 fence 且首次随新任务根实际使用的打断提醒，MUST 位于旧执行可保留的闭合工具结果／终止事实之后、该新根之前；不得插到调用及其结果之间。若提醒随实际前序执行在 B 首次领取前已提交并收敛，MUST NOT 仅因 B 的 acceptance 早于提醒而排除它；仍需核对来源可见性及前序执行归属，此规则不扩大其它来源的 fence。选集 MUST NOT 按物理写入顺序确定该位置，不得把查询到的所有提醒无条件拼到普通消息之后，组装器也不得按 `runtime_notice` 重排此选集。同一来源上报仍依原 event／state 或请求作用域规则，不被一律移到根前。

工具闭合预检与封存校验 MUST 使用实际拟派发选集的有序协议投影，包含本次实际应用的 steer；不得将其降为集合后由 SQLite membership 重排，也不得通过独立补入提示或 steer 制造安全边界。Provider 编译沿原合同解析选定引用并投影冻结前缀及新尾部，MUST NOT 另选来源或改变选集中成员的相对顺序。活动执行的 checkpoint 恢复补入原 channel 确需的根或工具成员时，SHALL 按同一生效选集对这些成员定序；精确读取既有冻结 checkpoint 不重排或补齐，且不要求该 channel 包含 Provider 专用帧。

有兼容合格前驱且不发生真实重建时，同 epoch 续写 SHALL 直接引用封存前缀，依索引选读新增尾部、适用的待生效来源和本次必要的边界依赖。固定新尾部与依赖时，选集、闭合预检和前驱资格查询 MUST NOT 随既有前缀或无关历史线性增长；不得为这些操作枚举整个 view、逐条回读旧 JSONL 或重编旧前缀。同一请求校验和封存复用已确定的结果，保留必要的冻结引用、权限和完整性检查。确需物化输出、重投影或完整审计时读实际所选范围；读取或发送已编码的完整 Provider 请求不属于选集查询预算。

#### Scenario: 后接受消息先领取

- **WHEN** B 后于 A 接受，但用户将 B 排在 A 前且 B 首先领取
- **THEN** B 的 sealed request 不含未领取 A；之后 A 的 request 使用 B、A 的实际消费顺序，原 acceptance 身份和已封存历史不被改写

真正有待发布的来源与执行控制提示沿其现有 owner 判断生效点；首次领取 MUST NOT 冻结清理已处理来源的集合，也不得用普通续写触发旧通知消费重建。

#### Scenario: 打断后的下一次请求保持同一因果顺序

- **WHEN** 旧执行 A 已打断，A 的有效工具组已按原合同结算，续发输入 B 首次封存时符合选入该提醒的条件
- **THEN** 本次选集及模型请求按“旧执行有效收尾 → 提醒 → B”排列，B 的接受时间或 JSONL 落盘顺序不改变这三个边界。若 B 已封存才提交提醒，则旧请求保持逐字节不变；提醒按原权限与因果条件等待后续实际选用边界，不追加到 B 的封存请求

#### Scenario: 承接请求封存但在发送前终止

- **WHEN** B 封存时选入了 A 的跨轮打断提醒，但 B 在首次发送前确定终止，后续 C 成为同一有效 lineage 的合法接续
- **THEN** B 的原 seal 保持只读且不生成已派发标记；该提醒不因 B 的领取或封存失去资格，按原来源与可见性条件在 C 的实际接续位置使用一次，不重复登记提醒或改写 B

#### Scenario: 并行工具组关闭后才使用补充或接续输入

- **WHEN** 模型发起一组工具调用，结果分开提交，期间登记了 steer 或待生效接续提醒
- **THEN** 未闭合时不为新输入发起模型请求；闭合后仅按控制语义合格的输入参加选集并位于完整工具组之后。恢复、封存及实际请求中的共用协议成员保持同一有序关系，结果身份不按完成先后重新配对，已冻结 checkpoint 不变

#### Scenario: 已接受的自动任务在队列等待
- **WHEN** 前一轮仍在生成，独立自动任务的根已提交
- **THEN** 当前请求选集不包含排队根；新任务领取及封存后才选入该任务根，以及原来源规则允许的待处理通知，不改变旧封存请求
