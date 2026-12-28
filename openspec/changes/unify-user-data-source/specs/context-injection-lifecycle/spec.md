## MODIFIED Requirements

### Requirement: SkillCatalog 必须隐藏路径并分离 metadata 与 activation

系统 SHALL 从Workspace本地、Gateway 层、显式登记的网络来源和内置inline来源构造确定性的有效catalog，并只向模型暴露唯一Skill名称及描述。名称选择优先级 MUST为 `Workspace 本地 > Gateway 层 > 网络来源 > 内置 inline`。同层来源允许显式配置优先级，未区分时按同优先级处理；同层同优先级仍有相同规范化名称 MUST明确报冲突，不按扫描或响应先后选择。网络Skill由所属Workspace或Gateway获取和更新，经来源与内容校验成功后进入SkillCatalog，统一支持`skill_load(name)`；获取owner及落盘缓存不得改变其网络层归属。Skill 目录 metadata 与 `skill_load` 输入只通过名称表达选择，不以绝对路径、相对路径、外部获取地址或 catalog locator 定位；普通文件读取及正文、诊断继续按统一寻址 owner 的字段职责合同处理。一个 `SKILL.md` 的metadata与activation SHALL共享同一个已登记`source_id`，但拥有不同语义`resource_id`/facet identity并分别生效：安全frontmatter parser禁止custom tag/alias/object构造，name/description必须是唯一、有界scalar；其它字段不进入metadata/activation payload、facet revision或策略。activation只使用frontmatter结束offset之后的精确正文bytes。工具name只可作为已构造catalog map的受校验精确key，绝不得参与路径拼接。

Gateway 层的用户文件 SHALL 只取当前用户数据来源 Gateway 自有的 Skill。停用该类时排除用户文件。保留消费端按真实安装和绑定发布的插件 Skill，以及原显式网络来源；这些贡献不得因用户来源选择被导入、替换或移除。来源切换只更新后续有效目录，已跟踪条目保持原身份与显式重绑要求。新激活必须核验冻结条目仍在当前获准范围内。原有 snapshot 与显式 untrack 后的已接受正文按原历史合同保留，不因目录变动自动换版或取得新的读取权。

用户来源选择 SHALL 保留来源 Gateway 的 `local_updates` 和各消费工作区的 `gateway_updates`。内容获取策略与选路、授权失效分开处理。共享观察不得越过 manual、改变 poll 周期或对未建立的事件流套用空闲检测。刷新消费端快照不得触发远端文件扫描或授予远端刷新权限。

SkillCatalog MUST由ResourceRegistry发布版本化immutable catalog snapshot/revision。inline使用发布manifest；Gateway本地和Workspace文件来源只监视并reconcile各自固定`skills/<entry>/SKILL.md`一层边界，拒绝越界symlink/未知递归且不运行`rg`；网络来源只消费owner已校验的快照，不在目录解析或skill_load时请求外部地址。Gateway只返回带安全display URI、不含私有locator的descriptor，不写Session状态；资源变化异步更新catalog desired snapshot但不主动唤醒thread或广播context item，实际metadata delta只在该thread配置的activation boundary形成。内容更新 MUST保持原source/resource identity，以revision表达变化；目录层级或层内优先级变化只改变后续冻结catalog的名称选择。

activation registration MUST绑定`name + catalog_entry_identity + resolved_source_identity`。snapshot/tracked自动逻辑不得因同名优先级变化改绑来源；原tracked source不可读返回`tracked-source-unavailable`并阻止未记录dispatch。显式再次`skill_load(name, tracked)`时，相同entry复用registration并按需刷新，不同effective entry则由同一owner原子冻结旧registration、接受当前完整activation候选并建立新tracking，返回安全`source_rebound=true`且不删除旧item。显式snapshot同样按当前调用的冻结catalog选择entry，但成功后 MUST停止该名称已有tracking，不因切换来源遗留旧registration。同source/revision已在active view可见时复用正文、不追加重影，仍须完成请求mode的状态切换并在回执表达实际tracking状态；不同revision的显式snapshot可追加新immutable activation。控制状态与激活候选共同接受，applied/injected仍只随assembly seal推进；失败保持原有效状态。tool invocation retry必须先按调用幂等identity恢复原结果。

由于`tracked-source-unavailable`会阻止模型dispatch，系统 MUST提供受信Session控制API，以精确`session_id + thread_id + normalized skill name + mode=untrack`调用和模型工具相同的CSM mutation。该API不得接受或返回路径、不得读取source、删除既有item、绕过权限/幂等/checkpoint版本化或维护第二套tracking状态；它不是新的Skill卸载工具。模型工具与控制API对`not_tracked`、`tracking-state-conflict`和成功untrack MUST返回同一安全状态合同，Web不得只改本地状态。

