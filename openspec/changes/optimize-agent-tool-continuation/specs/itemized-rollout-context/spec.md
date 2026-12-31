## ADDED Requirements

### Requirement: Thread 默认不等待用户审批

普通 Thread 的直接工具、扩展工具、MCP 和插件调用 SHALL 在原权限内执行或返回明确结果。用户输入、排队、引导、Goal、持久任务、委派和通道触发均遵循同一规则。默认策略 MUST NOT 指定人工确认工具、按工具名或来源强制审批、等待用户操作客户端或自动代批。仅用户显式配置且原执行支持的 LangChain 人工确认可暂停工具组。不能交互的执行命中该策略时 MUST 在产生副作用前明确拒绝。用户主动的暂停、打断以及独立业务授权保持有效。

#### Scenario: 无人值守时同批工具继续
- **WHEN** 默认配置下一次响应同时包含已获准的调用、权限不足的调用和需要用户登录或选择目标的调用，无人操作窗口
- **THEN** 获准操作只执行一次，其余操作零副作用且分别返回拒绝或需要本人处理的原因与可用入口。每个结果匹配原调用，下一次模型请求收到整组结果，不出现审批等待、客户端交互等待或轮询
- **AND** 用户稍后操作或另一窗口上线不能再次完成原调用，也不能把未完成的动作报告为成功

#### Scenario: 只在显式启用时保留已有人工确认
- **WHEN** 分别用发行默认、开发启动、空确认列表和用户显式指定某个工具的策略调用相同工具
- **THEN** 前三种不产生审批请求、面板或待决定检查点。最后一种仅按原 LangChain 策略处理选中调用，拒绝时零执行，批准后仍复核权限、目标、时效与暂停状态。未选择的工具不获得额外权限

#### Scenario: 重启时遇到旧审批和部分已执行的工具组
- **WHEN** 旧执行留下未批准的调用、已提交结果和可能已执行但回执丢失的调用，重启后策略已不同，旧窗口随后提交决定
- **THEN** 先按原执行、检查点及调用身份核对。可证未派发的旧强制等待按未执行收口，已提交结果复用，可能已派发的只查原操作，证据不足明确未知。迟到决定不生效，零自动重放，无悬空等待阻止合法新输入。历史和 Fork 不继承执行许可

### Requirement: 工具续跑复用同一冻结版本的有效输入

系统 SHALL 在同一已验证读取范围内复用不可变内容和已有校验结果。工具组在内存闭合后，未变化且可证明仍适用的前缀可直接沿用，仅重新处理变化范围及其依赖。不得为普通续跑反复扫描未选历史、读取同一版本正文或重算相同内容的摘要。协议要求的完整发送、当前输入预算、模型能力、权限、来源和归属校验 MUST 保留。

#### Scenario: 仅追加工具结果

- **WHEN** 相邻两次请求的历史前缀、来源、模型及工具策略仍有效，新增内容只有本轮工具调用和对应结果
- **THEN** 下一请求使用自身的请求身份，携带正确的完整选集、工具定义、参数和有序结果。与从相同冻结事实独立构造的预期输入一致，重启后可从已提交业务边界重新准备
- **AND** 对同一已验证版本的重复读取不随调用层数或批内工具数放大，Checkpoint 与封存不各自重新物化一遍未变历史

#### Scenario: 前缀变化或权限撤销

- **WHEN** 工具执行期间发生用户引导、历史分支切换、压缩采用、资源更新、模型或可见工具集变化，或原授权被撤销
- **THEN** 在各自原有生效边界核对本次资格，只沿用能够证明仍有效的内容。已发调用仍绑定原工具与执行身份，撤权按原规则拒绝，迟到结果不得串入另一执行
- **AND** 无法复用时从本次合法来源重新准备。活动调用缺失必要证据或其输入损坏时拒绝该操作；普通历史按局部缺失规则处理，不以当前同名来源替换旧封存，不以旧预算通过新请求

#### Scenario: 提交中断、恢复与释放

- **WHEN** 在工具副作用已产生但结果未结清、结果已提交但请求未封存、请求已封存但发送结果未知等窗口中断后恢复
- **THEN** 沿原执行、调用和请求身份核对，提交过的结果只采用一次，结果未知保留原对账语义，禁止为重建临时状态盲目重做副作用或重发请求
- **AND** 调用结束、取消、切换或失败后释放临时对象、快照及句柄。历史和 Fork 仍按原归属验证，精确重试须有可验证的原输入

### Requirement: 模型回退按实际选中目标增量投影

系统 SHALL 从当前执行唯一的合法视图按需生成协议消息。仅为实际选中的目标准备，最多保留当前与最近一个不同转换范围的不可变前缀。两者共用明确的有限字节预算，超限优先释放闲置项，单份超限时允许不缓存。缓存 MUST NOT 持久化、成为历史或授权依据、保存 SDK 可变对象及凭据，或使失败尝试成为已采用输入。现有 Chat 和 Responses 路径 MUST 经 LiteLLM 公开调用提交完整的实际请求，禁止为命中缓存绕过 SDK、补写远端存储参数、上传附件或擅自截掉前缀。

#### Scenario: 普通 Turn 之间独占移交已提交前缀

- **WHEN** 前一执行正常退出，最后一份普通采用已确认接收、完成并结清写入，同一 Thread 在相同 Saver 上开始新 Turn
- **THEN** 仅在重新核验原存储、直接前驱、已选顺序、分支、来源和工具闭合后，允许新执行独占接续冻结前缀。按本次准入和目标重新核验权限与参数，不移交请求身份、待写尾部、在途编码或工具执行状态
- **AND** 待领取前缀按 Saver 合计最多 64 MiB。取消、超限、改写、压缩、Fork、重启或失去证明时从当前合法历史恢复，已释放的执行不能再发布编码。稳定不规则选段不随每次追加重写，重开每份未退役采用均须还原相同的成员与顺序

#### Scenario: 连续工具调用后回退并切回

- **WHEN** 在容量充足且依赖不变的同一执行内，A 投影至 100 后追加至 104，首次选用 B，B 续跑至 108 后切回 A。A、B 协议不同，C 始终未选中
- **THEN** A 的普通追加只转换 101–104，B 首次从其合法选集构造。B 使用期间 A 不跟随转换，切回时 A 仅补 105–108，C 的转换及调用次数为零。涉及相邻组合时只允许回看受影响的组并核实起点
- **AND** 接收端逐次核对完整内容与独立冷构造一致，工具组有序且无重漏。每次继续核对本次授权、输入容量、工具及参数。仅外层参数变化须真实送达，不能触发无关历史重投影

#### Scenario: 目标能力变化及 SDK 修改输入

- **WHEN** 在视觉与纯文本、允许与禁止同源密文回放的目标间切换，SDK 原地改写请求中的嵌套项，或尝试失败后再次准备
- **THEN** 各目标仅收到自身允许的表示，原始图片、推理项、工具定义和先前投影保持不变。受影响项按依赖更新，不从另一协议的降级结果反推原文。原生调用与结果仍配对，仅准备或命中缓存不推进来源位置，失败尝试按真实派发及采用证据结算
- **AND** 更换有效工具集、压缩、历史回退、撤权或热重载时按原生效边界复核。前驱无法证明则从合法视图重建，权限不足时拒绝。Fork 和重启不继承活动投影或远端连续请求身份，精确重放仍使用原证据

#### Scenario: 备用目标被淘汰

- **WHEN** 第三个不同目标被实际选中、连续大图导致累计持有超限、单份超限，或运行被取消、失败或无有效后继前缀
- **THEN** 按预算和生命周期释放投影，包含其独占或因其延长寿命的图像与正文引用。切回已淘汰目标的首次重建不丢输入、不重复工具副作用。缓存为空时结果与命中时相同，清理不释放业务仍需的证据

### Requirement: 稳定协议前缀与完整增量组成同一个请求

系统 SHALL 对已验证支持独立追加的目标，以同一 Thread 经核验的直接前驱链上、同一目标已采用且有有效编码块连续覆盖的历史为第一段，以切点之后的完整新增内容为第二段。命中时仅转换和编码第二段及本次必要的外层字段。每次物理发送 MUST 交付与独立全量构造一致的完整请求。系统 MUST NOT 为增量复用开启系统消息提前、改变提示内容、增加上游调用或另建持久化缓存。

#### Scenario: 两个并行工具先后返回图片

- **WHEN** 已确认的模型输出同时调用 A、B，A 先返回图片，期间收到其他观察事件，B 随后返回图片
- **THEN** A 单独完成不推进协议前缀。原工具边界确认整组闭合后才转换本组，按声明顺序配对。视觉 Chat 在两个结果之后统一交付带调用来源的图片，视觉 Responses 在各自的 `function_call_output` 中保留图片。两种路径均不得将媒体消息插入两条结果之间
- **AND** 下次稳定续跑对本组的再次转换与编码次数均为零。只追加用户消息或合法来源更新时也不固定回看上一组

#### Scenario: 多轮追加与模型切回

- **WHEN** 连续请求包含相邻用户消息、转义文字、同源推理、工具组和 CSM 更新，期间切换目标并切回，或只修改外层参数
- **THEN** 按各目标已采用的位置补齐完整增量，保留原始顺序和各目标允许的表示。首条指令只出现应有的次数。对空增量、单条和多条分别核实数组边界、参数合并、请求长度及实收字节
- **AND** 两个目标的投影与编码块合计受既有 16 MiB 上限约束。淘汰、取消、执行结束、重启和 Fork 按原投影生命周期处理。准备被替换、发送失败或响应迟到不能冒充采用或污染后续请求

#### Scenario: 首次编码与业务进度领先编码进度

- **WHEN** 首次完整请求已编码至业务位置 100，随后业务投影采用至 104，生成新增字节时发生异常，下一合法请求沿同一前驱续至 108
- **THEN** 首次编码同时取得元素块和边界，无完整正文回读或重复编码。无法取得边界时只发送完整请求，不登记命中。104 的失败不留下部分块或推进编码位置
- **AND** 旧块仍有效时补齐 101–108，含一对多映射也不重不漏。前驱失效则完整构造。只有当前已采用范围和有效尝试匹配时才一起发布块与位置。编码发布不证明网络发送、上游接受或模型响应被采用

#### Scenario: 仅有增量时最终客户端无法拼接

- **WHEN** 已按增量进入 SDK，最终客户端才发现待合并的扩展参数、特殊请求头、类型不适用或前缀不可用
- **THEN** 禁止将现有增量直接交还默认编码器发送。只有确认尚未发送且可保持原尝试的回调和计量语义，才允许在原尝试内以完整冻结输入重新准备一次。测试接收端只能收到一次与全量构造逐字节一致的完整请求，不能保证时显式失败且收到零次
- **AND** 注入实际编码错误时收到零次并报告原错误。模拟接收后断连时按原结果未知合同处理，不因拼接或发布状态另发一次

#### Scenario: 共享客户端上的尝试交错

- **WHEN** 两个执行复用同一 HTTP 客户端，使用相同模型、相同历史长度和不同正文。在编码与发送之间交错执行，其中一个取消后重试，旧尝试迟到
- **THEN** 各次发送的前缀、增量、参数及回调均对应自身冻结输入。不得在共享客户端或全局变量上存放当前尝试的可变拼接状态。取消只释放本次占用，旧尝试不能覆盖新位置，结清后无残留请求引用

#### Scenario: 目标无法独立转换增量

- **WHEN** 旧元素会被跨界合并或重排，模型要求特殊指令布局，扩展参数尚待合并，LiteLLM 或底层 SDK 升级后对应适配行为未通过等价性验证、转换依赖未知，或回调、计量、重试只能从完整输入取得必要信息
- **THEN** 在派发前选择原完整路径，按原授权、预算及重放条件核实全部输入。不得用截短的历史做校验、统计或错误恢复。请求被拒绝、编码出错或发送结果未知时沿原合同处理，不因缓存失效额外重发
- **AND** 历史改写、压缩、撤权、工具或配置变化后先核对当前资格和前驱。无法证明前缀适用时不复用其字节，撤权不得通过冷建绕过

### Requirement: 最终 JSON 编码保留 SDK 请求语义

系统 SHALL 仅在已验证的 Provider 客户端边界对最终确定的普通 JSON 请求使用 `pydantic_core.to_json()`。仍经原 LiteLLM 和 SDK 发出请求，保持认证、代理、参数合并、请求头、超时、取消、流式解析、计量和错误分类。每次物理发送中稳定的已编码元素直接复用，其余内容各编码一次，不得修改全局 SDK 行为或为加速另外发送请求。编码资格不改变来源、派发和重放资格。

#### Scenario: 支持的请求交付同一正文

- **WHEN** 已验证的 Chat 或 Responses 请求包含中文、代码、转义参数、工具结果或内联图片，且最终值满足编码条件
- **THEN** 原 SDK 以正确的媒体类型和字节长度发送。测试接收端取得与原编码一致的请求字节，流式参数和显式覆盖不丢失。重试只沿原策略进行，取消或结束后释放请求缓冲

#### Scenario: 不满足快速编码条件

- **WHEN** 有待合并的扩展字段、特殊类型、未证实兼容的数值，或请求已签名、已编码、采用 multipart 或须精确重放
- **THEN** 仅在持有完整输入时沿用原 SDK 处理或原已冻结字节。若只持有增量则执行上述拼接失败规则。不能改变指数表示、遗漏扩展字段、用默认值替代或重复编码。原先拒绝的非有限浮点数仍须在发出前失败，即使嵌套在工具 schema 或扩展字段内也不得写出 `NaN`、`Infinity`、`-Infinity` 或将其转为 `null`
- **AND** 实际编码失败按原错误路径显式报告，不能捕获后换编码器盲发，也不能把发送结果未知当成未发送

### Requirement: 热重载按配置生效范围更新活动循环

系统 SHALL 由原配置服务按注册的生效范围选择不可变快照。新发布版本只使实际依赖变化的准备失效。执行冻结值、即时读取值和资源激活各按原边界取得一致输入。候选构建、设置保存、配置事件到达均不能单独证明生效。禁止在模型或工具循环中重新加载配置文件、反序列化整份配置、重算整份配置摘要或另建监听器。编辑、发布、缺失恢复和真实工具请求读取指定配置的工作单独核算。

#### Scenario: 同一执行内同时修改模型、上下文和展示配置

- **WHEN** A 正在调用工具，工作区成功发布新的模型参数、窗口、自动压缩策略、CSM 分组、历史页大小及日志限额，随后 A 在同一 Job 内继续、暂停再继续，最后新 Job B 启动
- **THEN** A 保持原模型、协议、网络、能力、窗口和 Job 级压缩策略，已接受派生任务保持原计划。B 按其已选方案和显式覆盖整体解析新值。默认 Agent 的变更只影响随后创建的会话。新建请求与原请求精确重试分别按各自绑定处理
- **AND** CSM 分组仅对发布后新冻结的来源批次生效，沿用原前缀、已采用帧和精确重试的旧分组。历史读取和诊断留存按各自当前策略处理，不改变模型前缀或已提交的业务事实

#### Scenario: 无关变更与有效建图依赖变化

- **WHEN** 已驻留 Thread 依次经历只改历史加载条数、只改日志保留、相同有效配置重复保存，再变更所选 Provider 的真实参数、代理、凭据或工具声明
- **THEN** 前三者不得单独导致该 Thread 卸载、Agent 重新编译、浏览器资源释放、MCP 重连、CSM 重注入或前缀换代。后者按实际依赖和生效边界更新，不复用失效凭据、旧闭包或旧能力，不因名称未变跳过核验
- **AND** 无关工作区和其他 Gateway 的同名 Agent 不受影响。不能仅凭全局 revision 改变就判整图失效，也不能删除原模型计划的版本、网络、凭据、恢复或身份校验来达成复用

#### Scenario: 候选竞争和控制重试

