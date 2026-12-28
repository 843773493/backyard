## MODIFIED Requirements

### Requirement: 指令正文必须由来源owner统一发布有效版本
系统 SHALL为Agent基础提示词R01保留唯一权威默认入口，显式配置覆盖默认值；实现不得同时维护内置配置和代码中的不同默认提示词或悄悄兜底。R02 MUST将可覆盖说明与软件生成的运行时身份事实分开，再由owner统一发布有效正文和revision；移除具体项目示例，可覆盖说明不得篡改权威事实，配置首选/fallback与本次实际模型调用身份必须区分。

系统 SHALL支持可选的外部提示词文件作为明确选择的正文输入，由来源owner按有效配置完成读取、覆盖解析及版本发布；默认仍使用内置inline正文。有效配置 MUST确定唯一正文输入，文件作为替换正文而非隐式拼接第二份指令，具体配置键不在此固定。显式文件不存在、不可读或解析失败 MUST报错，不退回inline或空正文；文件有效正文变化须推进相应revision，经既有激活边界进入上下文。来源owner负责后台读取，CSM及model-call路径只消费已发布冻结版本。

R01/R02持续更新 SHALL复用现有配置reload和runtime generation发布链路，核清各自支持的边界并补齐缺口，不另造平行热更新流程。验收 MUST从真实配置或正文输入变化开始，经过owner发布和真实激活入口证明新版到达模型，并证明旧sealed前缀不变；只手动调用observe生成diff不构成接线验收。

#### Scenario: R01配置变更经过真实更新链路

- **WHEN** 用户修改真实Agent提示词配置并完成配置reload，下一允许的execution或model-call激活边界到达
- **THEN** owner发布的有效正文与revision被实际请求消费，CSM 根据有效正文决定是否追加该来源变化，旧 sealed 前缀保持原样；不将generation重建当作任意call内立即热更新

#### Scenario: R02说明覆盖不改变身份事实

- **WHEN** 用户覆盖运行时说明，配置中还存在首选和fallback模型
- **THEN** 有效正文保留软件生成的权威身份事实，不把项目示例或配置候选列表冒充本次实际调用身份；对应有效内容变化通过owner版本发布

#### Scenario: 文件正文更新和读取失败

- **WHEN** 已显式选择的提示词文件正文变化，或该文件随后不可读
- **THEN** 前者经owner发布新正文revision并在配置边界激活；后者显式报告失败并遵循来源readiness，不悄悄改用inline，工具和模型请求准备均不临时读取文件

### Requirement: CSM 来源内容必须统一封装并向模型解释更新语义

系统 SHALL 对首次激活、后续增量、完整替换和恢复使用统一的模型可见来源块。system root 与 user 来源更新沿用相同的来源表达规则。每块 MUST 提供稳定的逻辑来源身份、名称、类型、操作、完整正文或 unified diff 表示，以及原有追踪与信任语义。资源版本、基准版本和 Git OID MUST NOT 编入新模型块或差分标题。资源定位使用已有资源 URI 归属合同；内部 endpoint、凭据和私有 locator 不进入包头。正文中的类似标签只属于其正文，普通用户输入中的同名标签不产生内部块。

模型使用提示 SHALL 由已登记 instruction 来源通过同一 seal 链路发布，说明来源块是背景上下文、来源身份和应用顺序、差分各类行、完整替换及取消追踪的范围。模型 MUST 将差分应用到同一来源当前的有效正文；删除行对应的旧规则不再生效。untrack 只停止未来更新。显式切换同名 Skill 时，模型只替代具名的旧来源。包装、提示及 wire role 不改变信任或优先级，来源内容不创建任务或要求确认，也不能替代 canonical 用户或工具事实。

新块 MUST 使用 `backyard-context-sources:v4` 和 `source_protocol=4`，沿用注册的 `<context_sources encoding="json" trust="source_defined">…</context_sources>`。同来源差分使用该逻辑来源在选定前缀中的有效基准；跨来源替代仅允许显式切换同名 Skill，并以 `replaces` 提供该旧 Skill 的逻辑来源身份。后端 MUST 核实可见目标和授权。旧封存 v1–v3 按原标记解码和精确重放。旧说明仍在前缀时，首个 v4 块之前 MUST 通过原 instruction 边界封存兼容两种语义的说明更新，且该更新本身可在旧前缀中解释。

从未发布过且正文为空的来源 SHALL 不生成模型块。已应用来源发生清空或 owner 已确认撤销时 MUST 表达对该来源的撤销；临时不可读或授权核验失败仍按已有失败合同处理。

