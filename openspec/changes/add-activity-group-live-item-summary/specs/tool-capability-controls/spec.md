## ADDED Requirements

### Requirement: 工具声明统一提供可选本地化运行摘要

工具声明 SHALL 支持可选 `ui.activity.running` 语言到非空纯文本的映射，当前客户端消费 `zh-cn` 与 `en`。内置、自定义、插件及 MCP 适配工具 SHALL 通过原工具目录及调用摘要交付同一 typed 元数据；未声明或缺当前语言条目时 SHALL 使用界面内置的通用“正在使用工具”，不依赖另一语言、模型 description、参数正文或工具名称规则猜文案。该字段不改变工具身份、执行能力、模型可见性、参数 schema 或工具执行方式。

插件文案 SHALL 声明在既有 `plugins[].contributes.services[].ui.tools.<tool_id>.activity.running`，由原服务适配器按已解析的服务身份与工具 ID 投影为 `ToolDTO.ui.activity.running`。SHALL 贯通受影响的原插件 schema、`PluginServiceContribution`、Node／Python SDK 类型、绑定交接 DTO 及生成协议；不得新增 tools 扩展点或在 Backend 再维护一份插件文案。终端 HTTP 服务声明一次，WS 不重复维护；映射仅提供展示，不注册工具或授予执行资格。MCP SHALL 复用原适配器确定的远端原名与目录 ID 映射，不猜名称前后缀，也不接受上游 annotations／_meta 自称可信插件来源。

Gateway SHALL 只校验包声明中 UI 的形状并沿原工作区插件 refresh 交接回执透传，不为文案启动服务、枚举 Backend 工具或维护运行摘要。SDK SHALL 复用静态服务声明，不要求插件代码再注册一份文案。Backend SHALL 只在原来源绑定处投影；无法匹配的合法 UI 条目不参与投影，不阻断工具执行，不建立另一套来源资格校验或文案覆盖层。

running 文案 SHALL 只用于确认正在运行的状态；等待、暂停、停止中或状态未知 SHALL 沿原产品状态使用内置本地化标签与悬停说明，不要求插件重复声明各类生命周期状态文案，不把 running 文案当作当前状态事实。

#### Scenario: 自定义工具提供两种语言
- **WHEN** 工具声明包含中文“正在编辑代码”和英文“Editing code”的运行文案
- **THEN** 原目录和实际调用轻摘要使用同一声明，客户端按当前界面语言显示，不把 UI 文案追加到模型工具定义

#### Scenario: 当前语言未提供
- **WHEN** 当前界面为中文而工具仅提供英文或完全没有 UI 元数据
- **THEN** 显示中文通用“正在使用工具”，工具照常可执行，不因缺翻译报错或用英文 description 替代

#### Scenario: 固定扩展入口展示目标工具
- **WHEN** 模型通过固定扩展入口调用已解析的插件或 MCP 目标工具
- **THEN** 原绑定 owner 将实际目标身份及可得文案搭载同一次调用的下一次正常业务更新／快照；取得前使用通用文案，不为文案提前解析、启动服务、等待或新增专门事件，不重复计工具、不由前端解析参数猜目标、不重置原 attempt 计时

#### Scenario: 终端文案来自插件服务声明
- **WHEN** 终端插件在 HTTP 服务 ui.tools.exec_command 声明双语运行文案，Backend 沿原 factory 创建 exec_command
- **THEN** 原服务注册与适配器将该值传入目录和调用摘要，Backend 不硬编码一份同文案，WS 不再声明一份；无 UI 字段的合法声明继续使用通用文案

#### Scenario: MCP 元数据不冒充插件声明
- **WHEN** 外部 MCP 工具的 _meta 自称插件来源，但本项目没有对应已校验服务 UI 声明
- **THEN** 使用通用运行文案，不将上游自称身份作为插件文案映射依据；有可信服务声明时按原适配器的确切名称映射绑定

### Requirement: UI 元数据读取复用目录 owner 与现有失效边界

工具运行文案 SHALL 在原声明加载边界校验形状，沿原服务发布／目录刷新投影，不新增 UI watcher、版本号或即时热更新要求。普通展示读取 MUST NOT 为此构建 Graph、初始化模型、反复构造工具、重连 MCP、扫描所有插件或新增目录 API；不得每次读取目录重新查询 Gateway 或 tools/list 以补文案。正在调用的工具 SHALL 使用原绑定提供的实际身份，不因另一目标工作区同名工具更新串用文案。缺省元数据不构成新增兼容分支或旧字段双读。