- **WHEN** 文件监听或设置提交触发候选，出现待重启混合字段、校验失败、应用中断、重复事件或旧候选晚于新发布完成，同时用户修改停止策略并重试同一打断
- **THEN** 只读取已正式发布且仍可使用的配置及相符资源。待重启候选不部分应用，旧回调不能覆盖新代。原服务确已停止或发布中断时沿原应用记录报告实际不可用范围，不能宣称旧资源仍可用。发布通知遗漏时在下一合法读取核对原 owner
- **AND** 同一控制沿首次有效决定核对绑定、队列、Goal 与资源处理，不按后来的策略丢弃待发输入或扩大关闭范围。新的独立操作按当前生效策略受理，继续和工具派发仍核当前授权。冻结控制决定不保留整份配置或秘密

### Requirement: 来源按当前视图的实际采用次序推进

系统 SHALL 按执行、视图和逻辑来源区分最新观察、内存已采用和持久已提交的位置。普通请求从活动视图取得上次采用的有效基准。来源 owner 提供冻结版本和正文，CSM 只计算本次净变化。与选择、前驱及作用域一致的应用才可按序公开，后台提交不得重新采用或倒退基准。只读预览、拒绝、未采用即被替换的准备及独立派生调用均不得推进主对话基准。

#### Scenario: 多次采用领先于持久提交

- **WHEN** 磁盘上是 A，暂停写入，依次实际采用 B 和 C，随后才收到 B 的提交回执，并再次准备 C
- **THEN** 仅追加 A→B、B→C 各一次。迟到回执不回退已采用的 C。若 B 仅被观察或在采用前被引导替换，则只追加 A→C。重复准备同一尝试复用原选择
- **AND** 分别在 A、B、C 已提交时强退，按可见的已提交基准续聊。来源已是 C 时不重复注入。不得重放未提交的差分或把临时观察当成已采用来源

#### Scenario: 完整请求退役后从压缩前切点派生

- **WHEN** 依次采用 AGENTS.md 的 A、B、C，随后实际压缩，来源变成 D。普通完整请求和诊断均已退役，从仍保留 B 的压缩前合法视图 Fork
- **THEN** 目标只继承截至切点的可见应用。目标来源为 B 时无重复块，为 D 且基准可沿用时只追加 B→D。不得引入 C 或后续摘要，不为获得来源复制完整请求、扫描所有历史或重放旧补丁链
- **AND** 同工作区、跨工作区和跨 Gateway 都核对来源语义、冻结依赖访问及当前授权。目标按其作用域解析当前来源，历史仍绑定原 owner。复制型目标在源离线后可独立继续。撤权或必需冻结证据损坏时明确拒绝依赖操作，不能改用当前文件冒充旧版本

#### Scenario: 回退与压缩只使用选定状态

- **WHEN** Rewind 隐藏后加入的来源变化，或压缩采用后旧视图写入和观察回调迟到
- **THEN** 先按冻结切点恢复选中应用、跟踪模式与可见性。只在允许的新前缀边界为 tracked 来源采用当前授权的冻结版本，snapshot 与 untracked 不自动重启追踪。旧回调不覆盖新视图，隐藏的来源不复活
- **AND** 只有原来源证据确实不可用、允许普通续聊且授权仍成立时，才提示并为新请求重建合法来源基线。正常退役完整请求本身不构成重建理由

### Requirement: 逐项采用工具声明并沿原入口执行

系统 SHALL 区分参数拼接、正式采用、实际启动和结算。原执行在协议可靠确认最终声明、校验通过且未被控制裁决排除时，按模型尝试、输出位置和调用身份一次采用。逐项确认与整次完成共用同一入口。满足调度条件时 MUST 在后续生成期间正式启动并交付结果，不等待展示、订阅、日志或可合并的图进度。不得以工具名称区分调度方式、另建预读缓存或在图节点重跑。

工具实际启动前 MUST 沿原策略核验执行与目标绑定、权限、拦截钩子、显式配置的审批、控制、预算、时限、并发与必要持久依赖。等待不得占用模型收流所需资源。下一请求 MUST 等声明来源关闭及已采用集合结清，按原序携带合法配对，遵守原派发与写入进度限制，不重新扫描已结清的历史组。

#### Scenario: 单项确认与普通响应共用入口
- **WHEN** Responses 收到合法函数项 `response.output_item.done`，或真实适配能以 Anthropic `tool_use` 的 `content_block_stop` 和累积内容确认完整身份、名称及最终参数
- **THEN** 即使末增量为空也处理一次。无逐项保证的 Chat Completions、非流式响应及丢失单项证明的适配路径须在协议正常完成且完整校验后交付。仅有占位值、JSON 闭合、下个 index、推测性 SDK 结束、截断或异常 EOF 均不得放行未确认项
- **AND** 同一完成信号或最终响应重述相同调用只核对。身份、顺序或载荷冲突显式失败，不覆盖原声明或重做已发生的操作

#### Scenario: 乱序确认和原资源依赖
- **WHEN** B 先确认，前序 A 可能排他，或 A、B 已证明可并发，模型尚在生成 C
- **THEN** 前者不得越过未决依赖，后者在容量内并行。按原资源锁串行冲突写。文件、Shell、扩展、插件及 `run_code` 子调用沿原真实身份和权限执行，不能仅凭只读提示绕过限制。不可安全重复的调用先提交原操作必要证据
- **AND** 已完成结果可在 C 生成期间展示，逆序返回、最终聚合、ToolNode 重入和重复回调不重复执行、交付或记账。组暂时无在途成员不能触发下一请求

#### Scenario: 已采用后断流或恢复
- **WHEN** 已采用调用部分完成、部分等待、部分可能已生效，随后断流、撤权、打断、强退或恢复
- **THEN** 禁止整次重试或回退重放。按原身份分别保留已知结果，核验待办及取消、失败或未知事实。未启动项不能伪称执行过，未知副作用只沿原操作对账。Fork 不复制执行权。没有已采用调用时才按原规则评估整次重试

#### Scenario: 展示阻塞与调用取消

- **WHEN** 暂停展示事件的后台发布，容量仍充足，分别返回完整只读调用、未完成参数、已被替换的响应、仍待审批的调用
- **THEN** 仅合法只读调用可以启动并交付一次结果。解除阻塞后展示按原顺序收敛。取消、拒绝、撤权与迟到结果不能触发另一执行或重复工具

#### Scenario: 引导、打断和工具批准与后台展示竞争

- **WHEN** 展示发布阻塞时，引导先于首项采用或落在两项采用之间，随后有确认、拒绝、权限撤销或 Thread 打断
- **THEN** 前者替换未采用的响应，后者仅截断未采用尾部。保留已采用的在途和等待成员，按原身份及审批、取消与终态规则闭合后才采用引导。首次采用回执与必要输入持久化后确认
- **AND** 打断在受理时选择当前执行，迟到的停止信号和工具结果不能作用于下一执行。不可重复操作的目标、参数、必要依赖或显式策略要求的审批决定未提交时不得执行。目录变化不能将原调用交给同名新目标

#### Scenario: 用量、预算与回传独立于诊断

- **WHEN** 诊断被合并或全部丢失，发生真实请求重试、Goal 耗尽预算、持久任务或委派结算，后台随后重复通知或进程重启
- **THEN** 每个可确认的真实尝试仅计量一次。下一次派发前核对当前执行已知用量及原限额策略。缺报保留未知，不借诊断估算为零或重复调用。派生任务不污染主对话前缀，终态回传按原操作身份只发生一次

#### Scenario: 历史结果和可选来源未变

- **WHEN** 大量已结清工具之后新增一组调用，流、Graph 和 Checkpoint 以不同顺序重复报告同一结果，当前无活跃 Goal、无调试变化
- **THEN** 普通增量核对只处理新增和未结清的调用。不同模型调用复用相同原始工具 ID 时仍各自配对，冲突结果明确拒绝。不得为观测重扫旧工具结果或为已知未变的可选来源读盘
- **AND** 随后新增人工调试动作、启停 Goal、触达预算或切换模型时，在原生效边界采用最新有效事实。重启及无法确认状态时向原 owner 取得依据，不能用陈旧标记跳过校验

#### Scenario: 同一派发复用不可变内容

- **WHEN** 普通请求沿同一已验证的选集和工具目录进入计划、快照、派发及上游尝试记录
- **THEN** 未变工具定义不因结构替换、比较或同次复核而重复深拷贝、展开或计算清单摘要。未采集诊断时不生成诊断专用资源副本。只复用实际选中的来源引用，每次发送前仍核验当前资格，变更、撤权和重试不可使用过期授权
- **AND** 对外可变对象和 SDK 写入不影响冻结值。独立构造、等长篡改、同名换绑与精确恢复仍通过原入口验证，不以对象地址代替跨边界完整性证据

### Requirement: 面板观察与实际工具调用分别推进

系统 SHALL 在面板隐藏、显示、分屏、重连及关闭时沿用同一业务 owner。普通工具续跑不读取无关的面板列表、画面、传输详情、任务历史或通道管理快照，不等待面板刷新、订阅确认或重连。面板操作按发起时的实际目标、授权和领域版本执行。提交后观察位置不决定业务结果，关闭观察不等同于取消工作。相同来源的双端观察共享可复用工作，独立保留各自的授权、筛选、游标和专用传输。

#### Scenario: 切换工作区与 Gateway 时仍沿原归属操作

- **WHEN** 两个工作区包含同名浏览器、任务和 MCP Server，另有指向同一远端 Gateway 的两条连接。打开多个面板后切换活动会话、面板目标及连接，旧请求在切换后完成
- **THEN** 浏览器、任务和工作区 MCP 连接按面板工作区操作，Thread 资源区仍按原会话过滤。MCP 插件服务保留 Gateway 进程与 Workspace 连接各自身份。文件传输遵循其独立筛选和固定端点，通道按所选 Gateway 管理，同一 Gateway 内切换工作区不改变账号范围
- **AND** 已提交操作沿原身份核对，不用新焦点或另一条连接接管。失去权限时停止相关交付并清除无权展示的镜像。重新订阅只恢复仍有权读取的事实，不触发执行、控制、重传或重发

#### Scenario: 浏览器画面阻塞和浏览器动作发生打断

- **WHEN** 浏览器面板和编辑器同时查看同一实例，画面接收阻塞或一端关闭，模型连续截图，随后在页面操作已派发但回执未到时打断
- **THEN** 截图沿原操作身份取得已发布资源引用，不等待画面显示。读取图片核对归属、权限和可用性，预览失败不触发重拍。切换面板目标不改投旧调用
- **AND** 打断只按原策略取消在途操作并核实结果，已派发且效果未明时保留待核实占用，不自动重做。页面和录制的存续由资源 owner 按实际保留范围及停止策略决定，关闭最后一个观察者不等同于销毁浏览器

#### Scenario: 任务面板与 Thread 控制交错

- **WHEN** 底部任务列表和 Thread 资源区同时观察同一任务，模型在没有 Goal 的长循环中运行，随后另一端创建、调整预算、暂停或清除 Goal，并让定时任务到期
- **THEN** 两端复用原任务状态，刷新不触发检查或领取。没有 Goal 的已核实结论随原 owner 变更失效。下一合法边界使用真实控制版本和已知用量，预算不足时遵守无工具收尾限制，不因后台提交落后多开一轮
- **AND** 暂停任务限制其后续调度，暂停 Thread 关闭其后续领取，打断当前执行不自动删除任务。已受理输入、待发、信箱、引导和回传沿各自身份及原控制结算。并发恢复不重复触发或回传

#### Scenario: MCP 目录稳定但连接更换

- **WHEN** 一次模型请求已获得 MCP 资格并等待响应或审批，同 schema 的新连接发布，随后分别发生允许的退役排空、禁用、断开、授权撤销及资格到期
- **THEN** 在发送前沿原 owner 为冻结目标取得有界资格。仅在原范围、期限与连接代次内复用，每项正式采用时按实际调用绑定资格，保留原目录内合法审批编辑。仍可生成后续声明时不得因首项完成而提前释放其余候选资格。声明来源关闭后释放未使用的资格，已采用成员沿原期限与结算条件释放。正常替换按原资格处理，禁止同名改投。后继请求按原激活边界选择目录，连接更换不单独重建 Provider 可见前缀
- **AND** 禁用、撤权、断开或到期阻止不再合法的新调用。按原调用配对失败，允许模型按原规则收尾。暂停和重试不延长期限。MCP 授权、插件进程、目录与客户端连接分别按事实确认，取消已投递不能证明远端已停止

#### Scenario: 文件传输与会话并发

- **WHEN** Agent 发起跨工作区文件传输，传输期间另一端打开面板、切换筛选、暂停或取消，原 Thread 同时被打断或结束
- **THEN** 原工具返回真实登记或完成回执，不等待面板读回，不把登记、分片收齐或请求下载当成最终发布。已交接传输按原操作和发送者独立结算。Thread 控制不伪造传输暂停、取消或发布成功
- **AND** 只有发送者确认停下才显示已暂停。继续和重试核对来源版本、目标和逐项权限，仅处理未发布范围。取消与目标发布竞争时先查原回执。附件须取得有效引用才随消息提交，不能因传输完成就绕过 Thread 暂停或重复发送

#### Scenario: 通道改绑与发送结果未确认

- **WHEN** 通道消息进入暂停中的 Thread，恢复后模型发送分段进展，期间聊天改绑、账号停止或 Gateway 在部分发送后断开
- **THEN** 入站事件沿原平台及 Workspace 操作去重并遵守原队列。执行按实际来源读取一次必要绑定，普通工具步不逐步刷新。每次外发在原入口核对当前授权与精确绑定，已冻结的目标不随改绑转移。普通最终回复不触发自动外发
- **AND** 发送工具在原期限内等待平台实际结果。保留已确认分段，任一已发段结果未确认则为 unknown，其余确定未发送且部分成功才为 partial。禁止自动重发。无关工作不等待通道面板刷新，通道外部等待与循环开销分列

### Requirement: 请求诊断不采集上游请求体且不阻塞执行

普通和派生模型调用的同步、异步路径 MUST NOT 为请求日志采集实际 SDK 请求体、解析后的网络输入或其副本。保留有界本地 `request`、`response` 及 `upstream.attempts` 中的安全尝试信息。「Context plan 必须绑定精确资源激活快照和安全来源」中的日志资源摘要仍使用 `upstream.attempts[].resource_refs`，新记录取消与之并列的 `upstream.attempts[].request`。此调整仅涉及发送日志，native 投影、模型实际输入和资源权限不变。禁止通过诊断旁路重建或泄露实际请求。调用计量、授权、重试和模型实收内容不依赖日志成功。

#### Scenario: 成功、失败与重试均不采集实际上游输入

- **WHEN** Chat Completions 与 Responses 分别经流式、非流式及派生入口成功、失败或重试，测试接收端能区分本地组装和实际发送内容
- **THEN** 实收请求保留显式参数与正确输入。生产诊断未读取或遍历最终请求体，尝试中没有 `request`，错误及响应回显不泄漏请求和凭据。安全的调用关联、来源、结果与用量仍可按各自权限查看
- **AND** 日志搜索、定位、导出和 Workbench 只使用实际留存内容。新日志不显示空的上游请求面板，不把本地视图称为实际发送内容。既有合法记录按原留存规则管理，不批量改写

#### Scenario: 只保留一条时合并同组积压

- **WHEN** 同一留存组额度为一条，诊断写入 A 被暂停，随后完成 B、C、D，另一 Thread 和其他用途也产生调用
- **THEN** 模型和工具继续运行至正常终态。只保留同组最新待写 D，B、C 不展开历史或工具定义、不编码、不计算日志散列，释放其引用。恢复写入后有效的 D 成为该组最新记录，其他组独立轮转
- **AND** 正常业务路径不等待诊断编码或 I/O。诊断只复用不可变输入和工具绑定，限量处理实际要展示的部分。新日志写入仅对最终文件字节计算一次定位版本，不影响读取时对原文件与搜索续点的核验

#### Scenario: 诊断超限、写入失败或 Thread 删除

- **WHEN** 启用多条留存、热降额、连续大图、写入失败或删除仍有待写记录的 Thread
- **THEN** 保持原分组、轮转顺序、字节和条数上限。单独限制包含在途引用的总积压，允许合并或丢弃未发布诊断并披露原因及数量。不得以损失业务事实腾出容量，失败记录不得覆盖合规旧记录，迟到写入不能复活已删除数据