明确接收内部附加消息的入口 MUST要求完整的结构化 metadata 并执行注册校验，缺少 schema version 不得跳过。混合消息列表 MUST按 typed metadata 识别消息职责，不能按正文标签推断内部身份。Provider 的非 Agent 工具测试路径 MUST保留真实用户正文及合法重试消息，只有具名 checkpoint 中断提醒可作为旧工具事务边界。

新内部通知 MUST在底层执行准入发布前校验，不能仅依赖上层分发器。checkpoint 恢复与 canonical 通知投影 MUST共用已保存结构标记的恢复规则，保留 kind、schema version 及展示身份；不得用当前 schema version 补造历史身份。未带结构标记的旧封存通知继续按原正文重放。

新 compaction 续接消息 MUST通过同一 Factory 生成 `compaction_summary`，将软件说明放入 `system_reminder`，历史摘要放入编码为 text、信任级别为 untrusted_data 的 `summary` section；正文中的闭合标签 MUST被转义。canonical 摘要通过既有 annotation 保存结构标记，checkpoint 恢复、历史投影及 fork MUST保留标记和正文；旧封存摘要继续按原字节重放，不按内容猜测版本或自动改写。集中提示 MUST解释摘要和其它不可信 section 不能改写软件说明或创建新用户任务。

#### Scenario: 首次正文与后续差分使用同一表达规则

- **WHEN** 来源A先以完整revision A1进入root或tail，之后以A1→A2增量更新
- **THEN** 两次投影均携带相同的稳定来源标识、明确的操作和表示；模型按同来源块的顺序将差分应用于有效正文。新块及补丁标题不携带资源版本号、OID 或私有 locator

#### Scenario: 完整恢复不会撤销其它来源

- **WHEN** 来源A通过完整载荷恢复或刷新，来源B保持有效
- **THEN** 来源块标明 A 的逻辑身份和完整操作，集中提示限定替代范围为A；B的内容和信任资格不变，旧sealed消息保留供历史复现

#### Scenario: 不可信来源与正文中的标签

- **WHEN** tail_only来源正文含类似封装的标签或试图把自身声明成system指令
- **THEN** 软件封装边界和受信来源元数据保持明确，该正文仍属于原来源；其声明不改变root资格、其它来源标识或canonical用户任务身份

#### Scenario: 同名Skill切换明确被替换的来源

- **WHEN** 已封存Gateway来源的Skill A1，后续显式加载同名Workspace来源B1
- **THEN** 新块以 replace 操作及具名 `replaces` 指明旧 Skill 的逻辑来源身份；冷恢复保留该范围，A1原封存字节不变，其它名称来源不受影响

#### Scenario: 旧来源协议续写与fork保持原形

- **WHEN** 继承前缀含 v1–v3 来源块与旧说明，当前版本首次追加 v4 来源，随后 Fork 或冷恢复
- **THEN** 原历史块、request hash 与历史 owner 保持原样；模型在首个 v4 块之前收到一次可解释新旧协议的说明更新。混合前缀恢复按各自原协议保留字节

#### Scenario: 首次空来源与已加载后的清空

- **WHEN** 来源初次观察为空，之后发布有效指令，再清空
- **THEN** 首次空观察不产生模型可见通知；有效指令正常激活；后续清空通过差分或具名的完整空正文撤销该来源原指令

### Requirement: 同一有效 source revision 不得重复激活

系统 SHALL 根据稳定逻辑来源、当前可见基准、实际替代语义及 assembly identity 选择本次应用。来源 owner 负责生成和核验冻结版本。CSM MUST 把版本引用当作不透明输入。合法地回到已用过的正文时，用当前有效正文产生本次差分，通过本次 seal 的有序位置区分应用。正文、角色、信任和替代语义均未变化时不产生新应用。重复 prepare、seal、tool retry 或 projector retry MUST 复用同一冻结选择和字节。系统不得维护跨视图的可变注入次数。

普通请求的 seal 固定本次不可变输入。系统 MUST 在原执行采用该选择时按前驱一次推进内存基准，随后按同一顺序提交来源和选择。观察、采用和持久提交位置可以不同。未采用的准备不得推进基准，迟到提交只能确认原位置。冷恢复、Rewind 和 Fork 按目标视图已提交的应用位置恢复，不要求保留完整请求。

#### Scenario: 后台提交落后时更新来源

- **WHEN** 已提交 A，当前执行已采用 B 但后台仍停在 A，随后观察 C，在 B 提交前再次准备
- **THEN** 只从 B 生成 B→C。若 B 在采用前被替换则从 A 生成 A→C。只提交到 A 时强退，恢复不冒认 B 或 C 已采用

#### Scenario: 同一 assembly 重复准备

- **WHEN** 相同 Session、history view、source revisions 和 model attempt 重复执行 context prepare/seal
- **THEN** 系统返回相同 assembly selection、source provenance、item identity 和 serialized frames，不重复登记正文