#### Scenario: 用户 Skill 可用于选择其来源的工作区

- **WHEN** 已启用用户 Skill，选定来源的 `${BACKYARD_HOME}/skills/<skill>/SKILL.md` 提供有效名称和描述且 workspace 没有同名覆盖
- **THEN** 该 Skill 出现在使用这一来源且获准的工作区的有效 catalog 中，但具体 Session activation 和 CSM 状态仍由工作区 Saver/ContextStore 持久化

#### Scenario: 工作区原地使用 Codex Skill

- **WHEN** 工作区固定 `.codex/skills/<name>/SKILL.md` 存在且有效
- **THEN** 原工作区来源 owner 复用同一个观察器和 SkillCatalog 发现该来源，保持独立资源身份，通过 `skill_load(name)` 按冻结快照加载
- **AND** Codex frontmatter 可使用 YAML 引号、换行和附加 metadata；只接受唯一、有界的 name 和 description 标量作为语义字段，拒绝标签、锚点和别名，保留原 Markdown 正文
- **AND** 同名 `.bkyd/skills` 条目优先，已追踪的 Codex 来源继续沿原身份更新，除非显式重新加载选择新来源
- **AND** 本地来源导航可直接按各自的资源 URI 打开原文件和配套资源，发现限于当前工作区的固定两处目录

#### Scenario: 同名 Skill 按固定优先级解析

- **WHEN** Workspace本地、Gateway 层、网络来源或inline层存在同名Skill
- **THEN** 系统按 `Workspace 本地 > Gateway 层 > 网络来源 > inline` 选择唯一有效entry，并保持内部origin provenance；网络来源归属不随获取它的owner改变，模型看不到私有地址

#### Scenario: 网络Skill校验后按名称加载

- **WHEN** Workspace私有HTTP Skill或Gateway共享网络Skill完成来源、metadata与正文校验并发布目录快照
- **THEN** Skill以网络层entry进入名称解析，metadata可按激活边界进入上下文，模型能够使用`skill_load(name)`加载冻结正文；未经校验的内容不得进入有效目录

#### Scenario: 同层优先级与同名冲突

- **WHEN** 同层两个来源提供相同规范化Skill名称
- **THEN** 显式不同优先级选择高优先级entry；同优先级或都未指定优先级时明确报冲突，不按枚举顺序选择，也不悄悄降到其它层掩盖冲突

#### Scenario: 更新内容和调整目录优先级

- **WHEN** 网络Skill正文更新，随后层内优先级变化使同名其它entry成为目录首选
- **THEN** 内容更新只推进原来源revision，source/resource identity稳定；已tracked registration继续追踪原来源，新的名称选择只由后续显式加载按其冻结catalog采用

#### Scenario: tracked 期间出现同名高优先级 Skill

- **WHEN**thread已tracked Gateway global Skill，随后workspace创建同名Skill并由ResourceRegistry发布新的effective catalog entry
- **THEN**metadata可追加catalog delta，但既有tracking仍绑定原source且不自动切换；显式tracked加载按冻结catalog切换并建立新tracking，显式snapshot加载则切换为固定版本并停止旧tracking，旧activation item保持不变

#### Scenario: tracked source 不可读时仍可人工停止追踪

- **WHEN**activation boundary因原tracked ResourceSnapshot被删除、失去权限或不可用而返回`tracked-source-unavailable`，模型已无法运行工具
- **THEN**获授权用户可经Session控制API按thread和logical name执行同一untrack mutation；操作不读取路径/source、不删除旧item，成功后下一次model request不再检查该registration

#### Scenario: catalog 变化由共享监视与有界reconcile发布

- **WHEN**固定Skill根内的直接entry新增、修改或删除，期间没有模型请求
- **THEN**共享file provider标记catalog边界dirty并有界枚举固定一层、稳定读取后发布新catalog revision；系统不唤醒thread或注入，不运行递归rg、不扫描workspace其它目录、不跟随越界symlink

#### Scenario: metadata 与 activation 分别生效

- **WHEN** catalog 已向模型提供一个 Skill 的 name/description，但模型尚未调用 `skill_load`
- **THEN** metadata 可以存在于模型上下文，而 Skill activation 正文不得因此加载或生效

#### Scenario: 忽略其它 metadata 字段

- **WHEN** `SKILL.md` frontmatter 还包含 name/description 之外的字段
- **THEN** 完整文件的source snapshot hash仍可记录字节变化，但metadata和activation facet extractor不读取、解释或投影这些字段；若两个有效facet payload均未变化，则不追加context item

#### Scenario: 切换后同名用户 Skill 和本地插件并存