### Requirement: 活动执行从内存尾部继续

系统 SHALL 由同一 Thread owner 将已提交前缀与本执行连续、不可变、尚在排队或写入中的增量组成一份有序视图。普通模型输出、工具结果、已采用的 CSM 版本和增量、历史索引及可合并 Checkpoint 允许后台有序批量提交。普通派发前 MUST 在内存中确定本次有效输入、来源和调用身份。容量与依赖允许时不得等待刚闭合组的写入或读回。每个已派发尝试闭合时固定该组所需的连续业务提交位置，包含来源、响应和整个并行工具组。从第三次请求起，派发第 n 次请求前 MUST 确认第 n−2 次及之前的必要位置已经提交。空组沿用前序位置，失败、重试、回退与引导换组不重置进度，未发出的准备和投机预读不占轮次。提交推进不改变当前顺序、身份和可见内容。持久历史、重启和跨进程读取只消费已提交事实。

#### Scenario: 水位等待可取消且不会卡住提交

- **WHEN** 已达派发上限、组内生产已触及每个原写入器 64 笔或 64 MiB 的含在途容量上限，或提交恰好与等待登记竞争
- **THEN** 系统主动推动对应范围提交，通过进度或容量事件唤醒，防止丢失通知。不得轮询、退避休眠、持有提交依赖或等待下次派发才能释放。组内可持续排空，单项超限仍受控分块或明确失败
- **AND** 暂停、打断、关闭和错误均唤醒相关等待。派发前重验执行、最新输入、授权及控制决定。错误保留已提交边界并阻止错误链继续，其他 Thread 不被拦住

#### Scenario: 写入最多落后一轮

- **WHEN** 第一组结果及来源变化还未提交，下一组调用已完成，后台随后只提交第一组的必要前缀
- **THEN** 第三次派发等待第一组的连续提交事件，第一组完成前不能发，完成后不等待第二组或队尾。模型每次只看到各组一次，使用最近已采用的来源计算后续差异，未变提示不重发。提交时索引、来源正文和检查点引用不越过同一已提交边界
- **AND** 合并进度不能丢失输入、真实调用与结果、审批、计量、回执、恢复所需的检查点或来源版本。禁止为每个步骤复制整份历史或缓存整个请求对象图

#### Scenario: 写入停滞或失败

- **WHEN** 连续图片导致队列条数或持有字节达到上限，或后台发生写入、同步、索引提交错误
- **THEN** 系统对生产者施加反压，限制含在途批次和被引用正文的实际积压。单项超限受控分块或明确失败，不另开无界任务。容量等待可取消且不会阻塞写入器释放容量
- **AND** 确认写入失败后停止相关执行的后续派发，唤醒等待者，报告原错误及未保存范围。不得丢弃业务记录后继续宣称成功，也不得重做已发请求。可选诊断按原配置隔离并限制占用

### Requirement: 按业务边界等待写入

系统 MUST 在确认输入受理、执行准入、需持久回执的首次采用和显式启用的审批前提交相应事实。不可安全重复的外部操作执行前 MUST 持久化稳定操作身份、目标、参数或受保护的不可变引用、显式策略要求的审批决定和必要依赖，并复核当前授权。执行终态对外公布、依赖持久状态的暂停与交接、Fork 切点导出和正常关闭 MUST 等待对应序列及所需引用提交。仅入队不证明持久成功。普通派发沿现有持久执行准入识别风险，不引入逐请求同步写入。

#### Scenario: 副作用与普通观察分开

- **WHEN** 连续截图后发出点击提交操作，原操作身份、授权证据或必要参数无法提交，或等待时授权撤销
- **THEN** 截图可按正常路径继续，受影响的点击不得执行。操作可能已执行而回执缺失时按原身份对账，不能凭空白记录重复点击

#### Scenario: 终态、分支和关停

- **WHEN** 仍有排队增量时用户打断、创建 Fork、等待 Turn 完成或正常退出
- **THEN** 打断受理提交后立即向绑定执行传递取消信号。持久完成通知须在对应尾部及终态提交后发布。Fork 只等待所选切点和依赖，切点后的结果不得混入，跨区仍核验来源和授权
- **AND** 正常关闭停止接纳并限时排空，失败或超时显式报告。删除和重开不能让旧写入落到其他执行或已删除的 Thread

### Requirement: 活动循环在控制受理后阻止越界派发

系统 SHALL 沿 Thread 控制 owner 的原操作身份、受理顺序及执行绑定，在本执行内对打断、暂停、继续与模型及工具的实际启动作唯一裁决。受理只等待必要的授权、互斥与控制提交，不得等待普通批次排空、流式展示、诊断或订阅。模型和每个工具成员在真正启动前 MUST 核对执行资格，包括排队、等待审批、容量、持久化、压缩或重试退避后再启动的情况。沿活动执行的控制状态核对，不新增每步读盘、同步写入或轮询。

#### Scenario: 打断与自然完成、重试和迟到结果竞争

- **WHEN** 用户看见 A 时点击打断，首次受理时 B 正在运行，控制回执丢失，C 启动后再次收到相同操作或迟到信号
- **THEN** 只向首次受理绑定的 B 及其运行代次发一次语义取消。若首次决定为空闲、拒绝或自然完成先胜出，原操作保持该结果。未确认的控制写入沿原身份对账，不凭超时选取新目标
- **AND** 打断先胜出时立即阻止 B 后续派发，包括尚未注册 scope 的首次调用、已准备的重试和待批工具。迟到结果只由原 owner 核对或收尾，不能向 C 注入或重新开启 B。未采用引导按原停止策略结算，不能借引导重启被打断的活动

#### Scenario: 打断受理后提示与展示均未写完

- **WHEN** 打断已获受理，取消已发出，但提示尚未提交或消息流尚未发布就断连或强退，随后用户显式续聊
- **THEN** 按原控制结果核对打断原因、原执行及提示身份。符合原提示条件时在下一次合法采用之前补齐，已消费的提示不重复注入。仅暂停、已拒绝、外部取消或自然完成均不生成用户打断提示。实际停止无法核实时显式报告未知，不假称在途操作已回滚

#### Scenario: 暂停与同批工具、下一请求竞争

- **WHEN** 同批工具一个已执行、一个在途、一个仍待批准，或全部结果已到且下次请求已准备，用户暂停先于下一项实际启动被受理
- **THEN** 持久关闭后续领取，阻止普通队首、Goal 及其他新开轮。可暂停执行保留已得结果及未启动成员，在途操作可收尾，后到审批不能直接启动工具。已发送的模型继续收流，新确认成员可采用但等待执行。锁释放、容量可用、子调用及重试均在实际启动前复核暂停。仅等暂停门的编排不得阻碍进入安全边界或持有继续所需资源。暂停本身不取消在途操作，不补中断结果，不注入打断提示，不提前消费未采用引导
- **AND** 仍在途时显示暂停中，到达安全边界才显示活动执行已暂停。空闲或执行不可暂停时分别显示推进门与实际状态。若操作已先启动，按原身份结清，不能因暂停重做或把真实副作用标成未发生

#### Scenario: 暂停期间继续或打断

- **WHEN** 继续与在途收尾、重复暂停回执、撤权或打断竞争，或执行正等待暂停解除、队列容量、审批和上游读取
- **THEN** `pausing` 与 `paused` 均可立即提交继续，依当前 `pause_id` 和原绑定核验，不必等待模型或工具结束。只放行仍适用的工作。按最新授权、输入裁决、预算和绑定核对未发请求，失效的准备重新裁决，已采用输入、来源变化和已完成工具不重复应用。暂停已解除时迟到的同一暂停不能再次关门，旧继续不能解除后来的暂停
- **AND** 打断先胜出时无需用户先继续，取消等待并阻止已取消执行重新派发。原停止策略决定待发队列去留，任务定向取消、局部超时、引导替换、主执行暂停均不得扩大作用范围或伪造用户打断

### Requirement: 普通会话 Item 在接纳时取得独立不可变正文

普通会话的用户消息、模型输出、思考、工具调用与结果（包括图片块）、压缩摘要 MUST 在进入有序历史前校验类型并冻结正文和嵌套字段。摘要冻结的是独立的引用载荷及其指向的不可变输出。活动执行和后台写入共享同一不可变值，写入方不接受仍由外部持有可变引用的对象。普通 Item、目录、选集和引用 SHALL 使用原有 owner 范围内的稳定 Item ID、物理序号及必要关联。普通路径不生成、保存或重算逐项正文摘要，不使用由摘要生成的 `source_revision`、占位摘要或等价的全正文校验副本。相同正文可拥有不同 Item ID，已占用的 ID 不可覆盖。

#### Scenario: 工具调用方在排队后改写嵌套结果

- **WHEN** 工具返回含嵌套列表和图片的结果，写入尚未完成，调用方改写原列表或复用原可变缓冲
- **THEN** 下一请求、写入后重开的历史和从该切点派生的可用结果均保留接纳时的内容。尝试通过历史引用修改已接纳值也不能改变该内容
- **AND** 普通 Item 构造、追加、提交、重启及读取均不以散列正文检查是否发生了改写

#### Scenario: 独立业务凭据仍须核验

- **WHEN** 同一准入或工具操作键携带不同输入，或读取有独立完整性要求的资源版本、附件、任务通知、精确重放证据或跨端传输包
- **THEN** 由各业务保留并核验该用途所需的原始依据，冲突或校验失败明确拒绝相关操作。不得将这些摘要推广到全部普通 Item，也不得用 Item ID 证明授权或字节一致

### Requirement: 正式压缩摘要复用已提交的派生输出

系统 MUST 按 `background-context-compaction` 的安全边界采用完整且仍适用的候选。新 `compaction_summary` 有独立身份，`summary` 载荷冻结最终调用已完成的 `assistant_output` 有序引用，以及原角色、包装文字、拼接与转义规则。按历史 owner、Item ID、物理序号、类型、长度及适用的版本核验，不从笼统的 `derived_from` 关系猜顺序。覆盖原文、前序摘要、临时分块和审计关系不充当本次摘要正文。禁止将完整文本再写入包装、关系或元数据。

#### Scenario: 完整摘要只保存一次正文

- **WHEN** 候选经历分块、合并，最终调用返回多段含特殊字符的输出。覆盖 A 的候选 ready 后重开，在有未提交尾部 B、C 的首个安全请求边界采用
- **THEN** ready 本身不改视图。活动请求按冻结规则重建一条有损摘要 S，再保留 B、C 各一次，不为复用等待无关队尾。已封存请求不变。历史、预算与模型实收的角色、包装、转义及顺序一致，不依赖当前模板
- **AND** 再次压缩 S 和 B 时只取 S 和 B。查询被覆盖原文按原授权及原文坐标返回，不能把生成 S 的派生输出当作原文。底层引用不额外产生可见成员、搜索结果、模型输入、用量或 Turn final，派生调用本身仍按原规则计量

#### Scenario: 采用、回收和崩溃竞争

- **WHEN** 候选清理与采用竞争，或在采用事务提交前后分别强退并重试
- **THEN** 依赖按顺序提交，摘要、切点、来源状态、视图替换、回执及正文保留关系原子发布。重开只见原已提交视图或完整新视图及其已提交尾部。已采用操作不重复生成或追加，失效候选不覆盖新视图
- **AND** 候选向正式摘要交接保留责任时不能出现空档。其他派生任务仍在读取 ready 结果时也须保留其依赖。候选、请求详情和中间检查点退役后，可达摘要仍可独立重建

#### Scenario: 候选退役和 Fork 后仍可独立解析摘要

- **WHEN** 从含 S 的切点创建同 Session 引用型分支，再从该分支独立复制到另一 Session，期间来源继续追加并清理旧视图
- **THEN** 引用型分支按冻结来源保留必需正文，发布时不全读前缀。复制型目标沿历史绑定把必需输出在本地物化一次，来源离线后重开和再次 Fork 均可读。只为重建 S 不展开被覆盖历史，也不恢复原派生任务
- **AND** 缺失、越权或错版不得由其他候选、当前模板或最新同名消息代替。普通读取按局部缺口处理，依赖该正文的精确恢复或 Fork 明确失败

### Requirement: 局部历史缺失时保留可用消息并允许普通续聊

系统 SHALL 在已确认 owner、版本、提交范围、可见视图与读取权限内，隔离无法解码、结构非法、缺失或关联不可信的历史记录及其不可分离的依赖。继续读取可独立确认的后续记录。历史接口返回可定位的缺口和原因类别；客户端在对应位置合并展示连续缺口，位置无法确定时在受影响范围提示。提示不得泄露隐藏内容、产生真实 Item、重复计入统计或随翻页反复弹窗。普通续聊由用户发起新请求，从剩余合法选集重建有序输入、预算及当前权限，标明上下文不完整。不得改写旧请求或把新选集称为原输入的精确恢复。

#### Scenario: 中间坏行不截断会话

- **WHEN** 同一 Thread 有已提交的用户消息、损坏的思考记录、正常工具组、最终回复和后续 Turn，用户翻页、重新打开并继续发送消息
- **THEN** 前后有效内容保留身份与原顺序，界面在缺口处提示“部分历史记录无法读取，已保留其余内容”。跨页、刷新、双客户端和重启后各视图对同一缺口仍只显示一处提示，不误计损坏项。新请求含合法后续历史且不重复发送旧输入
- **AND** 若缺失的是旧用户正文，保留已知的受理和归属关系，标明原文不可用，禁止用相邻正文或自动重新提交代替。局部错误不阻止工作区启动和其他 Thread 使用

#### Scenario: 图片、用量或模型协议成员丢失

- **WHEN** 一个图片引用已不可用但独立文本可读，某次用量缺失，或受保护的推理字段已损坏
- **THEN** 保留能独立验证的文本并标明图片不可用，用量显示统计不完整，不以零补缺。按模型能力和协议排除不可合法表达的成员或最小关联组，不拼接残缺推理或泄露受保护内容
- **AND** 若整条 JSON 已无法解析，不承诺找回该行中的片段；不影响可独立解释的下一条消息

#### Scenario: 历史工具结果损坏

- **WHEN** 已结束的历史工具组中 A 的结果损坏，B 的结果正常，A 的调用身份、顺序与归属明确
- **THEN** 先核对原操作回执。真实结果可恢复时优先使用；否则仅在新请求中按原协议配对，明确只读结果不可用（协议需要时用 `aborted`），可能有副作用时说明“结果未知，可能已执行”。已有成功证据但正文缺失时保留成功事实并注明正文缺失。B 保留原结果，二者都不重新执行
- **AND** 如调用本身丢失、同 ID 冲突或无法合法关联，跳过最小不可配对范围并标明缺口，不把孤立结果分给其他调用。活动组或尚未结清的真实操作仍按原规则等待或对账，不能借历史恢复提前结束

#### Scenario: 检查点或来源基线丢失

- **WHEN** 最近的检查点不完整，或者已采用的 CSM 版本或压缩摘要无法恢复
- **THEN** 可用的旧检查点只用于定位可靠事实。没有可用检查点也允许按合法历史为新执行建立起点。旧执行缺少证明时明确中断，不从旧检查点重新执行。CSM 无法求差异时，在新请求中使用当前获准来源建立新基线，提示发生了重建，不补造旧版本或差异
- **AND** 不因恢复而读取已隐藏、已撤权或已越过压缩切点的原始消息。必要来源或权限仍不可用时只拒绝该依赖操作，其他合法内容继续可读

#### Scenario: 精确操作不能使用残缺证据

- **WHEN** 用户可阅读部分历史，但请求精确重放、Fork、恢复审批中的操作或访问其他工作区
- **THEN** 分别核验该操作实际需要的范围。依赖缺失时报告具体不可用原因，范围外损坏不连带阻止健康切点。不得用缺口提示、推测的 owner、合成结果或当前配置充当历史证据

### Requirement: 从已提交事实恢复中断的执行

