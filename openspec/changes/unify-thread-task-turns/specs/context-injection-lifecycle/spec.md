## MODIFIED Requirements

### Requirement: 生产上下文来源必须完整登记并由正确 owner 接管

系统 SHALL 维护可验证的生产上下文来源迁移闭包，并为每类来源明确唯一 domain owner以及进入统一 ContextStore mutation owner的 intent。Agent 基础说明、运行时身份/路径、条件化团队规则、Todo/Filesystem/Skill catalog/AGENTS/压缩工具说明属于 instruction/file source（原文另有「显式启用的 memory」一项，已随 remove-agent-memory 整体移除，不再属于迁移闭包）；Goal、委派与分支结果、内部跨Session消息、团队动态事实、终端完成、模型重试控制和 checkpoint/runtime reminder属于 runtime event source。真实用户输入与附件、assistant/reasoning/tool协议事实通过 canonical append进入 owner；ToolSet通过 switch/hard-rebase进入 owner；compaction summary由 compaction owner产生。它们不得仅因参与同一模型请求而改造成 CSM source。生产请求不得包含来源闭包之外、没有 provenance的 system/user控制内容；模型工具不得把内部消息伪造为可信用户ingress。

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

### Requirement: 可重排队列按首次领取冻结消费上下文

对话任务 acceptance SHALL 先冻结稳定身份及正文；调度队列的首次领取 SHALL 在同一 rollout 写事务分配消费顺序、发布该任务 Turn 的活动上下文位置并冻结 runtime notice 消费选集。重排不修改准入提交，恢复同一 claim 不重新选取 notice。上下文因果边界 SHALL 排除尚未领取或后领取执行的输入和私有结果，包含已先执行的用户消息。未领取持久任务提示不提前消费。未执行就撤回的消息仍有可读的取消历史，但不因历史展示而被当作已领取执行。

#### Scenario: 后接受消息先领取

- **WHEN** B 后于 A 接受，但用户将 B 排在 A 前且 B 首先领取
- **THEN** B 的 sealed request 不含未领取 A；之后 A 的 request 使用 B、A 的实际消费顺序，原 acceptance 身份、封存历史与已消费 notice 不被改写

首次领取冻结的待消费通知与 acceptance 冻结的「已处理通知排除集合」分别校验。重试沿用各自已冻结事实。

#### Scenario: 已接受的自动任务在队列等待
- **WHEN** 前一轮仍在生成，独立自动任务的根已提交
- **THEN** 当前请求选集不包含排队根；新任务领取及封存后才消费它允许的待处理通知，不改变旧封存请求

### Requirement: 资源上下文激活边界必须可配置且确定

系统 SHALL只支持`turn`和`model_call`两种resource context activation boundary，默认值 MUST为`turn`，并允许按resource kind覆盖。queued execution取得active execution slot时 MUST取得一个`ResourceActivationPolicySnapshot`及有序`ExecutionResourceSnapshot`；policy snapshot保存revision/hash及完整规范化`activation_policy={default_boundary, overrides}`，包括尚未选中resource kind的override；恢复校验同一policy hash/revision，不从bindings反推或读取当前配置，按唯一冻结合同在当前 execution及同用户Turn的retry/resume内不可变，配置热更新只影响后续首次取得冻结事实的新用户Turn或独立internal execution。`ExecutionResourceSnapshot`固定全部turn-bound binding；若存在model-call-bound kind，每次tool protocol收敛后的安全model-call preparation MUST建立引用parent execution snapshot的`ModelCallResourceSnapshot`，逐字节复用turn-bound binding并只重新冻结model-call-bound binding。已经sealed或in-flight的call始终不可变。

真实 execution、可空 Turn、parent与默认冻结复用只引用 `add-itemized-rollout-context` 的「Context plan 必须绑定精确资源激活快照和安全来源」合同。配置名 `turn` 也适用于无 Turn 的 internal execution：以其真实 active execution为冻结边界，禁止创建或借用用户 Turn。该唯一合同约束各来源的任务 Turn 的 retry/resume 与 internal 恢复，本 change 不维护第二份身份模型。

effective boundary MUST记录在每个resource binding中；系统不得以一个assembly级`boundary=turn|model_call`单值表示可能混合的资源。`skill_load` MUST使用产生该tool invocation的Execution/ModelCall snapshot解析Skill名称、entry与revision，不得在工具真正执行时改用更新的catalog snapshot。

ResourceActivationCoordinator MUST只通过唯一Saver/ContextStore port提交typed snapshot；SQLite/JSONL/detail持久化、assembly binding、hash和恢复由itemized rollout owner实现。CSM、资源观察流水线或MCP适配不得建立第二snapshot writer/catalog。