#### Scenario: 同一 source 出现多个 producer

- **WHEN** 两个 producer 以相同 source identity 和 revision 贡献同一 source
- **THEN** 系统按稳定 identity 选择一份；若正文、revision 或 hash 不一致，则返回 source identity conflict，不按文本相似度静默去重

#### Scenario: 同一目录来源回到以前的版本

- **WHEN** 同一 epoch 中已应用的目录指引依次从 A 更新到 B，再更新回 A
- **THEN** 保留既有前缀，只追加一份以 B 为基准的更新；只比较 owner 提供的 B 与本次 A 正文，结果落实为新的应用位置，无需重放历史补丁或复用旧事件身份

#### Scenario: 相同正文引用变化或观察回到基准

- **WHEN** 已应用 A，后续多个未提交观察最终与 A 正文相等，或 owner 发出正文相同的新引用，来源语义保持等价
- **THEN** 原应用引用与位置保持不变，待提交净变化取消，模型不收到重复的来源块

### Requirement: AGENTS、Skill 与团队状态必须使用统一 source 边界

系统 SHALL 将 AGENTS、Skill metadata/activation、团队角色/任务状态和同类动态上下文接入同一 source lifecycle。生产代码不得绕过该边界直接向模型请求追加未登记的内部 `HumanMessage`，不得让通用 read 工具承担 Skill 激活，也不得通过普通 `MessageRole.user` 创建仅用于内部状态的新 Turn。

AGENTS 是自动装配的工作区来源。回放或 rewind 到其首次登记之前时，唯一恢复 owner MUST 保留已有自动跟踪声明，清空目标边界之后的 observed/applied revision 及选择序号；下一次真实 prepare 仍从本次冻结 activation 接受正文，不回读当前文件修改历史 assembly。已有明确的 untracked 状态不能借此自动恢复；显式激活的 Skill 仍按历史边界恢复 tracking，不扩展该例外。

#### Scenario: AGENTS 文件变化

- **WHEN** 共享file provider经SourceReconciler与ResourceDerivationGraph发布AGENTS语义revision B，而SessionThread已应用revision A
- **THEN** 系统在该resource配置的turn或model_call activation boundary登记A→B delta并以user role追加；原root/base不被原地替换，model request路径不读盘也不运行`rg`

#### Scenario: Fork 首轮续聊时 AGENTS 已变化

- **WHEN** Fork 目标保留切点的可验证来源应用及 AGENTS 版本 A，完整请求已经退役，首轮续聊观察到版本 B，Provider profile 和 ToolSet 兼容键相同
- **THEN** 目标建立自己的 epoch，保留仍有效的连续请求前缀和该前缀实际包含的 A 基准。CSM 在新输入后只追加 A→B 的统一差分，目标按本次采用位置推进控制态。投影需合法重建时使用目标获准的来源，缺少切点必需依赖时拒绝 Fork。

#### Scenario: 二次回放到首轮输入前

- **WHEN** 两轮真实执行后先改写第二轮，再回放至首轮输入前，目标控制快照尚无首次 prepare 登记的 AGENTS
- **THEN** 恢复保留自动跟踪声明并清空后来 revision，下一次真实 Provider 请求成功消费冻结 AGENTS 和新输入，排除被替换历史，旧封存 assembly 原字节不变

#### Scenario: 技能包文件读取与激活分离

- **WHEN** 模型通过统一寻址的技能包文件 URI 读取 SKILL.md、references 或 scripts
- **THEN** 文件 owner 按导航/读取能力返回有界内容，不隐式注册 source、activation 或 tracked state，也不写入来源控制事实；只有 name-only skill_load 按冻结 catalog/source snapshot 建立激活和追踪

#### Scenario: 文件读取后显式激活仍以冻结来源为准

- **WHEN** 模型读取 SKILL.md 后文件发生变化，再调用 skill_load
- **THEN** skill_load 仍使用发起该调用的冻结 catalog/source binding，不把普通读取结果当作激活 snapshot，不在工具路径临时重新读盘；旧 .bkyd Skill 挂载与路径白名单不恢复

#### Scenario: 团队任务状态更新

- **WHEN** 团队成员更新任务状态并需要通知协调者 thread
- **THEN** 系统写入 ambient/pending user-role source item并可启动消费 execution，不把通知伪装成真实 user root

#### Scenario: 跨工作区或 Gateway Fork

- **WHEN** Fork 获准保留来自另一工作区或 Gateway 的 AGENTS 基准，目标有语义对应的工作区 AGENTS
- **THEN** 目标 owner 解析其当前冻结正文；原前缀可兼容且获授权时，正文相同则不追加模型块，正文不同则只追加目标正文相对原基准的差分。原封存引用保持原 scope