崩溃后允许丢失未提交的普通执行尾部，包括整次模型尝试、工具结果或中间输出。系统 SHALL 保留已确认输入、已提交事实和独立的操作证据。恢复按原执行准入、提交链和实际回执判断，缺少尝试、结果或最新 Checkpoint 不能证明尚未发送或执行。仅在可证明尚未发出且原 Graph 允许时自动续接。不得以旧检查点、空队列或缺失记录推断安全重放。

#### Scenario: 恢复后优先允许用户继续对话

- **WHEN** 已确认用户输入，后台尚有模型输出、展示事件、普通图进度、压缩观察与诊断排队时强制终止进程。重启后保持可选后台任务阻塞并再次打开该 Thread
- **THEN** 在权威提交范围及执行归属确认、没有阻止新输入的活动操作时，可直接从可信历史发送新消息。允许丢失未提交的普通尾部，按实际证据提示中断或未知。不得等待全量派生索引重建、前端进度回放、重新压缩或日志清理
- **AND** 已采用的压缩切点、授权、真实回执和可见范围仍然有效。旧流事件不能充当新的历史或完成证明。恢复后再次强退仍不重复接纳、派发或执行副作用

#### Scenario: 整次尝试尚未写入

- **WHEN** Provider 实际收到请求，进程在尝试身份或响应写入前退出，随后再次中断恢复
- **THEN** 原执行报告中断或结果未知，说明未保存进度和可能发生的费用。能定位尝试时按原身份核对，否则只报告已知执行，不编造请求、用量或完整回复。Provider 实收次数保持一次
- **AND** 用户显式继续时建立新请求，复用可独立验证的已提交历史和真实回执，重新检查授权及预算，不重复接纳或注入已采用输入，不宣称精确重试

#### Scenario: 中断组中只有部分真实结果

- **WHEN** 恢复确认执行已经中断，选中组中一项有真实结果，一项只读工具缺失结果，另一项有可能生效的外部操作且核对后仍未知
- **THEN** 下次合法请求保留真实结果，对缺失只读结果按协议表达 `aborted`，对外部操作明确表达“结果未知，可能已执行，先核实”，不自动重做。后续取到真实结果时优先使用原 owner 的真实结论，不能改写过去的请求
- **AND** 沿 Fork 现有配对入口按调用类型、原 ID 和顺序在新用户输入前补齐。不同协议使用合法结构，补齐只进入请求，不产生真实执行、历史结果、气泡、统计、成功凭据或可重放输入

#### Scenario: 非中断缺失拒绝补齐

- **WHEN** 活动执行中的调用仍在运行、结果被错误过滤、出现部分结果、ID 不匹配或只有孤立回执
- **THEN** 正在执行的组等待真实结论，其余异常沿原规则失败。已结束历史的处理仅适用「局部历史缺失时保留可用消息并允许普通续聊」，不得将活动中的异常标成历史缺口

### Requirement: 完整请求按实际引用保留

Rollout SHALL 保留每个 Thread 续聊所需的已提交前缀、已采用来源版本与顺序、已提交的请求身份和按需保留的摘要、原工具绑定、历史与 Fork 的必要引用。可由受保护的不可变内容还原时共享原引用。普通请求结清后不再因其是最近一次请求而要求保留完整渲染输入或精确重放副本。仍有显式精确重试、在途操作、工具授权、历史读取或分支依赖时 MUST 保留这些用途实际需要的原内容与证据直到结清。诊断日志不得成为业务恢复来源。

后台维护 SHALL 沿原引用和回收规则分批释放无依赖的请求专用正文、草稿及索引，保留已提交的请求坐标、身份和仍需的摘要、历史标记、选集顺序、来源前沿和可验证的历史事实。派生请求、取消、打断、执行丢失和 Fork 本地复制适用同一引用判断。不得仅按时间、数量或结清状态删除仍被引用的数据。

#### Scenario: 普通请求退役后重启续聊

- **WHEN** 最近一次普通请求已结清，无独立精确重放依赖，随后派生请求结束、执行维护并重启
- **THEN** 续聊仍按已采用的普通前缀和 CSM 版本追加合法增量，不混入派生结果，不因整份投影消失重复注入未变提示词。用户编辑旧消息时仅使用切点内可验证的历史及对应控制状态
- **AND** 从未承诺精确重放的请求明确返回精确内容不可用；精确读取已退役的旧请求返回 `context-request-expired`，不可用的历史详情明确显示不可用。不得把重建的新请求当作原始请求

#### Scenario: 精确重试与 Fork 依赖原内容

- **WHEN** 一次在途重试或 Fork、历史标记、工具绑定、附件授权仍依赖旧请求中的部分事实
- **THEN** 在引用结清前保留所需原内容、版本和目标归属，按原身份验证后读取。精确重试按原输入与协议验证，必要证据缺失或损坏明确失败，不从当前文件、当前目录或诊断日志补造
- **AND** 仅重试所需的引用在重试结束后释放，不影响仍存活的其他引用或已发布的历史

## REMOVED Requirements

### Requirement: 每个 Thread 保留一份已结清的完整请求以恢复续聊前缀

**Reason**: 普通续聊只依赖已提交前缀和实际采用的来源，固定保留一份完整请求会把不必要的精确重放成本带入每次派发。

**Migration**: 由「完整请求按实际引用保留」替代。已有请求按原身份读取，先核实续聊、在途操作、历史与分支依赖，再由原维护入口退役无引用内容。无法核实的原件保留并报告。

## MODIFIED Requirements

### Requirement: 每次 Provider 请求必须形成可审计的 ContextAssemblySnapshot

系统 SHALL 为每次 model call 形成在 dispatch 前 sealed 的 `ContextAssemblySnapshot`，逻辑上记录 `plan_id`、`assembly_id`、`turn_id`、`execution_id`、`model_call_id`、active context view、按逻辑顺序排列的 canonical/request-only `ContextRef` 与 `ToolSetRef` references、应用的 contribution references/order、每个引用的 included/omission reason、tool set manifest、目标 provider/model、编译器版本、仅精确重放需要的 `hash_algorithm` 和 plan/request hash、可见性策略和 loss/redaction 结果。若使用缓存保持型 source overlay，还 MUST 记录 `history_view_revision`、`source_overlay_epoch`、base source revision/reference、按序 delta references、target/materialized revision、materialization reason 和 overlay hash。sealed snapshot 的 plan 内容不可变；其 lifecycle outcome 可以单独记录为 completed、completed_empty、failed、interrupted 或 unknown。实时请求失败、中断、空输出或执行丢失时也 MUST 能区分“canonical item 未提交”和“request-only overlay 已应用”；snapshot 不得反向成为 canonical history。

普通请求由原 Saver 在内存冻结实际输入、请求身份、归属、来源版本、目标、工具绑定、顺序和权限。派发前 MUST 检查实际可用性、预算与当前授权。稳定前缀和正文按不可变引用复用，后台按序保存必要引用与增量，不持久化 SDK 对象、计算草稿或整份请求。正式登记的操作保留同键异载荷拒绝。内存冻结不表示已持久化或确已派发。

显式承诺精确重放时 MUST 在首次派发前提交对应输入、引用、摘要、尝试状态和恢复依据。业务回执和副作用所需的独立提交按「按业务边界等待写入」执行，不因此要求每个普通调用同步封存。精确输入按实际依赖保护至结清。

必须单独保留的 detail 正文与 manifest 作为 `context_plan_details` 的一行写入已解析 Thread 的 `rollout/index.sqlite`。`detail_ref` 是规范化为 `{session_id, thread_id, assembly_id, detail_id}` 的逻辑引用。跨 owner Fork 的历史 detail 保留原 ID/ref 与封存 scope，经目标本地 snapshot binding 验证后读取所选正文。新的 detail 由自己的 owner 创建。required detail 缺失或 source/content hash 不匹配必须在 seal/dispatch 前显式失败。

业务层和 projector MUST 只消费 Saver 冻结的同一执行视图或已提交快照，不得扫描底层存储。原提交链依序发布引用、来源、结果和终态。无 item 的终态使用 `commit_kind=terminal_convergence`、`commit_mode=metadata_only`。需要单独保留的正文与引用、长度、hash、保留和可用状态原子发布，detail store 不复制已有 canonical 正文。

工作区 runtime owner MUST 在真实 Provider 接线中复用既有 detail owner，以原 typed detail 身份保存必要且不可重建的精确正文。可复用的已提交内容只写经授权的不可变引用。sensitive/protection SHALL 只控制访问与默认外部投影，不要求磁盘加密；默认 history/API 仍脱敏。所有 included 正文 MUST 核验身份、content_length、版本与 typed owner，仅对具有独立版本或摘要约束的来源核验相应 source_revision、content_hash，required body 缺失或不匹配 MUST 拒绝 seal/dispatch。MUST 删除 AES 加解密、旁挂密文、protected_detail_key 参数、workspace `.context-detail-key` 与 thread `.context-redaction-key`/HMAC 生命周期；MUST NOT 提供旧密文迁移、双读、替代密钥或伪 digest。Provider 原生 opaque encrypted reasoning 与 Gateway 联邦签名/认证密钥不受此要求影响。

#### Scenario: 单份精确 detail 跨工作区后端重启恢复

- **WHEN** 正式 Provider 入口冻结并 seal required activation detail，对应写入确认后同工作区后端重启
- **THEN** 真实 container/runtime 不依赖密钥文件即可从同一 detail owner 恢复精确 sealed 正文，并校验原 hash、length、source revision 与 owner；默认 history/API 不返回敏感正文

#### Scenario: 正文缺失或篡改不能伪装恢复成功

- **WHEN** sealed required detail 缺失、正文 hash/length 不匹配、版本不支持或 typed owner 冲突
- **THEN** restore/dispatch 明确失败，不重读当前 Registry/source、不重建旧正文、不发送 Provider 请求，也不删除 fresh 数据掩盖 writer 错误

#### Scenario: 同一历史生成不同 Provider 请求

- **WHEN** 同一个 active view 分别编译为 LangChain request 和原生 Provider item request
- **THEN** 两个 assembly snapshot 共享相同的 item identity/order 和 provenance，但分别记录目标 codec、tool schema 和 loss 结果

#### Scenario: middleware 详情预留

- **WHEN** 将来某个扩展按 item 请求显示“由哪个 middleware 产生、使用了哪个版本和哪些输入”
- **THEN** 服务可以通过 assembly/item/source reference 展开受权限和 retention policy 限制的详情；本 capability 不要求现在实现具体前端页面

#### Scenario: 必须同步提交的 assembly 失败时禁止请求

- **WHEN** 明确要求精确恢复，但派发前需要的 assembly 记录、状态或必要的 source/hash metadata 无法持久化
- **THEN** 系统拒绝发起 Provider request，并返回可诊断的 assembly persistence error，不使用未记录来源的临时请求继续执行

#### Scenario: required detail 写入失败

- **WHEN** 协议明确要求派发前持久化的 ContextPlanDetailStore 内容写入失败、hash 校验失败或无法绑定到当前 session/assembly
- **THEN** sealed assembly 提交失败，Provider request 不发起；非必需 detail 的失败必须作为 sealed metadata 中的 `availability=unavailable` 显式返回

#### Scenario: Provider 调用后在提交前崩溃

- **WHEN** Provider 已收到 request，但进程退出时缺少已提交完整 canonical projection group 与精确 checkpoint 的模型节点完成证明
- **THEN** 重启在可定位的 model call/assembly 或原执行上标记为 `unknown` 或 `execution_lost`，不得伪造 completed/final item；JSONL 已写但 SQLite 未提交的 item 对 reader 不可见

#### Scenario: detail store 丢失

- **WHEN** 历史仍有 assembly/source reference，但有界 detail store 中的完整 prompt 或 middleware 输入已过期或不可读
- **THEN** 默认历史仍可读取 canonical item 和安全 provenance summary，并明确返回 detail-unavailable，不从当前 middleware 配置重新伪造旧详情

#### Scenario: 敏感 detail 精确持久化且默认投影脱敏

- **WHEN** owner seal `sensitive=true` 的 detail 并在重启后恢复
- **THEN** 同一受保护的 detail 记录保存并恢复精确正文、hash/length 与 typed owner，不产生 key、HMAC 或旁挂密文；默认 history/API 仅返回策略允许的安全 metadata，读取 detail 仍需显式权限

#### Scenario: 详情所在的存储拒绝父级 symlink 和路径越界

- **WHEN** resolved SessionThread node 到实际存储文件 的任一父组件是 symlink，或 realpath 超出 workspace/session/thread containment
- **THEN** write/read/root 统一返回 detail path error，不跟随 symlink，不写入或读取越界文件

#### Scenario: contribution source hash 校验

- **WHEN** Saver 恢复 `ContextRef` 或 `ContextContribution`，但正文身份、逻辑 `content_length` 或该来源要求的版本、摘要与 sealed plan 不一致
- **THEN** projection/dispatch 返回 `source-mismatch` 或 `detail-unavailable`，不发送当前覆盖文件或错误 source 的正文；仅有 ref、hash 或 metadata 不算正文可用

#### Scenario: plan ordinal 决定跨 projector 顺序

- **WHEN** LangChain、native Provider 和 Web history 从同一 snapshot 恢复 canonical item、request-only contribution 及 base→delta overlay
- **THEN** 三者按 Saver 冻结的 `selection[{plan_ordinal, ref}]` 读取，并按持久 `contribution_ordinal` 恢复 contribution 顺序；不得按 `created_at`、`contribution_id`、物理邻接或无条件 prepend request-only refs，顺序冲突必须显式失败

#### Scenario: Saver 是 plan owner

- **WHEN** 业务 service、LangChain projector 或 Provider projector 需要构造请求上下文
- **THEN** 它只能消费 RolloutCheckpointSaver 返回的当前执行冻结视图或已提交 context view/plan/snapshot 和显式 runtime contribution；直接访问 RolloutStorage、AppendWriter 或内部 context reader 必须被拒绝

### Requirement: Item 写入与 SQLite 索引具有可恢复提交边界