两种边界都只能读取ResourceRegistry已经发布的内存snapshot/revision，不得在model request路径执行stat、read、目录枚举、网络fetch或`rg`扫描。若required resource仍处于dirty/gap/reconciling/unavailable状态，系统 MUST等待有界reconcile或明确阻断dispatch，不能旁路Registry。系统不得提供`immediate`、TTL、request-count或注入次数型activation；config runtime reload policy与context resource activation boundary必须是两个独立配置维度。

该配置 MUST位于Workspace配置域的`context.resource_activation.default_boundary`和`context.resource_activation.overrides`，按既有Workspace配置层级递归合并并对最终结果执行schema校验。默认配置 MUST显式提供`default_boundary="turn"`；override key只能是已登记resource kind，value只能是`turn|model_call`，未列kind继承默认值。开发模板、schema和配置诊断 MUST与默认结构一致；系统不得为不存在的旧字段增加alias、deprecated兼容分支或第二套内部模型。

#### Scenario: 默认Turn内保持资源一致

- **WHEN** Turn取得active slot并冻结revision A，随后文件监视发布revision B且该Turn继续第二次model call
- **THEN** 默认`turn`配置下第二次call仍使用A，B只在下一个Turn生效，两个call都不重新读盘

#### Scenario: model_call边界应用已发布变化

- **WHEN** tracked Skill配置为`model_call`，第一次call后Registry已经完成A到B的reconcile，且tool协议已经收敛
- **THEN** 下一次model-call preparation冻结B并按CSM/stable-prefix合同追加delta；正在执行或已sealed的第一次call不变化，preparation不读取源文件

#### Scenario: 同一 assembly 混合两种边界

- **WHEN** 最终policy配置`agent_spec=turn`且`tracked_skill_activation=model_call`，同一Turn执行第二次model call
- **THEN** 新ModelCallResourceSnapshot引用parent execution snapshot，逐字节复用agent spec binding并只更新tracked Skill binding；每个binding分别标记effective boundary，assembly不得用单值boundary覆盖二者

#### Scenario: activation policy 热更新不改变当前 Turn

- **WHEN** 当前Turn冻结的policy为`tracked_skill_activation=turn`，其tool-loop期间配置热更新为`model_call`
- **THEN** 当前Turn所有call继续按原policy复用Turn binding；新policy revision只由下一个取得active slot的Turn冻结，不重组当前assembly、不改变stable prefix

#### Scenario: skill_load 使用发起工具调用的快照

- **WHEN** 模型在catalog revision C1下发出`skill_load(name)`，工具执行前Registry发布同名Skill revision C2
- **THEN** 工具仍按发起该tool call的ResourceActivationSnapshot解析C1及其exact resource revision；C2只能按后续activation boundary生效，不得造成模型所见名称与实际加载来源漂移

#### Scenario: queued Turn按active slot时刻取快照

- **WHEN** 一个Turn已accept但尚在thread FIFO排队，资源在其取得active slot前发布新revision
- **THEN** 该Turn首次snapshot使用取得active slot时的最新required revision，而不是acceptance时刻或前一Turn的revision

#### Scenario: required资源尚未完成reconcile

- **WHEN** activation boundary到达时required resource处于gap、dirty或unavailable且有界reconcile未成功
- **THEN** 系统返回明确resource readiness错误并保持旧assembly/context前缀不变，不使用过期默认值或执行请求期直接读取

#### Scenario: Workspace覆盖单个资源类别

- **WHEN** 最终合并的Workspace配置把`tracked_skill_activation`设为`model_call`而其它kind未覆盖
- **THEN** 只有tracked Skill在每次安全model call重新冻结snapshot，其它资源继续继承默认`turn`；未知kind、未知boundary或错误类型使配置加载明确失败

### Requirement: Root system 与 post-user source role 必须按位置确定

每个source owner SHALL用typed `root_placement=root_eligible|tail_only`声明根指令资格，CSM不得从路径、文本或`extensions`推断。每个合法prefix epoch的最顶层root context SHALL至多投影为一个`wire_role=system` source item。首次assembly及实际compaction、rewind、Provider ToolSet hard rebase或fork目标首次assembly时，compiler MAY把仍在active view且被owner声明`root_eligible`的受信来源当前完整状态按确定顺序合并成该新root；`tail_only`来源，包括默认外部MCP工具指引，只能作为user-role数据。除此之外，第一个实际进入模型选集的任务输入之后任何 source完整内容、delta或恢复 SHALL作为独立逻辑item追加，按本spec的来源消息分组合同投影为`wire_role=user`消息，不得改写、合并或前插旧前缀。新epoch物化必须记录base/delta lineage并避免重复选择，旧canonical item和sealed assembly保持字节不变。wire role不能改变canonical source identity、scope或Turn归属；多个逻辑source item允许共享一条新wire消息，不改变其独立生命周期。