原调用绑定取得 UI 时可沿原内存／正常快照携带小型展示值，驻留调用沿用它；跨刷新、重启或停用后不要求恢复原文案，缺值 SHALL 使用通用文案，不增加数据库字段、历史回填或 UI 冻结账本。UI SHALL 作为原注册对象／工具定义的可选展示属性投影到原管理 DTO 与调用摘要；MUST NOT 加入策略身份 ToolMetadata、执行定义 resource_payload／contract_payload、schema hash、activation 正文及其 revision，不新建展示 facet、UI revision 或缓存。frozen_catalog 的模型定义恢复不得从实时目录补 UI，不因文案变化重建模型执行定义。

文案 SHALL 由已有 `/api/internal/service-plugins/workspaces/{workspace_id}/refresh` 的交接回执附带；原启动／配置交接请求明确交付 Backend 当前已提交的 bindings，Gateway 从原已安装包声明 owner 按精确版本投影可得 UI。展示字段 SHALL 不改变 PluginBinding 的身份、相等性或序列化，不附带配置参数、密参或完整插件清单。Backend 的两个原交接消费者接收后作为当前绑定的临时展示属性使用，不写用户配置或另建查询、UI 缓存、订阅与重试任务。Gateway 不扫描插件安装目录；现有参数 schema、inventory 或工具目录查询不额外拉取 UI。

静态 UI SHALL 按包／插件／版本／工作区／服务匹配当前绑定，独立于原异步应用的 waiting／ready 状态及其运行 revision；waiting 回执已有当前绑定 UI 即可使用，不等待下一次状态回调。缺值或绑定不匹配 SHALL 使用通用文案，不借用旧版本；后续正常交接有值才替换，不要求立即热更新或为文案等待 ready。服务配置绑定不代表实例已启动；不得为文案提前启动插件、打开终端或执行工具，也不改变原目标绑定时机。正常启动／配置交接已提供的服务文案仍须沿原适配链贯通，缺值时使用通用文案不替代该接入。

上述冻结 revision 约束限于工具执行定义；插件包内容摘要和原来源校验 SHALL 继续覆盖实际包内容，不得为 UI 字段排除内容或放宽校验。

#### Scenario: 只有 UI 文案改变
- **WHEN** 工具的运行文案随原声明／服务元数据加载和目录刷新更新，而 schema 和执行策略未变
- **THEN** 后续实际绑定可取得新文案，已有调用可沿用已绑定文案；执行冻结正文、revision 和策略结果不变，不触发无关模型初始化或权限重算，不新增 UI 版本或即时刷新流程；已开始 Item 的时间不归零

#### Scenario: 多工作区同名工具
- **WHEN** 两个工作区以不同声明注册同名工具且两个编辑器同时观察
- **THEN** 每个调用使用所属工作区和实际绑定的文案，不能从一个全局工具名 map 取错来源

#### Scenario: 插件停用后恢复已有调用不要求保留展示文案
- **WHEN** 插件文案已更新或插件已停用，客户端重新读取此前调用的原快照
- **THEN** 有原 UI 就使用，未保留时用通用文案；不为保持原文案增加持久化、取实时同名工具或重新加载旧包，不影响原业务恢复

#### Scenario: UI 映射包含尚未可关联的工具
- **WHEN** 合法服务声明的 UI 映射含未被原适配器绑定到当前工具的条目
- **THEN** 该条目不影响工具目录或执行，实际无文案的调用用通用状态；Gateway 不启动实例探测条目，Backend 不扩展执行准入规则验证展示完整性

#### Scenario: 绑定切换但运行应用尚未完成
- **WHEN** 工作区已采用新的插件绑定，原 refresh 回执仍为 waiting，异步应用尚未 ready
- **THEN** 请求绑定对应的已安装声明文案可以立即用于目录和后续调用，不按回执的旧运行 revision 取旧版本；没有当前绑定 UI 才用通用文案，不为 UI 等待启动完成、轮询或另查目录

#### Scenario: 原交接没有覆盖远端或 Gateway 范围声明
- **WHEN** 已认证工具的服务声明并未随当前工作区原交接提供
- **THEN** 工具使用通用本地化文案，不按同名工具借用文案、不增加跨目标展示查询；工具执行仍由原来源与准入合同决定

#### Scenario: 目标文案晚于 callback 绑定
- **WHEN** 扩展目标已解析，而原 tool.started 尚在提交或已经发布
- **THEN** 文案只补入原 callback／attempt，不重复认领调用或等待展示就绪，不改变实际开始时间与工具计数