系统 MUST 按[存储提交边界](../rollout-checkpoint-storage/spec.md#requirement-jsonl-与-sqlite-提交边界一致)处理准入、逻辑提交、合批、正文同步、幂等及恢复。普通续跑只冻结并按序接纳本次增量，不另建准入或进度账本。结果收敛只发布可核验的事实，不补造丢失的模型尝试。

#### Scenario: JSONL 已追加但 SQLite 事务失败

- **WHEN** 进程在 JSONL durability barrier 之后、SQLite 提交之前退出
- **THEN** 重启恢复不会把该 item 返回给 active view，且能够根据提交边界继续追加或明确报告未收敛尾部

#### Scenario: provider 空输出的 terminal metadata-only convergence

- **WHEN** provider 请求已经完成但没有产生可持久化 canonical output item
- **THEN** 系统以 `commit_kind=terminal_convergence`、`commit_mode=metadata_only` 提交不推进 JSONL offset 的 terminal convergence，原子保存 `assembly/model_call=completed_empty`、`Turn.status=completed_empty` 和空的 `final_item_id`，恢复不会伪造 output item

#### Scenario: sealed 与 terminal convergence 分离

- **WHEN** assembly 已完成持久提交，随后 provider 失败、中断或执行丢失
- **THEN** 保留已提交的输入事实，以同一 `terminal_convergence` 提交适用的 assembly、execution/model-call 和 Turn outcome。有新增 partial 正文时使用 `item_bearing`，无新增项才用 `metadata_only`。重试不创建第二条终态或第二个 Item

#### Scenario: 提交幂等冲突

- **WHEN** 相同 storage commit idempotency key 被重试但 payload、outcome 或 JSONL offset span 不一致
- **THEN** 系统返回明确的 commit idempotency conflict，不覆盖原 commit，不推进 committed offset，也不改变 Turn finalization

#### Scenario: SQLite 索引指向错误正文

- **WHEN** item offset、长度或实际行身份与目录不匹配
- **THEN** reader 隔离错误引用并报告，沿存储 owner 的派生索引规则恢复，无法核实时返回缺口；不得返回错误正文、空 payload 或旧 message projection 作为原文

### Requirement: Context plan 与 provider request hash 必须可重放和比较

普通 canonical Item 使用稳定身份，无 `content_hash`。只有独立业务合同明确要求的特殊记录（如受保护的任务回传通知）才保留其内容校验。特殊记录要求 Item 摘要时，继续用 `sha256:jcs:v1` 覆盖 `{payload_kind, payload}`，核验受保护的原依据。精确重放独立保存必要输入和证明，不给普通历史回填摘要。

普通请求 MUST NOT 构建整份规范化 plan/request 计算 `plan_hash`、`request_hash`，也不得后台补算或以其他字段重复相同工作。普通绑定由已冻结的 owner、版本、稳定身份和有序引用确定。资源、附件、工具清单、内容完整性、授权及操作幂等继续使用各自所需的校验。只有明确要求校验的来源才按各自合同计算一次，跨信任边界或冷恢复时核实这些来源。摘要不授予访问权限。

以下完整 plan/request 摘要规则及其比较场景仅适用于明确要求精确重放的输入和已存在的精确证据。必须在原输入可验证时生成；缺失时不能用事后重算、占位值或当前配置证明一致。其他来源、顺序和完整性检查适用于所有请求。

`plan_hash` 的 canonical preimage schema 固定为 `context-plan-hash:v2`。除 format/schema version、active view revision、按 `plan_ordinal` 排序的 canonical/request-only/overlay selection、每个 ContextRef 的身份、长度及适用的来源版本与摘要、贡献顺序和 selection/visibility policy 外，必须显式包含由 `ContextRequestPlan.tool_set_refs[]` 选出的 `tool_set_refs[]`。每个 ToolSetRef 条目必须包含 `tool_set_snapshot_id`、`source_revision`、`content_length`、恰一个 `content_hash`、`tool_set_schema`、`tool_set_schema_version`、`tool_policy_version` 及同一 `tool_set_manifest[]` 绑定的规范 `tool_policy`；不得用脱离 manifest 的 logical tool contract hash 替代这些字段。`tool_set_refs[]` registry portion 按 `tool_set_snapshot_id` 排序，`selection[]` 仍按 `plan_ordinal` 保留语义顺序，manifest 内 tools 按稳定 `tool_id` 排序；未被 selection 选中的 registry entry 不进入该 plan hash。canonical item ref 缺少稳定归属或身份，或被选 ToolSetRef 缺少 manifest hash token 时均不可 seal，因此 plan hash 不能只覆盖脱离 item/tool 来源的 message 文本。

系统 SHALL 使用带算法标识的 `sha256:jcs:v1` 对 plan/request preimage 做规范化 hash：对象 key 递归排序，数值按 JCS 规范化，语义数组按 item/content-part/tool/ref ordinal 保序，集合型字段按稳定 identity 排序，缺省字段省略，语义 null 才编码 null。`plan_hash` MUST 只覆盖 provider-neutral 的 format/schema version、active view revision、ordered canonical/request-only refs、来源身份和长度及适用的版本与摘要、贡献顺序、selection/visibility policy 以及完整 ToolSetRef manifest identity（`tool_set_snapshot_id`、source revision、length、hash token、schema/policy version 与绑定的 `tool_policy`）；不得包含 plan/assembly/execution/model-call identity、时间、wire role、provider/model capability、provider request ID 或 provider-specific loss。`request_hash` MUST 覆盖 projector id/version、provider/model profile、规范化 wire request、由同一 ToolSetRef manifest 投影出的 tool schema/config、attachment refs 和 loss/redaction markers；不得包含 provider request ID、retry/attempt identity、时间戳、认证或 transport headers。plan preimage MUST 使用稳定条目身份、适用的来源摘要、长度与 protection/visibility metadata，不嵌入 detail 正文；request hash 仍在内部覆盖规范化 wire request。敏感正文及其内部 hash MUST 从默认 history/API 投影中隐藏，不生成 thread HMAC 或替代 digest；认证/transport secret 不进入 hash preimage。 这些排除规则必须作用于嵌套 ref/selection：不得把 ref.plan_id 或包含 assembly/detail 操作身份的 selection.detail_ref 写入 plan hash preimage；typed owner/detail_ref 完整性继续在 seal/restore 独立校验。只有实际来源、内容、顺序、policy 与选中 ToolSet manifest identity 均未变的候选才要求 hash 稳定；真实 ToolSet schema/config 变化仍须改变 plan/request hash。

同一 committed plan、selection 和 ToolSetRef manifest 被不同 provider projector 使用时 MUST 共享相同的 `plan_hash`；工具 schema/config、policy 或 source revision 变化必须产生新的 ToolSetRef/plan hash，不能静默复用旧 hash。`request_hash` 只在相同 projector/version 和 provider/model profile 内用于 exact replay，跨 provider 可以不同。重放先逐字段校验 ToolSetRef 与 manifest，再比较 `plan_hash`；ToolSetRef manifest 不可解析、不可用或不一致返回 `source-mismatch`/`detail-unavailable`，hash preimage 不一致返回 `plan-hash-mismatch`，两者都不得 dispatch。相同 plan 下同一 projector 的 request hash 不一致必须返回 request mismatch，不得声称 exact replay。provider request ID 可以作为 outcome metadata 保存，但永远不参与上述 hash。

#### Scenario: 普通调用没有整份摘要

- **WHEN** 工具结果追加后继续普通对话，随后查询历史、派生任务、恢复资源绑定或按切点 Fork
- **THEN** 无需整份 plan/request 摘要即可沿同一身份、实际选集及来源读取已保存事实。相同操作键携带不同载荷仍冲突，缺少必要来源仍失败，不能将普通输入当作精确重放证据

#### Scenario: 跨 provider plan 可比

- **WHEN** 相同 active view、request-only contributions 和同一组已选 ToolSetRef manifest 分别编译为 LangChain request 与原生 provider item request
- **THEN** 两个 assembly 按同一 `context-plan-hash:v2` preimage 得到相同 `plan_hash`；preimage 明确包含排序后的 `tool_set_refs[]`（snapshot id、source revision、length、hash token、schema/policy version 和绑定 policy），各自保存独立的 projector/provider-specific `request_hash` 和 loss report

#### Scenario: ToolSetRef manifest 变化导致 plan hash mismatch

- **WHEN** 工具 schema/config、tool policy、manifest schema version 或 tool registry source revision 变化，导致 ToolSetRef manifest 的任一绑定字段、content length 或 hash token 变化
- **THEN** 系统创建新的 target-local ToolSetRef/plan 并得到新的 `plan_hash`；restore/replay 对旧 plan 返回 `plan-hash-mismatch` 或明确的 `source-mismatch`，不得使用当前 registry、空 tools 或旧 logical tool contract hash 静默 dispatch

#### Scenario: tool_set contribution 被拒绝

- **WHEN** v2 composer 收到 `ContextContribution.contribution_kind=tool_set`，或一次性 migration reader 读取到该旧记录
- **THEN** v2 返回 `contribution-kind-unsupported`；migration reader 仅把原始记录保留到 migration report/quarantine，不创建 ToolSetRef、ToolSetSnapshot 或 Provider tool definition，正常 runtime 不开启任何 legacy adapter 路径

#### Scenario: 敏感正文的完整性与默认脱敏各归唯一边界

- **WHEN** request plan 或渲染 request 含策略标为 sensitive 的 prompt/body
- **THEN** 受保护的来源 manifest 按合同校验 content_hash/length，plan 仅绑定该 manifest，request hash 内部覆盖实际规范化 request；默认 history/API 隐藏敏感正文及内部 hash，不写 redacted_stable_digest 或创建密钥

#### Scenario: replay hash mismatch

- **WHEN** 重放时 view revision、source hash、贡献顺序或同一 projector 的规范化 request 发生变化
- **THEN** 系统分别返回 context mismatch 或 request mismatch，并保留原 assembly；不得使用当前 middleware 配置静默生成新的 exact replay

#### Scenario: content hash 使用真正的 JCS

- **WHEN** writer 为 content、plan、request 或 legacy seed 计算 `sha256:jcs:v1`
- **THEN** serializer 使用 RFC 8785 的 UTF-16 code-unit key ordering、ECMAScript/IEEE-754 有限数字规范化、`-0`/指数最短表示和无空白 UTF-8 输出；`json.dumps(sort_keys=True)`、语言默认 key ordering、NaN/Infinity 或仅按 Unicode code point 排序都必须被拒绝或不得作为该 hash 的实现
- **AND** 跨语言 golden vector 对浮点、Unicode key、数组 ordinal 和非法数字得到相同 digest；provider request ID、时间、认证和 transport header 不进入 preimage

#### Scenario: required detail 在 seal 前缺失

- **WHEN** `seal_context_assembly(required_detail=true)` 收到 `detail=NULL`、缺失 ref、不可读 detail、保护级别不足或 detail hash/length/source revision 不匹配
- **THEN** seal 返回 `detail-unavailable`、`source-mismatch` 或 detail security error，不产生可 dispatch 的 sealed/ready assembly；Provider 不得收到该 request
- **AND** `required_detail=false` 的缺失只能以显式 omission/loss seal，并写入 assembly diagnostics；该 entry 仍保留 tagged request-only ref、plan ordinal 和可得 source identity，但 `detail_ref`、`content_length`、hash token、`contribution_ordinal` 可以为 null/未分配，不得伪造空正文或把已知 metadata 当作可读正文

#### Scenario: optional request-only omission 不创建伪 detail

- **WHEN** optional request-only source 的 detail 缺失、过期、不可读或保护级别不足，但该 source 不是本 assembly 的 required source
- **THEN** Saver 可以 seal 一个 `included=false` entry，保留 `ref={ref_type=request_only,ref_id}`、`assembly_id`、唯一 `plan_ordinal`、`selection_kind=request_only`、`omission_reason`、`loss`、`availability=unavailable|expired|forbidden` 及可得 source identity
- **AND** 该 entry 不分配最终 `detail_ref`、`content_length`、hash token 或 `contribution_ordinal`；若保留已知 revision/length/hash/protection，必须与 source manifest 逐字段一致
- **AND** LangChain/native Provider/Web history 与 restore 均跳过其正文，不查询当前 middleware/source、不生成空 message，也不把 omission 静默当作成功；required detail 仍必须拒绝 seal

#### Scenario: optional canonical 与 tool-set omission 的投影边界

- **WHEN** optional canonical item 或 ToolSetRef source 在 seal preflight 时不可用、被删除、权限不足或完整性校验失败
- **THEN** canonical entry 或 tool-set entry 均可按其原 tagged ref 保留 `included=false`、`plan_ordinal`、`omission_reason`、`loss`、`availability` 和可得 source identity，但不分配正文完整性字段或 contribution/detail binding
- **AND** restore/history 保留 omission/loss 元数据而跳过 canonical message；Provider projector 不生成该 tool definition、空 tools 或当前 registry 的替代值；若 source 是 required，则 seal/dispatch 返回 `source-mismatch` 或 `detail-unavailable`

#### Scenario: request source hash 不匹配

- **WHEN** 精确恢复时 canonical 引用身份不符，或 `ContextContribution` detail 正文与其 `content_hash`、source revision 或 sealed plan 不一致
- **THEN** Saver 返回 `source-mismatch` 或 `detail-unavailable` 并停止投影/dispatch，不发送覆盖后或错误 source 的正文，也不把 metadata/hash 摘要当作正文已投影

#### Scenario: 所有 projector 复用冻结的 selection

- **WHEN** 同一个 sealed plan 被 LangChain、native Provider 和 Web history 恢复，或在不同 history view revision 下重新选择仍有效的 overlay
- **THEN** 三者消费同一 `selection` 列表及其稳定 `plan_ordinal`；每个 contribution 还保留持久 `contribution_ordinal`，重启后按 ordinal 恢复 canonical/request-only 与 base→delta 顺序
- **AND** projector 不得按 `created_at`、`contribution_id`、物理邻接或 dict insertion order 排序，不得把所有 request-only ref/contribution 无条件 prepend 到 canonical messages；顺序不一致必须返回 plan/order mismatch

### Requirement: Tool 因果关系和 reasoning 保护状态不可丢失

除已冻结缺失关系的 Fork、「局部历史缺失时保留可用消息并允许普通续聊」和「从已提交事实恢复中断的执行」允许的请求专用配对外，ContextRequestPlan MUST先完成tool协议收敛：assistant同一group声明的全部tool call都存在同一causal execution内匹配的terminal result之前，期间已提交的Skill/team/runtime source只能作为pending事实，不得进入可dispatch selection或插在call/result之间。收敛后的plan顺序 MUST为assistant tool-call group、全部paired result、再到期间pending source；物理`item_sequence`、JSONL offset或提交时间只作存储坐标，不能替代协议因果。

活动中真实工具组闭合所需的 terminal result MUST 是 `CanonicalItemRecord.status=completed` 的完整结果记录；记录完成与执行 outcome MUST 分开表达。`completed` 记录可以携带 `success|failure|cancelled|unknown` outcome，其中 `unknown` MUST 保留 `execution_confirmed=false`，不得被 checkpoint/Provider 投影成执行成功或自动 replay 输入。`partial|failed` 的结果记录不是协议闭合证据，即使已提交、具备显式 call ID 和部分正文也 MUST 在 source preparation/assembly seal/Provider dispatch 前明确拒绝，保留既有 sealed binding、prefix 与 pending source。配对检查 MUST 消费当前 canonical active-view membership 对应的同事务派生索引及同一活动执行尚未提交的连续尾部，按稳定身份去重，不得只读取尚未覆盖新 append 的旧 message ranges。

系统 SHALL 为 model-declared tool call、实际 tool execution 和 tool result 保存独立的 item identity，并使用 `tool_invocation_id`、`tool_call_id` 和 `tool_attempt_id` 表达逻辑调用、实际 call attempt 与执行 attempt。一个 logical invocation 可以有多个按序 call attempt；每个 call attempt 至多启动一个 tool attempt；每个 tool attempt 至多有一个已提交 `tool_result` item，活动执行缺少 result 只能表示未完成或 unknown，已结束历史的正文不可读不改变已有独立执行结论。三种identity在`(session_id, thread_id)`owner内唯一，tool attempt的执行幂等键必须绑定`tool_attempt_id`和输入payload hash；同key相同payload重试只返回原outcome，不同payload必须报冲突。retry/resume必须创建新的call/attempt identity，并以`retry_of`/`resumes`关系连接旧identity，旧item不可变。只有当前active view/lineage中`status=completed`且工具outcome成功的result，才可通过`replay_input`关系作为自动replay输入；superseded、failed、partial或unknown result默认不可作为replay输入。reasoning的可读文本、provider summary、encrypted/opaque payload和本地展示策略 MUST 保持可区分；受保护payload默认不得进入用户历史响应或普通assistant文本。

#### Scenario: tool call 与 result 成对恢复

- **WHEN** 一个 Turn 包含 tool call、工具执行和 tool result
- **THEN** 恢复与 Provider request projection 能通过 invocation/call/attempt 关联还原配对，且重复恢复不会创建第二个可执行 tool call；只有成功 completed result 才会自动作为 replay input

#### Scenario: skill_load activation 不打断工具配对

- **WHEN**模型并行声明多个tool call，其中`skill_load`先产生activation source而其它调用或本调用的tool result尚未全部terminal
- **THEN**activation保持pending；下一次可dispatch request先包含完整assistant call group和全部paired result，再包含独立user-role activation，任何物理append交错都不得改变该顺序

#### Scenario: 部分工具结果不得提前闭合

- **WHEN**真实 canonical sink 已提交配对 call 和 `status=partial|failed`、`tool_outcome=unknown`、`execution_confirmed=false` 的结果，随后 desired ToolSet 或 source 发生变化
- **THEN**下一次 preparation 在来源冻结、rebuild、seal 和 HTTP 前返回明确工具协议冲突；完整旧 binding/prefix、pending source 和已提交 canonical 记录保持不变，不创建新的 applied ToolSet 或 epoch

#### Scenario: 未确认执行的完整终态通知

- **WHEN**原工具 owner 提交 `status=completed`、`tool_outcome=unknown`、`execution_confirmed=false` 的配对终态通知
- **THEN**该完整记录允许闭合协议组，但 checkpoint 投影不得标记 success，canonical 执行知识与正文原样保留；Chat 和 Responses 都使用同一规范 provider call ID 并保持 call 在 result 之前，不按当前 ToolSet membership 拒绝合法历史工具

#### Scenario: encrypted reasoning 默认隐藏

- **WHEN** Provider 返回只有恢复用途的 encrypted 或 opaque reasoning
- **THEN** canonical item 可以保留其受保护 payload 或引用，但历史/API 的默认 projection 只返回安全 marker，不返回原始正文

#### Scenario: tool retry 保留因果和结果选择

- **WHEN** provider retry 或 execution resume 对同一个 logical tool invocation 产生新的 call/attempt
- **THEN** 新 identity 通过 `retry_of`/`resumes` 连接旧 identity，旧 result 不被覆盖；active replay 只选择显式成功且未 superseded 的 result，否则重新执行或返回不可重放错误

### Requirement: Context contribution 和 plan selection 顺序必须可恢复

被 `selection` 绑定且 `included=true` 的每个 `ContextContribution` MUST 在对应 `assembly_id` scope 内取得独立、稳定、不可重写的 `contribution_ordinal`；unsealed plan 中仅登记为 registry 的 contribution 和 `included=false` optional omission 不带该 binding。`ContextContribution` 本体 SHALL 显式声明 `selection_role=direct|backing_only`、`replacement_policy=immutable|replaceable` 和 typed `source_binding?`；source-backed contribution还须携带由source owner声明的typed`root_placement=root_eligible|tail_only`，非source contribution不得伪造资格。selection role决定是否可独立候选，replacement policy只允许同 owner/slot/revision CAS 更新未封存 registry，source binding承载alias/overlay ref、role、epoch并与selection manifest校验。`selection_only`、`replaceable_source`、`source_ref`、`overlay_ref`、`overlay_role`、`overlay_id`、`source_overlay_epoch` 不能作为自由metadata key影响行为，根指令资格也不得放在extensions。owner-thread registry SHALL 在既有类型 `ContextContribution` 上独占分配/恢复 typed `source_ordinal` 字段（非负、持久、不重用），本 change 不引入 `RegisteredContribution` 这一独立返回类型；ledger/composer/plan builder 不得从 contribution 扩展、事件顺序或内存计数补造它。`source_ordinal` 由 registry 独占维护，不等于 assembly-bound `contribution_ordinal` 或 sealed selection 的 `plan_ordinal`，也不进入 sealed identity。`ContextRequestPlan.selection` MUST 是 Saver 冻结的有序列表，每个 canonical/request-only/overlay/tool-set source ref 取得唯一 `plan_ordinal`，并记录 `selection_kind`、source overlay/base/delta role、visibility/protection/availability、omission/loss 及可得 source identity；`included=true` 时普通 canonical 项核验稳定身份和逻辑长度，独立来源另按合同核验 revision 与 hash token。request-only included entry 才强制 sealed detail_ref，tool_set entry 使用独立 ToolSetRef manifest，canonical entry 不带 detail_ref。`assembly_id` 是该次 plan/selection 的唯一持久范围。`ContextAssemblySnapshot`/SQLite 冻结 selection 必须持久化这些字段及适用的来源摘要；omitted entry 的 detail、正文 hash/length 和 contribution ordinal 可以 null/未分配，已知 typed source identity 必须一致。重启后按 ordinal 恢复，不能按 `created_at`、`contribution_id`、物理邻接或 projector 本地规则猜顺序。LangChain、native Provider 和 Web history 必须消费同一 selection；同epoch新增source一律独立user-role item，仅首次assembly或实际compaction/rewind/Provider ToolSet hard rebase/fork目标首次assembly的新root可合并`root_eligible`有效完整状态，`tail_only`始终独立user-role，旧sealed bytes与lineage不改写；Anthropic中途system仅保留TODO。ToolSetRef只能进入Provider tools/tool-config，二者都不得被projector无条件prepend到canonical messages。optional omitted entry只保留omission/loss metadata并跳过正文/工具定义，required omission必须拒绝seal/dispatch。顺序或ordinal不一致必须返回plan-order-integrity error。

该要求的最小结构合同固定如下，字段不得仅由实现内部对象隐含：

```text
ContextRef
├── session_id, ref_type=canonical_item
│   ├── ref_id=item_id, item_sequence, semantic_kind, payload_kind, status
│   ├── source_revision?    # 仅独立来源版本
│   ├── content_length       # payload canonical bytes；不是 JSONL line length
│   └── content_hash?       # 仅有独立摘要合同的特殊记录
└── ref_type=request_only
    ├── session_id, ref_id=稳定逻辑 alias(普通 request-only 通常为 contribution_id，亦可为 producer 声明 source alias) / overlay alias, plan_id
    ├── source_ref/detail_ref? # draft detail_ref NULL/deferred
    ├── source_revision?, content_length? # required only for included selection
    ├── content_hash? # included=true exactly one; draft/omitted optional at most one
    └── protection, availability

ContextContribution
├── contribution_id, contribution_kind, request_only=true, body/detail_ref
├── selection_role=direct|backing_only, replacement_policy=immutable|replaceable
├── source_binding?={source_ref?,overlay_ref?,overlay_id?,overlay_role,source_overlay_epoch?}
├── source_revision, content_length
├── content_hash? # exactly one
├── protection, visibility
├── extensions                 # namespaced/versioned；不得参与核心决策
└── ordinal_binding?={assembly_id, contribution_ordinal} # 仅在 sealed assembly selection 中存在

source_ordinal              # ContextContribution 的既有 typed 字段，只由 owner-thread registry 分配/恢复；不引入 `RegisteredContribution` 独立类型

ToolSetRef
├── ref_type=tool_set        # ToolSetRef discriminator；不属于 ContextRef.ref_type
├── ref_id=tool_set_snapshot_id
├── plan_id, assembly_id?    # plan registry required; assembly only after seal
├── source_revision
├── tool_set_schema, tool_set_schema_version
├── tool_policy_version
├── content_length           # tool manifest 的 JCS UTF-8 bytes
├── content_hash? # exactly one
├── protection=public|redacted|protected
└── availability=available|unavailable|forbidden|expired

ContextSelectionEntry
├── assembly_id, plan_ordinal, ref={ref_type, ref_id}, selection_kind
├── included, omission_reason?, loss[]
├── visibility, protection, availability
├── source_revision?          # 普通 canonical 项不合成版本
├── content_length?           # logical body length; required iff included=true
├── content_hash? # 普通 canonical 项省略，其他来源遵守各自合同
├── detail_ref?               # required iff included=true and request-only
├── contribution_id?          # required iff included=true and contribution-backed; forbidden canonical/tool_set
├── contribution_ordinal?     # required iff included=true and contribution-backed
├── base_delta_role=none|base|delta
└── source_overlay_epoch?

ContextRequestPlan
├── plan_id
├── plan_state=unsealed|sealed
├── assembly_id?             # NULL before successful Saver seal
├── history_view_revision, source_overlay_epoch
├── refs[], tool_set_refs[], contributions[] # registries; not ordering authorities
└── selection[]              # empty before seal; sole ordered selection

ContextAssemblySnapshot
├── plan_id, assembly_id      # both retained; distinct scopes
├── sealed_plan
├── selection[]               # exact immutable copy of plan.selection
├── ref_manifest[], tool_set_manifest[], contribution_manifest[]
└── plan_hash?, request_hash?, loss  # 整份摘要仅用于精确重放
```

本 requirement 不再登记 `selection_kind` 与 `ref_type` 兼容矩阵，唯一权威登记见本 spec 的 requirement「selection_kind 与 ref_type 必须使用唯一兼容矩阵」；矩阵外组合仍返回 `plan-order-integrity`。

`ContextRef.ref_id` 仍是 canonical `item_id` 或 request-only 的稳定逻辑 alias：普通 request-only ref 的 `ref_id` 通常等于 `contribution_id`，亦可为 producer 声明的 source alias（`source_ref` 元数据入口：registry 以 `contribution_id == ref_id` 为首选匹配，`source_ref` 为具名来源回退），overlay ref 的 `ref_id` 为其 overlay/source alias 并按 role/epoch 匹配；`ref_id` 不是另立的判别字段，不得用它替代 `ref_type`；普通 included request-only 若非 contribution-backed，只通过同 assembly 的 `detail_ref` 与 source manifest 定位正文/detail及其 source revision、length/hash，不要求 contribution identity；included 且 contribution-backed 的 request-only/overlay 才必须用非空 `contribution_id` + `contribution_ordinal` 唯一定位 `contribution_manifest` 的正文/detail、source revision、length/hash 与 ordinal，且 overlay 按矩阵必须 contribution-backed。canonical/tool_set 严禁 contribution_id/ordinal。缺失、重复或 selection kind 与 union tag 不匹配统一返回 `plan-order-integrity`；source/hash mismatch 返回 `source-mismatch`，request-only detail/contribution 不可用返回 `detail-unavailable`；required source 的 omission 直接拒绝 seal/dispatch。

`ref_type` 是本 change 在 plan、snapshot、SQLite assembly ref 和 projector 输入中的唯一序列化判别字段，闭合集合只有 `canonical_item | request_only`；不得持久化 `ref_kind` 或 `request_only` boolean 作为 ContextRef/selection discriminator，也不得把 `item_id`/`contribution_id`/overlay alias 当作第二个判别字段。统一身份字段是 `ref_id`：canonical ref 的 `ref_id` 必须等于 immutable item 的 `item_id`，普通 request-only ref 的 `ref_id` 是通常等于其 `contribution_id`、亦可为 producer 声明 source alias 的稳定逻辑 alias，overlay ref 的 `ref_id` 是其 overlay/source alias。ContextRef显式带`session_id`和`thread_id`；canonical ref的scope是`(session_id, thread_id, item_id)`，request-only draft ref的scope是`(session_id, thread_id, plan_id, ref_id)`。ContextRef不承担assembly binding：draft中`assembly_id`不存在/必须为NULL，只有sealed`ContextSelectionEntry.assembly_id`、`ref_manifest`和detail manifest才建立`(session_id, thread_id, assembly_id)`scope。request-only ref的`detail_ref`在draft中必须为NULL或仅表示待seal的source detail；Saver seal时才解析/物化为`{session_id, thread_id, assembly_id, detail_id}`，并逐字段写入selection/manifest。optional omission的selection ref仍必须保留tag/id，但可作为未解析完整manifest的typed identity stub；其source revision、length、hash、detail_ref可为空，已知值必须与manifest一致，且不得被restore/projector当作可读正文。旧模型若仍使用`ref_kind`/boolean，只能由legacy ingress adapter在边界处归一化，后续composer、storage、snapshot和projector不得继续消费别名。canonical ref必须且只能解析到同一owner thread已提交`item_catalog` item或本次活动视图已冻结的连续尾部 item，写入器提交引用前须确认被引 item 已进入同一提交范围，但该完整解析要求只适用于`included=true`；optional`included=false`的canonical tag/id stub不声称item已可读。request-only ref在unsealed阶段只能解析到同一`(session_id, thread_id, plan_id)`registry；只有`included=true`的sealed entry才解析到该assembly的contribution/detail manifest，并由显式`contribution_id`定位contribution，`included=false` typed identity stub不解析assembly detail/contribution；同一scope内不能以另一类型重复注册。

工具集合使用独立的 `ToolSetRef`，不扩展 `ContextRef.ref_type`：`ContextRef` 的闭合集合仍只有 `canonical_item | request_only`，而 selection 的 `ref` 是一个 tagged union，可为一个 `ContextRef` 或一个 `ToolSetRef`。`ToolSetRef.ref_type=tool_set`仅在`selection_kind=tool_set`时合法，`ref_id`必须解析为同一`(session_id, thread_id, plan_id)`registry中的target-local`tool_set_snapshot_id`；unsealed registry的`assembly_id=NULL`，seal后的selection binding必须带当前`assembly_id`。ToolSetRef/ToolSetSnapshot manifest 必须保存非空 `source_revision`、`tool_set_schema`、`tool_set_schema_version`、`tool_policy_version`、逻辑 `content_length`、恰好一个 `content_hash`、`protection` 和 `availability`；hash/length 覆盖 `{ "tool_set_schema":"tool-set-ref", "tool_set_schema_version":"v1", "tools":<按稳定 tool_id 排序的 schema/config entries>, "tool_policy":<规范 policy>, "tool_policy_version":"v1" }` 的 RFC 8785 JCS UTF-8 bytes，统一使用 `sha256:jcs:v1` content_hash；敏感正文及其内部 hash 只向获准的 reader 提供，默认 history/API 投影脱敏，不生成替代 digest。每个 included tool-set selection entry 必须逐字段等于 `tool_set_manifest[]`，`base_delta_role=none`、不绑定 `contribution_ordinal`，但与其它 entry 共用 assembly 内唯一的 `plan_ordinal`；optional omitted tool-set entry 只保留 `ref_type=tool_set`/`ref_id`、plan ordinal、omission/loss、availability 和可得 identity，manifest 正文字段、detail_ref 与 contribution ordinal 可以为 null/未分配，已知 metadata 必须与 registry 一致且不投影 tools。缺失、重复、类型/selection_kind 不匹配或 manifest 不一致返回 `plan-order-integrity`，source/hash/length/schema/policy version 不一致返回 `source-mismatch`，不可用/无权限返回 `detail-unavailable`。ToolSetRef 只投影到 Provider 的 tools/tool-config；history 仅消费受 visibility 策略允许的 selection metadata/摘要，不生成 canonical message、Turn item 或 request-only 正文。

`ContextSelectionEntry.contribution_id` 是 request-only/overlay contribution 到 `contribution_manifest` 的唯一显式映射：included且contribution-backed时必须非空，且只能解析同一`(session_id, thread_id, plan_id)`registry的一个`contribution_id`；该manifest必须进一步提供正文或最终`detail_ref`、source revision、logical content length、hash token与assembly-bound`contribution_ordinal`。该 entry 的 `contribution_id` 是 manifest 读取的唯一显式键（included 普通 request-only 上 `ref_id` 与之同值属兼容事实）；restore、LangChain/native Provider/Web history必须按selection entry的`contribution_id`读取对应manifest/body，再校验entry与manifest，不得以detail_ref、hash或ordinal反推contribution，也不得把overlay alias当成contribution_id。canonical_history与tool_set entry（包括omitted）的`contribution_id`、`contribution_ordinal`、`detail_ref`必须为NULL；只有omitted request-only/overlay entry可保留已有`contribution_id`，且必须与同一manifest一致，不得新分配contribution_id/ordinal或触发正文/detail读取，没有既有映射则为NULL。

`ContextContribution` 固有就是 request-only contribution：其持久化字段 `request_only` 必须存在且恒为 `true`，只作为 contribution manifest 的不变量，不能用来判别 ContextRef union；缺失或为 `false` 必须拒绝。`ContextRef` 和 selection 仍禁止该 boolean，必须使用 `ref_type=request_only`。`ContextContribution.contribution_kind` 的闭合集合只有 `prompt | overlay_base | overlay_delta | notice`，不存在合法的 `tool_set` contribution。Provider tool definitions 只能通过同一 plan/assembly 的 ToolSetSnapshot/ToolSetRef manifest 绑定；`ContextContribution`、request-only body、`contribution_ordinal` 和普通 ContextRef 都不得代表 tool definitions。遇到 `contribution_kind=tool_set` 必须返回 `contribution-kind-unsupported`，不得转换为 ContextContribution、ToolSetRef 或 Provider tools；未发布旧迁移已退出支持，不保留旧 reader、report／quarantine 或输入例外。

`ContextRequestPlan` 的生命周期和 identity 也属于本结构合同：`create_context_plan`先在owner-thread namespace中创建唯一`plan_id`，状态为`unsealed`；未seal的plan可以登记`refs[]`、`tool_set_refs[]`/`contributions[]`，但必须保持`assembly_id=NULL`、`selection=[]`，因此不产生`ContextSelectionEntry`、`plan_ordinal`或可dispatch的assembly。正式登记的 draft 的规范清单是 `refs[]` 的持久化来源，创建、修订及冷读按包含来源 Thread 的 ContextRef 身份校验唯一性；初始清单与当前草稿相同时可共用同一正文，修订后仍须保留并校验最初的创建输入；canonical ref可被多个plan查询复用，但request-only ref不得跨plan复用。draft ContextRef不解析assembly/detail physical path，新增detail只留在内存ledger或source typed ref。Saver只有在seal preflight通过ContextRef/ToolSetRef/contribution registry manifest的source、length、适用的hash、visibility/protection和顺序校验后，才在同一冻结边界分配thread-local`assembly_id`，生成selection/`plan_ordinal`与assembly-bound`contribution_ordinal`，冻结required request-only body、最终detail_ref与`ContextAssemblySnapshot`，按「按业务边界等待写入」决定何时等待持久化。seal失败不得留下可用assembly、selection或detail binding；原plan仍为`unsealed`，可以修正后重试。`(session_id, thread_id, plan_creation_idempotency_key)`负责plan创建幂等，`(session_id, thread_id, plan_id, seal_idempotency_key)`负责seal幂等；相同preimage返回原identity，不同preimage分别返回`plan-idempotency-conflict`或`assembly-idempotency-conflict`，不得把`plan_id`当成`assembly_id`。跨 owner fork 保留历史plan/ref/detail local ID和原封存scope，由目标本地snapshot binding核验；新目标请求创建当前owner的plan/assembly，不重算历史hash。成功后plan与snapshot保留两个identity，逐字段不可变且一对一；新的selection必须创建新的plan/assembly。未选择任何source的plan只有在已分配assembly后才允许以空`selection` seal，空selection仍属于该assembly scope。

`ContextRef.content_length` 的来源按 selection union 分流：`ref_type=canonical_item` 的 `canonical_history` 来自已提交 `item_catalog.payload_length` 或同一活动尾部不可变 payload 的同口径长度；`ref_type=request_only` 的 request-only/overlay selection 必须来自同一 assembly 的 sealed detail/contribution source manifest；`ToolSetRef.ref_type=tool_set` 的 tool_set selection 必须来自同一 plan/assembly 的 ToolSetSnapshot manifest。三者都不能从 JSONL line offset/length、wire message 长度或当前文件猜测或替代。`ContextRequestPlan.refs[]`、`.tool_set_refs[]`/`.contributions[]`只是source registries，`selection[]`是唯一的顺序、inclusion和loss authority；selection entry只能在对应`(session_id, thread_id, assembly_id)`scope中存在。每个entry必须恰好解析到一个tagged-union source ref：非`tool_set` selection解析到一个`ContextRef`，`selection_kind=tool_set`解析到一个`ToolSetRef`，且同一ref/contribution/tool-set snapshot不得在一个assembly重复选择。所有entry的`ref_type`、`ref_id`、visibility、protection、availability、base/delta role和`source_overlay_epoch`必须逐字段等于对应registry/manifest；`included=true`时核验逻辑`content_length`与稳定身份，只有来源合同明确要求时才核验`source_revision`及`content_hash`，且request-only才强制非空、同assembly的`detail_ref`，contribution-backed entry才强制`contribution_ordinal`。`included=false`仅允许optional omission，仍保留tagged source ref、`plan_ordinal`、`omission_reason`、`loss`、`availability`和可得source identity；source revision、length、hash token、detail_ref、contribution_ordinal可以为null/未分配，已知metadata必须逐字段等于manifest。缺项、重复、union类型/selection_kind不匹配或任意顺序/绑定不一致返回`plan-order-integrity`，canonical或tool-set source不一致返回`source-mismatch`，request-only detail不可用或不一致返回`detail-unavailable`。`selection_kind=tool_set`不得引用`item_catalog`、普通`ContextContribution`正文或ContextRef，ToolSetRef正文只来自tool schema/config manifest及其hash。`ContextAssemblySnapshot`持有seal时selection的不可变副本以及`ref_manifest[]`/`tool_set_manifest[]`；冻结 selection必须以`UNIQUE(session_id, thread_id, assembly_id, plan_ordinal)`、`UNIQUE(session_id, thread_id, assembly_id, ref_type, ref_id)`、`UNIQUE(session_id, thread_id, assembly_id, contribution_id)`和`UNIQUE(session_id, thread_id, assembly_id, contribution_ordinal)`保护一致性，omitted entry不分配detail/contribution ordinal。plan registry还必须以`UNIQUE(session_id, thread_id, plan_id, tool_set_snapshot_id)`防止ToolSetRef重复。`contribution_ordinal`是assembly binding，不是contribution跨assembly的全局属性；同一contribution在不同assembly重新绑定时取得新的ordinal，但同一sealed assembly内不可重写。三种projector和history只能消费该selection副本，不得重新从registry排序或prepend；omitted canonical/request-only/tool_set entry只保留metadata/loss，分别跳过正文、detail和工具定义，不从当前source回退或生成空值。

`ContextContribution.content_hash` 的正文 preimage 固定为 `{ "contribution_kind": <contribution_kind>, "body": <typed body> }` 的 `sha256:jcs:v1` RFC 8785 JCS bytes；draft body 可来自内存 inline typed value 或 typed source ref，sealed manifest 必须从已解析的 body/detail_ref 复核。preimage 不含 identity、ordinal、assembly、时间或 wire role。included contribution ref/selection 统一使用该贡献的内部 content_hash；删除 redacted_stable_digest、thread HMAC 与相关密钥生命周期。sensitive/protection 只控制访问和外部投影，默认 history/API 隐藏敏感正文及内部 hash，不生成替代 token；普通 canonical ref 使用不可变身份，不携带该摘要。

#### Scenario: 自由 metadata 不得改变 contribution 决策

- **WHEN** 两份 contribution 的 typed selection/replacement/source binding 完全相同，仅一个合法 namespaced `extensions` envelope 的 `value` 中包含 `selection_only`、`replaceable_source`、`source_ordinal` 或 overlay alias 等旧控制 key
- **THEN** registry、ledger、seal 和三个 projector 得到相同的注册/选择/替换/顺序结果；顶层旧 `metadata` 控制字段直接 schema error，不能被当作兼容输入

#### Scenario: registry ordinal 在重启和替换后保持单一权威

- **WHEN** 同一 owner thread 登记多个 source，合法 replace 一个未封存 source slot，随后重启并在另一 assembly 选择它们
- **THEN** registry 唯一分配并恢复 `ContextContribution.source_ordinal`，replace 保留 slot 序号；ledger不再分配 fallback，sealed `plan_ordinal`/`contribution_ordinal` 仍分别由 selection/assembly 冻结，不读取扩展或对象遍历顺序

#### Scenario: 统一 selection 被三个读取面复用

- **WHEN** Saver 为同一 active view 生成 LangChain restore、native Provider request 和 Web history projection
- **THEN** 三者读取相同的 `selection[{plan_ordinal, ref}]`；`ContextRef` 负责 canonical/request-only/overlay source，`ToolSetRef` 负责 `selection_kind=tool_set`，并按相同的 `contribution_ordinal` 应用 request-only 与 base→delta overlay。LangChain/native Provider 只能把 ToolSetRef 编码到 tools/tool-config，history 只能保留受策略控制的 ToolSetRef metadata；只能在 wire 编码阶段合并角色，不得改变 selection 或把工具定义变成 message

#### Scenario: 重启后正文与 ordinal 一致

- **WHEN** 进程在冻结的 assembly 已提交后重启，或 `included=true` source file 被覆盖、删除或替换
- **THEN** Saver 依据已提交 ref、length 和适用的来源版本、摘要恢复原正文与 ordinal；缺失/覆盖/错误 source 返回 `source-mismatch` 或 `detail-unavailable`，不发送错误正文，不静默 loss
- **AND** `included=false` 的 optional omission 只恢复 tagged ref、plan ordinal、omission/loss/availability 和可得 identity metadata，不尝试恢复正文或 ordinal，也不把 omission 当作 source mismatch

#### Scenario: contribution-backed request-only ref 唯一定位正文

- **WHEN** 一个 sealed plan 同时包含多个 request-only/overlay contribution，且每个 included selection entry 的 `ref_id` 是其稳定逻辑 alias（普通 request-only 通常等于 `contribution_id`，overlay 为 overlay alias）
- **THEN** 每个 entry 通过非空 `contribution_id` 唯一解析到同一 `(session_id, thread_id, plan_id)` 的 `contribution_manifest`，再由该 manifest 定位正文或最终 `detail_ref`、source revision、逻辑 length、hash token 与 `contribution_ordinal`
- **AND** restore、LangChain/native Provider 和 Web history 按 `plan_ordinal` 读取同一 entry/manifest mapping；缺失、重复、ref/contribution 不一致或 ordinal/body/hash 不匹配返回 `plan-order-integrity`、`source-mismatch` 或 `detail-unavailable`，不得按 `ContextRef.ref_id`、detail_ref、hash 或 ordinal 猜测另一条 contribution
- **AND** canonical_history/tool_set entry（包括 omitted）的 `contribution_id`、`contribution_ordinal`、`detail_ref` 必须为空；只有 omitted request-only/overlay entry 即使保留已有 `contribution_id` 也只校验同一 manifest identity，不新分配 contribution_id/ordinal，不读取正文/detail；没有既有映射则为 NULL

### Requirement: 历史 view 变化与运行时 source 变化必须独立重协调

系统 SHALL 将一次运行时上下文表示为相互独立的 `history_view_revision`、`source_overlay_epoch`、source revision set、`ToolSetSnapshot`/Provider-projector assembly policy snapshot、`prefix_epoch`/reason 和 assembly identity。rewind、replay、fork、checkpoint restore、compaction、source edit、skill/environment 变化、tool schema/可见性/执行policy变化以及附件上下文可用性变化等会影响有效上下文的操作，必须在下一次 Provider dispatch 前通过统一的 `ContextReconciliation` 比较当前执行最近实际采用的冻结 snapshot 与当前状态，冷恢复只使用可信提交范围内可核实的事实，并生成明确 outcome：`history_view_changed`、`overlay_reused`、`delta_appended`、`overlay_materialized` 或 `overlay_invalid`。首次组装、有可见缺口且无法恢复原来源基线的新请求、实际 compaction、rewind 重建和 ToolSet hard rebase 可建立来源/root 重建 epoch；实际模型路由选择不同 profile 时可建立 `provider_changed` epoch，仅重投影冻结内容，不刷新来源或重编 root。通知结清不改变已派发的历史前缀或开启新 epoch，其它变化必须保留旧 wire bytes 并尾部追加或显式失败。source/ToolSet/Provider-projector assembly policy变化不得伪装成普通history message或隐式创建Turn。Gateway federation operation policy明确排除在该表示与reconciliation之外：它不修改ToolSet、assembly或prefix，只在discovery/send/read/wait/transit等实际操作边界读取最新revision。reconciliation未完成或返回invalid时不得发起Provider request。

#### Scenario: rewind 创建显式重建 epoch

- **WHEN** rewind 隐藏canonical history尾部并重建active view
- **THEN** rewind事务推进`history_view_revision`并登记pending rewind transition；下一次model-call preparation才从冻结的Registry activation snapshot取得published revision并原子seal首个`epoch_reason=rewind`assembly，保留tracked registration但最新source revision已移出view时在同一事务持久化恢复事实；`root_eligible`可合并新root，`tail_only`仍独立user-role；snapshot/untracked不恢复且不读当前源

#### Scenario: 被 rewind 隐藏的 delta 不跨 cutoff 复活

- **WHEN** rewind 后A→B ambient delta不再属于active view，而registration仍为tracked
- **THEN** reconciliation用冻结的Registry activation snapshot中published revision恢复有效source状态；仅合法新epoch中`root_eligible`可合并新root，`tail_only`为独立user-role item；旧A→B只保留lineage/audit且不重新进入active plan。snapshot/untracked不恢复，不得读取当前文件补造revision

#### Scenario: 非文本上下文变化使用同一重协调边界

- **WHEN** Provider直接工具/信封schema、内部扩展target目录、环境状态、附件权限或 provider/projector capability 发生变化
- **THEN** 普通source与扩展工具指引变化只追加独立user-role delta；仅Provider可见ToolSet有效变化在safe boundary执行hard rebase，内部target目录变动不改变ToolSetRef/epoch；实际路由选择不同 Provider profile 时仅重投影冻结内容并封存 `provider_changed` epoch；其它会破坏已提交 wire prefix 的未授权 policy/profile 变化显式失败。assembly记录变化原因和必要的来源摘要，不把这些变化追加为真实用户/assistant history，也不在非法边界物化overlay

#### Scenario: 重协调失败阻止请求

- **WHEN** 要求恢复原冻结输入时 history view 已切换但 source revision、ToolSet assembly policy 或所需 detail 无法与上一份 snapshot 对齐
- **THEN** 系统返回 `overlay_invalid` 或对应 mismatch/detail-unavailable，保留旧 assembly 和 canonical history，不使用未重协调的混合上下文发起 Provider request

### Requirement: Canonical item 具有稳定身份和语义顺序

`CanonicalItemRecord.status` 完整枚举固定为 `completed | partial | incomplete | cancelled | failed | unknown`，六者在 JSONL 中都表示终态；`completed` 表示 semantic item 的声明 payload 已完整收敛并可按 schema 正常投影，`partial` 表示截至中断/停止边界已持久化的完整 payload 快照但尚未达到正常语义完成边界；二者都只能写成一个 immutable JSONL item，不能把已提交的 `partial` 原地改成 `completed`。`open`、`active`、`running`、`draft` 和 `completed_empty` 只允许出现在内存 draft 或 assembly/Turn/control state，不能写入 canonical item。ItemDraft 只能从内部 `draft` 转移到上述六个终态之一；item 写入后不得更新、删除、覆盖、插入重排或改变 status。retry、resume、纠错必须追加新的 item identity，并用 `retry_of`/`resumes`/`supersedes` 关系连接旧 item；没有稳定 payload 的崩溃 draft 只能通过 control outcome 记录 execution lost，不能补造 `status=unknown` item。非 `completed` item 不得作为正常 final response；tool result 的已提交 payload 如果外部执行结果未确认，必须在其 typed payload 内使用 `tool_outcome=unknown` marker，且不可作为成功 replay input。`tool_outcome` 不是 `CanonicalItemRecord.status`，执行/控制记录的 outcome 也不得引入带 outcome 前缀的 unknown 状态别名。

系统 SHALL 将用户输入、非用户任务输入、assistant 输出、reasoning、tool call、tool result、需要持久化的 runtime notice、压缩摘要和未知 Provider 扩展表达为带 schema version 的 `CanonicalItemRecord`。格式5的必填核心字段必须非空且同时存在：`format_version=5`、`record_type=item`、`item_sequence`、`item_id`、`semantic_kind`、`payload_kind`、`status`、`producer_ref`、`payload`、`created_at` 和 `extensions`；其中 `extensions` 至少是空 object，`producer_ref` 是单一完整 payload producer，`payload` 必须与 `payload_kind` 匹配。`turn_id`、`turn_scope`、`message_group_id`、`projection_group`、`projection_identity`、`tool_result_evidence`、`source_manifest` 和 `wire_role` 是按语义可空/可省略的 typed 关联或投影字段，不得被 reader 当成隐含默认值；格式5 item-line 禁止通用 `metadata` 顶层字段。`semantic_kind` MUST 使用固定枚举 `user_input | task_input | assistant_output | reasoning | tool_call | tool_result | runtime_notice | compaction_summary | attachment | extension`，`payload_kind` MUST 使用完整枚举 `text | structured_content | tool_call | tool_result | summary | attachment_ref | opaque | extension`。不得同时使用含义重叠的通用 `kind` 作为 canonical 语义字段。`assistant_text` 和 `final_response` 是 projection，不是 `semantic_kind` 枚举值。只对当前请求生效的静态或动态 system context 不得因为最终使用了 system/developer wire role 就自动成为 canonical item。

`ProjectionGroup(ordinal,size,content_form)` 的 `content_form` 只能为 `str|list`；它在明确 `message_group_id` 下记录真实消息，要求 `size>=1`；单成员在自身payload不能表达原 `str|list` 形态时同样用它保留（如一次纯工具调用的空数组正文），避免还原为空字符串；已有独立流式block不强制补成完整消息组。多成员的 ordinal 从0连续覆盖至size-1，整组 owner、Turn／execution、producer 和原消息来源一致。组末 anchor 可以是该真实消息的最后一个 assistant_output、reasoning 或 tool_call 等合法语义成员，不以“末项必须为 tool_call”限制普通 assistant 消息。分组仅为原消息协议还原，不是另一份展示／选择集合；消息级 usage、终止原因和 message identity 按唯一归属保存，不能复制到所有成员重复计量。

`ItemProjectionIdentity` 中确有用途的原消息、ModelCall、Provider block／part 来源、`ToolResultEvidence` 的调用／回执身份和确认状态、`ItemSourceManifest` 的修订与保护状态 MUST 按 typed schema 校验；Provider part 不成为通用历史、操作或阅读锚点。缺身份时不得按正文、时间、邻接、item_id 或扩展猜测。`extensions` 继续只接受 namespaced versioned envelope，核心归属、选择、配对、确认、恢复与安全决策不得读取自由扩展 value；需要新决策时先更新唯一 typed 核心合同。正常 reader 只处理当前格式；已支持来源的转换归原离线 owner，不增加 metadata 双读、Part 别名或自动修复。

`turn_scope=turn_root` 必须有非空 `turn_id`，且只能用于该 Turn 唯一的 `user_input` 或 `task_input` 根；有非空 `turn_id` 的普通 Turn item 必须使用 `turn_scope=turn_member`。反向地，任何非空 `turn_id` 都必须配合 `turn_root` 或 `turn_member`，不得出现 `turn_id != NULL` 且 `turn_scope=NULL`。`turn_scope=ambient` 或 `turn_scope=pending_next_turn` 必须 `turn_id=NULL`，不得进入普通 Turn member/root 集合；持久化的 pending runtime notice 必须是 `semantic_kind=runtime_notice` 且 `turn_scope=pending_next_turn`，request-only notice 不产生 CanonicalItemRecord。若 `turn_id`、`turn_scope`、`message_group_id` 均为 null，item 不属于任何 Turn，reader 不得从相邻 item、wire role 或 message group 推断归属；`message_group_id` 非空也不能改变 root/member/ambient 约束。

`payload_kind` 的完整枚举固定为 `text`、`structured_content`、`tool_call`、`tool_result`、`summary`、`attachment_ref`、`opaque` 和 `extension`：分别表示精确 Unicode 文本、已知 schema 的 JSON object/array、规范化工具调用、规范化工具结果、摘要结构、稳定附件引用、显式编码的不可解释/受保护值和扩展 envelope。`opaque` 必须带非空 encoding、value、provider 或 wire type、schema version；`extension` 必须带非空字符串 `extension_schema` 与 `extension_version`，其中 schema 是稳定 namespaced identifier、version 是该 schema 的显式版本值，另有 value 和 protection/encoding metadata。`semantic_kind=extension` 只能使用 `extension|opaque`；其它 semantic/payload 组合必须经过固定 compatibility table。当前 reader 遇未知 payload kind、缺 schema/version、非法 shape 或不支持的组合必须返回 format/schema recovery error，已确认格式内的单项错误由历史读取方按局部缺失规则处理，不得静默降级为空 payload、普通文本或 opaque；已知 extension 但无 handler 时可以保留 immutable raw/offset 并标记 unsupported，但不能进入普通 context，必要来源则返回 `extension-unsupported`。

下表就是本 change 的唯一 semantic/payload/status compatibility matrix；它不是示意列表。每个 `semantic_kind` 的允许 payload、status 和 marker 规则均以表为准，未列出的组合一律在 JSONL durability barrier 前以 `item-schema-incompatible` 拒绝：

| `semantic_kind` | 允许的 `payload_kind` | 允许的 item `status` | 额外 marker/约束 |
|---|---|---|---|
| `user_input` | `text`, `structured_content` | `completed` | `turn_root` 必须是唯一 user root；不得有 `tool_outcome` |
| `task_input` | `structured_content` | `completed` | 仅作为非用户独立任务的唯一 `turn_root`；带冻结来源和安全展示部分 |
| `assistant_output` | `text`, `structured_content` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 只有 `completed` 可参与 finalization；不得有 `tool_outcome` |
| `reasoning` | `text`, `summary`, `opaque`, `extension` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | `opaque`/`extension` 必须有 protection/encoding metadata；不得作为 final item |
| `tool_call` | `tool_call`, `structured_content` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 必须有 tool invocation/call identity；不得用 `tool_outcome` 表示 call status |
| `tool_result` | `text`, `structured_content`, `tool_result`, `opaque`, `extension` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | text 的 call/result identity 与确认状态必须在 typed `tool_result_evidence`，其它 payload 按自身 typed schema 保存；未确认结果必须改用可承载 `tool_outcome=unknown` 的 typed payload，不能选 text；其它 status 只能省略 marker 或使用 `unknown`；只有 `status=completed` 且 `tool_outcome=success` 才可 replay |
| `runtime_notice` | `text`, `structured_content`, `opaque`, `extension` | `completed` | pending notice 必须使用 `pending_next_turn` 或 `ambient` scope；append 失败由 control outcome 记录，不补造 item；不得有 `tool_outcome` |
| `compaction_summary` | `summary`, `structured_content` | `completed` | 必须绑定 compaction/view revision；失败由 control outcome 记录，不补造 item；不得有 `tool_outcome` |
| `attachment` | `attachment_ref` | `completed` | payload 必须含稳定 ref、长度和 hash/availability；不得有 `tool_outcome` |
| `extension` | `extension`, `opaque` | `completed`, `partial`, `incomplete`, `cancelled`, `failed`, `unknown` | 必须有非空 `extension_schema`/`extension_version` 和 protection metadata；自定义 outcome 只能是 namespaced 字段，核心不得解释 |

item `status` 只描述单个 canonical payload 的持久化/语义完成事实；`ExecutionRecord`、`ModelCallRecord`、assembly、storage commit 和控制记录的结果字段固定命名为 `outcome`，其值只能是独立的 `ControlOutcome=completed|completed_empty|failed|interrupted|cancelled|execution_lost|unknown`，不得把 `ControlOutcome` 值写入 item status，也不得把 item 的 `unknown` 推导成 execution lost。`tool_outcome=success|failure|cancelled|unknown` 仅是 `tool_result` typed payload 的额外结果 marker；它不能出现在其它 semantic kind，也不能替代控制记录的 `outcome`。非法的 semantic/payload/status/marker 组合不写 JSONL、不写 catalog、不推进 offset；未知 semantic/payload kind 或非 namespaced marker 进入 format/schema recovery error，不能降级成 `opaque`、`unknown` 或普通文本。

#### Scenario: 混合模型输出保持 item 顺序

- **WHEN** 一次模型输出依次产生 reasoning、assistant output text 和 tool call
- **THEN** canonical history 保留可定位的 `reasoning`、`assistant_output` 和 `tool_call` item 及其相对顺序，历史 `assistant_text` 只作为 assistant output 的文本 projection，tool call 不被压入文本，reasoning 不被拼接为普通文本

#### Scenario: 重试不会复用错误的 item 身份

- **WHEN** 同一个 Turn 因业务校验重新发起第二次 model call
- **THEN** 第二次 call 使用新的 source/model-call identity 和新的 item identity，旧 call 的 item 保持不可变并可被 projection 标记为 intermediate 或 superseded

### Requirement: Rollout JSONL 是不可变 item 事实日志

当前格式5的 `rollout.jsonl` MUST be append-only：每行只能保存一个完整且已终态化的 `CanonicalItemRecord`，已提交行的 UTF-8 字节范围、`item_sequence`、payload、status 和适用的业务证据 不得更新、删除、覆盖、插入或重排。JSONL 行先完成 durability barrier，再由 SQLite `storage_commits`/`item_catalog` 宣布可见；只有 committed offset 内且有对应 catalog/commit 的行可被 reader 使用。已写但未提交的尾部只能回收或隔离，不能被 reader 推断为事实；修正、retry、resume 或 supersede 只能追加新的 item identity 和显式 relation。`ItemDraft` 的非终态不写 JSONL，不得为了补齐工具组、组大小或显示空层新造空占位 Item；已有真实空消息沿原写入合同保存，completed_empty 仍由控制状态表达，不创建合成 final。

新格式 rollout MUST 以一条 JSONL 记录表达一个已经终态化的语义 item，而不是以 raw provider chunk 或完整 LangChain message 作为唯一持久化单元。每条记录 MUST 包含 `item_id`、`item_sequence`、`semantic_kind`、`payload_kind`、status、payload、`producer_ref` 和可恢复的 format version；SQLite 只能保存 offset、索引、context view、checkpoint 和派生 projection，不得成为 item 正文的第二事实源。

#### Scenario: 正常 item 提交

- **WHEN** 一个 `assistant_output` 或 `tool_result` item 完成并提交
- **THEN** rollout.jsonl 追加一条独立 item 记录，reader 可以仅凭该记录恢复其 payload 和 identity；历史需要的 `assistant_text` 从 assistant_output Item 派生

#### Scenario: partial 与 completed 的终态语义

- **WHEN** 一个 item 在正常 semantic boundary 前被用户中断，或在正常 boundary 收到完整 payload
- **THEN** 前者只追加一个 `status=partial` 的 immutable JSONL item，后者只追加一个 `status=completed` 的 immutable JSONL item；两者都不再更新旧行，只有 `completed` item 才能参与正常 finalization
- **AND** 后续继续生成、重试或纠错必须追加新 `item_id` 并通过 relation 连接，不能把 partial 行改写为 completed

#### Scenario: raw chunk 不直接成为历史 item

- **WHEN** Provider 将一个文本 block 分成多个网络 chunk
- **THEN** 网络 chunk 可以产生实时 delta，但 canonical rollout 只保存对应语义 item 的终态或明确 partial 终态，不为每个 chunk 追加一条历史 item

### Requirement: SQLite item 索引按用途分层

系统 SHALL 为每个已提交 canonical item 建立最小 catalog 定位记录，至少包含 item identity、物理顺序、`semantic_kind`/`payload_kind`、status、Turn/group 关联、JSONL offset/length、commit identity 和基本 visibility。request-only reference 不得进入 canonical item catalog 或占用 canonical item sequence；如需精确重放，只能在有界的 assembly/plan detail store 中保留。更重的来源关系、文本/summary projection、tool/reasoning detail 和 middleware assembly metadata MUST 按 item 的用途按需建立；仅当 item 或其 content part 被声明为持久化操作边界时才建立 durable rewind/compaction/fork anchor。未被历史、上下文或操作使用的 canonical item 可以只有最小 catalog 和受保护 reference，不得因此影响 rollout 恢复完整性。Context view membership 的逻辑顺序 MUST 与 rollout 物理 `item_sequence` 分开表达，Turn root MUST 通过 `root_input_item_id` 定位而不是扫描 semantic/wire role。Turn内可展开逻辑Item还 MUST通过`(turn_id, logical_item_ordinal)`显式索引item/part identity和相邻elapsed；`first_item_sequence`/`last_item_sequence`只能作为诊断存储坐标，不能代表连续membership或用于计算`item_count`。

#### Scenario: 普通 assistant output 的索引

- **WHEN** 一个 `assistant_output` item 已提交但只需要参与 Turn summary
- **THEN** SQLite 至少能定位该 item、核对行身份、类型与正文长度并生成 `assistant_text` projection，但不强制为它建立完整 middleware detail 或 operation anchor

#### Scenario: tool item 的按需详情索引

- **WHEN** 一个 tool call item 需要支持显式详情、tool result 关联和重放审计
- **THEN** SQLite 为其建立 tool relation、受限参数/结果 projection 和 provenance reference；默认 summary 仍可只读取名称与状态

#### Scenario: 不进入当前上下文的内部 item

- **WHEN** 一个内部诊断或 provider opaque item 不属于 active context，也不提供用户详情
- **THEN** 它仍有最小 catalog/offset 以供恢复和审计，但不进入普通 context plan、Turn projection 或默认 API payload

#### Scenario: 动态 request-only context 不占 canonical 索引

- **WHEN** skill 说明或环境快照只为一次 model call 提供 system/developer context
- **THEN** 系统只在 assembly/plan metadata 中记录其 request-only reference、来源和 hash，不创建 canonical item catalog 行，不占用 canonical item sequence，也不参与 rewind/fork view

### Requirement: 上下文标记复用封存内容和精确正文引用

用于历史标记的 canonical 提示和 request-only 文本贡献 SHALL 复用原不可变内容及封存 owner，保留对应身份、可用性、长度、适用的独立来源版本与摘要及实际 assembly 归属，在原正文仍留存时提供精确读取；默认元数据不包含正文摘要。来源贡献 MUST 不因展示而变成 canonical Item。完整组装验证归封存边界；标记暖读只核历史 scope／view 及索引引用，正文读取只核目标及所读依赖，不恢复全部 assembly 或审计全部历史。仍被引用的正文 SHALL 由既有 owner 按请求保留规则管理，退役后仍显示原派发坐标和来源版本；来源配置更新、插件卸载和进程重启不得使其改为读取当前版本。有界请求日志 MUST 不成为冻结正文的唯一事实源。

内部注入即使以 user/human role 或同一用户消息的片段承载，也 SHALL 保留能单独定位该冻结片段的结构化来源引用；展示角色不得使其丢失。打断提示 SHALL 保留产生事件／旧 execution 与后续实际消费请求的关系，展示锚点 MUST 遵守 `context-history-markers` 的封存选择与历史视图顺序，不得改写上述归属或重排实际 Provider 输入。

#### Scenario: 内部用户角色注入与用户原文分别查看
- **WHEN** 一次真实请求同时包含 U1 用户原文及隐藏的内部 user/human 注入片段
- **THEN** 历史正常展示 U1，标记元数据指向独立可定位的冻结内部片段；接受查看只返回该片段，不以整条拼接用户输入冒充注入正文，也不由前端解析标签推导片段

#### Scenario: 打断提示产生与消费分离
- **WHEN** 旧 execution 产生 pending 打断提示，后续 U2 请求在 U2 原文之前实际选入该提示并派发
- **THEN** 冻结引用保留该次打断来源及后续消费关系，历史与实时使用 U2 前的展示锚点，不将提示归为 U2 用户原文或伪造新的 Turn

#### Scenario: 来源修改后的历史查看
- **WHEN** System Prompt revision A 已封存并派发，之后配置变为 B，后端重启，A 的正文仍留存
- **THEN** 用户查看 A 的标记仍读取封存 A，元数据查询不读 A 正文，定点查看不加载其它贡献

#### Scenario: 重复内容复用既有存储
- **WHEN** 多个 assembly 使用相同冻结内容
- **THEN** 沿既有内容去重复用存储，各 assembly 保留独立选择与顺序绑定，不创建聊天专用快照或可变配置副本

#### Scenario: 历史材料缺失或已退役
- **WHEN** 既有记录没有可读的冻结正文，或原正文已被 owner 回收
- **THEN** 返回明确不可用，不自动读取当前文件、回放请求、重建用户数据或从截断日志伪造全文

### Requirement: 当前语义 Item 格式使用唯一版本闸门

系统 SHALL 同时核验SQLite的rollout_format_version与JSONL的format_version，仅接受格式5。旧格式、未知或混合版本及明确的 manifest／envelope 版本冲突均拒绝。已确认当前格式和可信提交范围内单行损坏按局部缺失规则隔离。不得根据角色／字段猜格式，不使用旧reader、不自动改写或回退为空历史。已退出的v1→v2转换、专用staging及历史物化分支 MUST 删除，不冻结旧writer。

#### Scenario: 旧格式保留原件并明确拒绝
- **WHEN** history、checkpoint、Provider或fork通过正常读取入口打开旧 canonical 格式
- **THEN** 返回unsupported_rollout_format_version并说明实际与期望版本，原件不被覆盖、转换或清理，不引导用户运行已退出的命令