- **WHEN** A 将用户来源从 B 切到 C，两处均有同名用户 Skill，A 还装有独立的插件 Skill
- **THEN** 新目录使用 C 的用户文件，A 的插件贡献仍按原绑定生效。已跟踪的 B 条目不得按名称变成 C 的正文。原来源失效时沿既有不可用、停止跟踪与显式重绑规则处理

#### Scenario: 手动与自动更新的工作区共用用户来源

- **WHEN** 两个工作区均已接受 B 的用户 Skill，一个使用 event，另一个使用 manual。B 发布新版，随后撤销访问权
- **THEN** 只有事件消费者自动接受新版。手动消费者不被另一端的读取、心跳或无关配置保存强制刷新。撤权后两端都停止新的激活，不能以手动模式继续使用失效快照

#### Scenario: 已冻结目录和已接受的 Skill 正文分开处理

- **WHEN** B 的目录已冻结，Thread 已接受一项 snapshot、跟踪另一项，随后关闭用户 Skill，旧的加载调用尚未接受
- **THEN** 旧目录不能授权新激活，已接受的 snapshot 不自动换版。原跟踪不可用时返回 `tracked-source-unavailable`，允许按原控制入口停止跟踪。停止跟踪不删除历史，也不产生新授权

## ADDED Requirements

### Requirement: 用户指令与项目指令分别跟踪

来源 Gateway SHALL 通过已有资源观察和正式 agent-spec URI 发布其 Home 下的 AGENTS.md。只登记该用户文件，不能据此开放 Home 目录。读取、预览和发布须沿统一稳定读取协议。创建和替换在实际提交处核验允许根和目标身份，禁止通过链接越界。Workspace SHALL 在原 CSM 中独立跟踪用户和项目指令，按用户在前、项目在后的顺序装配，更具体的项目约定优先。用户来源不加入只接受同一工作区文件的项目指令链。指令不能扩大工具或资源权限。

文件不存在时 SHALL 展示未创建，打开管理入口时按写能力允许创建。权限拒绝、读取错误和断线不得伪装成空文件。原始观察事件只触发核对，发布经过验证的版本。同源修改按原激活边界生效。首次缺失或空文件不注入。已生效后确认删除、清空、停用或切源时，沿原来源的清空语义结束旧指令。新来源独立激活，禁止跨来源生成差分。暂时失联不得生成文件删除事实，也不能以失效快照重新激活。

实际派发、传输重试、恢复及 Fork SHALL 仅用本地已确认的来源资格检查候选。已撤出的指令不能作为现行规则续发。旧封存不再合格时禁止直接重试。仅确认未发送且允许替换时由原 owner 以新身份准备，结果未知先对账。允许复用已派发历史时只追加必要的撤销和激活。若授权禁止再发送原文，不得通过前缀、删除行或重试泄露。无法沿合法边界生成可发送请求时明确阻止并说明受影响来源。保留已发生的派发和原封存字节，不修改历史或伪造记忆撤回。

#### Scenario: 同时存在两份 AGENTS.md

- **WHEN** 工作区已有项目指令，用户只修改所选 Gateway 的用户指令
- **THEN** 下次合法激活只更新用户来源，项目文件身份及修订不变，不重发整套项目提示词。仅修改项目文件时同样不重复注入用户指令

#### Scenario: 切源、停用与跨工作区 Fork

- **WHEN** 已采用用户和项目指令的 Thread 切换来源、关闭用户指令或 Fork 到另一工作区
- **THEN** 新请求按当前消费端有效选择和目标工作区核验来源，失效的旧指令不得作为现行指令继续使用。项目约定仍由目标工作区决定，已冻结历史保持，模型准备路径不查询远端文件

#### Scenario: 文件为空、被删除与暂时失联

- **WHEN** 用户指令从未创建到首次写入，再分别测试清空、确认删除和观察中断
- **THEN** 初始无空激活。清空和删除后原规则不再生效，重复通知不重复撤销。中断只标记不可用，不能伪造删除或使用旧快照激活。恢复后按已验证的实际版本处理

#### Scenario: 封存后撤权或切源

- **WHEN** 含 B 指令的请求已封存尚未派发，或正等待传输重试，此时用户切换到 C，或 B 撤销访问权
- **THEN** 不直接发送失效封存。允许使用原历史时先结束 B 的规则再独立应用 C。禁止再披露时，实际 Provider 输入不得含失去授权的来源正文，无法满足时零派发并明确报错。既有派发及项目指令保持

#### Scenario: 预览后文件或上级目录变成越界链接
- **WHEN** 预览已核验用户文件，随后在读取或保存前文件或上级目录被替换成指向未公布位置的链接
- **THEN** 不发布或回传越界正文，不覆盖链接目标，不伪造未创建或成功，受影响的预览失效。覆盖 Linux 符号链接和 Windows 目录联接