#### Scenario: 首次组装 root context

- **WHEN** Session/branch 在第一个任务输入前组装基础说明、初始 AGENTS 和 Skill metadata
- **THEN** 系统将这些初始贡献编译为一个最顶层 system wire item，并封存其 source provenance

#### Scenario: 用户消息后加载完整 Skill

- **WHEN** 模型在真实用户消息之后调用 `skill_load` 并读取完整 Skill activation
- **THEN** activation 作为新的 ambient source item追加到上下文尾部并投影为 user role，不前插或合并进 root system item

#### Scenario: rewind 或 compaction 完整恢复

- **WHEN** tracked source 在 rewind 后需要恢复当前完整 revision，或在 compaction 后物化为完整 revision
- **THEN** 只在实际新epoch重建时将`root_eligible`有效完整状态合并到新root；`tail_only`完整恢复仍是user-role来源item，消息按来源分组合同聚合或独立发送，旧base/delta只保留lineage且不重复投影；若无实际重建，全部恢复只能尾部追加user-role来源

#### Scenario: Provider 原生工具 role

- **WHEN** Provider 协议要求 tool call 或 tool result 使用其原生 role/item type
- **THEN** 系统保留该协议 role；post-user user-role 规则仅约束 CSM source item

#### Scenario: ToolSet hard rebase 重编译条件化 root

- **WHEN** ToolSet变化使一个仅在特定工具 policy下启用的初始 instruction source改变 included状态
- **THEN** assembly compiler只在新的 `toolset_changed` epoch按owner的`root_placement`重编译最顶层root system item；`tail_only`和真实用户/工具协议事实仍保留其原有顺序与role，旧sealed assembly不变

### Requirement: CSM 来源消息默认聚合但保留逐来源投影配置

系统 SHALL 在seal之前按确定性顺序，将同一model-call preparation中可连续追加的CSM来源批次默认聚合为一条`user`消息；任务根、用户 steer 输入、assistant/tool 协议事实或其它既定因果边界之间的来源不得跨界聚合。Workspace上下文配置 MUST允许切换为逐来源独立`user`消息，两种方式共用相同来源块、item选择、生命周期与提交链路，只改变新消息分组。配置 MUST遵循现有Workspace覆盖和最终schema校验规则，未知取值明确报错；新增配置归入功能域及子系统，不另造并行配置入口。

逻辑item SHALL继续作为管理、选择和封存追踪单位。聚合消息 MUST保留各item的引用、顺序、来源绑定、revision和封存时追踪状态，允许同一消息同时含tracked和snapshot来源，不能形成一份消息级tracking状态。分组结果 MUST随assembly封存；配置切换只作用于后续尚未封存批次，不得重新合并、拆分或格式化旧消息。Provider adapter MUST只消费已封存分组，重试和历史恢复复用原结果。

配置键 SHALL为`context.source_messages.grouping`，仅接受`aggregate`与`separate`，默认为`aggregate`。新封存的Provider frame SHALL以非空有序`item_refs`保存全部成员，并使用seal binding格式版本4；只有已封装的user来源frame允许多成员，canonical及system frame保持单引用。历史版本1、2、3的单引用格式 MUST仅由同一codec读取并按原版本精确重编码，运行态统一使用有序引用。此编码调整不改变SQLite schema版本；历史frame bytes、request hash及owner身份不变。

#### Scenario: 多来源与混合追踪状态默认聚合

- **WHEN** 同一安全追加批次包含tracked来源A的增量和snapshot来源B的完整激活
- **THEN** 模型收到一条含两个独立来源块的user消息；每个逻辑item仍可单独选择、审计和关联提交，A与B各自的追踪状态不因共享消息而变化

#### Scenario: 显式选择逐来源消息

- **WHEN** Workspace将来源消息分组配置为逐来源独立消息
- **THEN** 同一批次的A与B分别投影为user消息，来源顺序、封装、版本语义及生命周期与聚合模式一致，不能额外生成来源revision或prefix epoch

#### Scenario: 切换配置与重试不改写历史

- **WHEN** 聚合批次已seal，之后切换为逐来源消息并重试旧assembly或准备新批次
- **THEN** 旧assembly与父前缀逐字节不变，重试沿用旧分组；仅新批次采用新配置，adapter不得自行重新分组

#### Scenario: 聚合不跨协议事实或已封存边界

- **WHEN** 两个来源批次之间存在任务输入、用户 steer、tool 协议事实或先前已seal的来源消息
- **THEN** 各批次分别在其合法位置投影；全部tool result仍先于工具执行期间产生的来源，不跨边界凑成一条消息
