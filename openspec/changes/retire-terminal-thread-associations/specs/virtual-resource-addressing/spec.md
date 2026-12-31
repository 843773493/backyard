## MODIFIED Requirements

### Requirement: kind 闭集定稿且描述符闭集独立不可混用

URI kind 闭集 MUST 为 `agent-spec` | `skills` | `config` | `session` | `files` | `attachments` | `workspace` | `folder` | `browser-captures` | `plugins` | `terminal` | `browser`。`attachments` 只允许 workspace scope，目录根为 `backyard://{gateway_authority?}/workspace/{workspace_id}/resources/attachments/{attachment_id}`，其后按同一文件路径段规则访问 child；原件与预览只读，派生区复用原文件 owner 的写入能力。`files` 用于 `workspace` scope 的文件树根 `backyard://{gateway_authority?}/workspace/{workspace_id}/resources/files/root`，以及 requirement「原生目录根绑定必须由目标 Gateway 唯一持有」登记的 `gateway` scope 原生目录根；`workspace`/`folder` 沿用现行领域导航模板。config 定位配置逻辑来源，session 定位领域对象或由原 owner 公布的产物引用，二者不得被文件工具自行解释成私有目录。`browser-captures` 只允许 workspace scope，URI 指向浏览器 owner 已保存的一份截图或录制，公开精确单文件读取能力。

`terminal` 和 `browser` 仅允许 workspace scope。终端仅接受单个终端身份段。浏览器仅接受单个实例身份段或在其后追加固定段 `tabs` 和一个页面身份段。各身份遵守对应 owner 的 ID 规则。`tabs` 不单独登记为 kind，页面不作为文件子路径。模型和工作台交接时 MUST 输出带来源 Gateway 的完整 URI。浏览器实例和标签页只开放原 owner 允许的操作，不得作为截图或普通文件读取。`browser_tab_stale` 属于浏览器操作错误，不扩充通用 URI 语法和解析错误码。

语法 kind 与语义来源描述符 kind MUST 分开：描述符仍只有 `agent-spec`/`skills`，普通 files 导航不会创建来源描述符。后续扩展必须先在本 owner 更新模板和能力，不存在通用未知 kind fallback；旧 memory 两点式仍拒绝。

#### Scenario: 工作区文件树有正式根

- **WHEN** 用 files/root 定位某个已明确指定工作区的源码树
- **THEN** owner 以 URI/身份解析到目录根并返回目录 shape、规范 URI 与操作能力，可按公布的 child path 规则导航；解析结果和普通 DTO MUST NOT 返回物理根，实际文件访问只在原生 owner 本地使用 root binding，且不依据当前激活工作区替换 scope_id

#### Scenario: 未登记 kind 或 scope 组合被拒绝

- **WHEN** 使用未登记 kind 或在 user/gateway/inline scope 使用 workspace files 根
- **THEN** owner 显式拒绝，不回退为本地普通路径

#### Scenario: 描述符闭集不因目录导航扩张

- **WHEN** 普通 files 目录列举或搜索返回许多文件
- **THEN** 系统不将 files 加入语义来源描述符闭集，也不逐文件建立来源或长期身份

#### Scenario: 工具截图可作为图片继续读取

- **WHEN** `screenshotPage` 成功，模型把回执的 `screenshot_uri` 传给 `read_file`
- **THEN** 目标工作区按同一截图的原保留期读取 PNG，复用已有模型图片预览。具备视觉能力的 Responses 模型收到 `input_image`，纯文本模型收到文本占位符。截图 URI 无目录浏览、追加子路径或写入能力。

#### Scenario: 用户打开浏览器截图引用

- **WHEN** 用户在会话中打开浏览器截图或录制 URI
- **THEN** 客户端沿原连接和工作区从浏览器产物入口按需预览或下载，可复制原 URI。关闭后释放临时预览，过期或拒绝时展示实际错误，不把产物交给普通文件树解析

#### Scenario: 插件绑定地址仅定位声明范围

- **WHEN** 为 Gateway 或工作区内已登记插件生成地址并从另一端打开
- **THEN** 使用原 authority 规则与 `{scope}/{scope_id}/resources/plugins/{binding_key}`，仅允许 gateway 与 workspace 范围。目标 owner 定位该插件绑定和允许的管理操作。拒绝附加文件路径、错误范围、伪造键和未授权目标，不按包目录访问，不追加来源描述符种类

#### Scenario: 浏览器页面地址仅接受已登记的结构

- **WHEN** 两端解析同一实例和标签页 URI，或收到缺失页面身份、错写固定段、追加文件路径、使用错误 scope 的地址
- **THEN** 合法目标往返保持 Gateway、工作区、实例和适用的页面身份。非法地址在访问前拒绝，不作为普通路径、浏览器截图或实例默认页解析

### Requirement: 资源目标处理必须复用 owner 事实并单点决策

资源引用进入新的Session/Thread/Workspace时，系统 SHALL 通过同一个资源目标检查入口解析source/target并请求实际领域owner的权威事实，按继承意图、目标可用性、固定修订、生命周期和实际操作能力选择 `reuse_reference|retain_reference|copy_snapshot|omit|unsupported`。fork、侧边会话和相关资源消费者只消费该决定；附件、工具输出、detail、技能来源、调试方案及工作区资源不得各自按fork模式维护另一复制矩阵。

判断 MUST 优先复用已有ResourceIdentity/业务ID、URI解析范围、workspace_id、owner/来源及适用的关联、retention_scope、revision/hash/length、availability/status和owner已公布operations。URI的workspace scope只表示寻址范围，不能推出workspace保留或共享权限；相同hash不能证明目标可访问；同一后端经不同Gateway挂载时，是否同一权威存储域由实际owner核实，不按authority字符串、端口或真实路径猜测。固定修订需要明确核验，不能用目标当前最新文件替代历史版本。

同存储域可读且生命周期独立的共享资源 MUST 复用已有身份和正文，不额外复制或重造内容身份。正文共享但仍依赖source owner保活时，只建立必要目标引用/retention；生命周期事实继续由原owner持久维护。目标已拥有相同已校验内容/修订时复用它，否则只有显式选择且owner支持导出/导入时才copy snapshot。未选择额外资源时不传输跨域正文，并明确omit/unavailable原因。终端、浏览器等运行实例不进行磁盘复制或自动恢复；终端、浏览器实例和标签页仅保留切点历史已有的 URI，不能继承关联、控制权或自动复用资格。

缺少的能力 SHALL 在资源owner的既有operation/capability合同中集中声明，例如目标引用保留、冻结导出和快照导入；现有字段能推导的scope、不可变性和生命周期不重复落库，不扩充ResourceIdentity、不在每个实例增加fork_copy/shareable布尔字段。检查结果可以保存本次操作所需revision/preimage/回执，但不形成第二个资源状态或生命周期registry；声明支持不能代替owner实际完成操作和校验。

#### Scenario: 共享附件跳过字节复制

- **WHEN** 同工作区新thread引用已有不可变blob，owner确认目标可访问并具有独立生命周期或可建立保活
- **THEN** 决定为reuse_reference或retain_reference，正文和内容身份复用；只有需要时登记目标保活，不重复hash整个blob、不生成多余snapshot或copy claim

#### Scenario: 可变资源不能用最新版冒充冻结历史

- **WHEN** fork请求某固定revision，但同工作区文件或技能已变化
- **THEN** owner复用所需固定snapshot或按能力处理，所需revision不可用时明确失败，不以最新版补旧正文、不因同工作区跳过修订检查

#### Scenario: 跨域资源复用目标已有内容

- **WHEN** 用户显式继承资源，目标owner已拥有匹配内容及修订并核验可访问
- **THEN** 直接绑定目标已有资源，仅处理必要引用；没有匹配且支持export/import时流式导入，不支持或未选择时明确返回原因

#### Scenario: 保留范围与操作能力来自 owner

- **WHEN** thread范围资源或未知状态资源被请求复用到另一个thread
- **THEN** 通用入口不能自动提升scope、伪造可用状态或绕过lease；实际owner拒绝或按已授权的操作完成后返回权威结果

#### Scenario: 跨工作区 Fork 不重写终端地址

- **WHEN** 目标历史中引用源终端，目标工作区也有同名 Shell
- **THEN** 切点历史保留原 URI，不重写为目标地址，也不自动请求来源或创建目标终端。显式访问按原地址和当前权限解析，原终端已删除时返回不可用，不改投同名实例

## ADDED Requirements

### Requirement: 终端 URI 定位实例并沿原访问入口核权

终端 URI MUST 使用 `backyard://<gateway_id>/workspace/<workspace_id>/resources/terminal/<terminal_id>`，指向原终端实例，不包含连接、授权、读者、Thread、输出或命令。复制、工具结果和后续访问 MUST 使用相同身份。已回收的临时命令不得再宣称有可用终端。URI 不授予访问权，已知目标不要求先列举或关联。

#### Scenario: 复制后查看实时保留的输出

- **WHEN** 用户复制 URI 后终端产生新输出，另一 Thread 用 `read_file` 查看
- **THEN** 按当前路由和目标授权读取当前有界纯文本快照，保留原缺口提示，不推进任何续读游标或消费通知。已停止且留存的输出仍可读取，删除后明确失败

#### Scenario: 只读导航与控制范围不同

- **WHEN** 调用者获得远端只读权限后尝试同一 URI 的快照、续读、输入及停止
- **THEN** 跨 Gateway 快照按目标授权读取。`write_stdin` 与 `kill_terminal` 仅允许当前工作区、有效工具权限及目标状态支持的操作。错工作区、撤权、已删除或实例失效均明确拒绝，独立后台命令仍拒绝输入

#### Scenario: 终端命令的地址可直接续用

- **WHEN** 模型执行命令或调用 `list_terminal_sessions`，随后续读、输入或停止留存的终端
- **THEN** `exec_command` 的结果和列表每项以 `uri` 给出相同终端地址。`write_stdin(uri, chars, …)` 和 `kill_terminal(uri)` 只接受终端 URI。成功、部分成功和失败时已核实仍可定位的终端沿用该地址，已回收的短命令不返回可继续操作的地址

### Requirement: 工具用单个 URI 指定已有终端、浏览器或标签页

终端和浏览器工具 MUST 用单个 `uri` 参数指定已有资源。浏览器实例使用 `backyard://<gateway_id>/workspace/<workspace_id>/resources/browser/<browser_id>`，标签页使用 `backyard://<gateway_id>/workspace/<workspace_id>/resources/browser/<browser_id>/tabs/<page_id>`。地址不含网页 URL、运行代次、凭据或控制权。各端 MUST 遵循同一 URI 语法和路由，核验完整身份和操作所需的资源种类。浏览器工具仅操作当前工作区。不得把一个种类的地址当作另一种，或把资源地址用作网站 URL。

普通工具和 `run_code` 子调用的目标参数及同义结果 MUST 移除 `session_id`、`terminal_id`、`terminal_uri`、`resource_id`、`browser_uri`、`browser_id`、`browserId`、`pageId`、`page_id`、`activePageId`、`created_page_id`、`tabId`、`tab_id`、`runtimeGeneration`、`runtime_generation` 等旧定位字段。地址以外的操作参数、独立的目录和截图引用保留原义。已封存请求与历史回执不改写。

#### Scenario: 只凭实例地址查询标签

- **WHEN** 同工作区另一 Thread 获得实例 URI 并调用 `listBrowserPage(uri=…)`
- **THEN** 只读返回获准的该实例及其状态、`uri` 和现存标签的 `tabs[].uri`、活动标记。不枚举其他实例、不激活页面。与显式 `scope` 混传时拒绝。省略 `uri` 时沿用按范围发现的同一条目结构

#### Scenario: 打开或新建后直接操作页面

- **WHEN** `openBrowserPage` 新建或复用成功，或使用实例 URI 调用 `navigatePage(type="new_tab")` 成功
- **THEN** 顶层 `uri` 直接指向实际打开的新页或复用页，`browser.uri` 指向所属实例。前者可直接传给页面操作，后者可直接查标签、另开标签或按原授权调用 `closeBrowser`。无需推导父路径或先查列表

#### Scenario: 明确区分页面动作和实例动作

- **WHEN** 调用 `readPage`、`clickElement`、`typeInPage`、`hoverElement`、`dragElement`、`handleDialog`、`screenshotPage`、`runPlaywrightCode` 或 `navigatePage` 的 url、back、forward、reload、activate_tab、close_tab
- **THEN** 普通和持久浏览器都必须提供标签页 URI。遗漏目标或只给实例 URI 时拒绝，不按活动页补齐。关闭后明确标记原页已关闭，不把接替页当作原页。`closeBrowser` 与 new_tab 反向只接受实例 URI

#### Scenario: 拒绝旧参数和错投

- **WHEN** 普通调用或程序化子调用给出裸 ID、旧定位字段、与合法 `uri` 混传的旧字段、错误地址种类、错误工作区或无权访问的目标
- **THEN** 在副作用前拒绝，无输入、停止、导航、启动或本地替代。新回执和错误提示不再要求补传旧参数。Fork 保留原始历史引用，不自动连接来源或将旧调用重放为新操作

### Requirement: 标签页地址只在原页面存活期间有效

浏览器 owner MUST 为每个新建的真实标签页分配不可复用的页面身份，包括首页、弹窗、恢复和替换的页面。实例地址稳定不代表原页面仍存在。接纳时绑定确切目标，派发前 MUST 复核授权、目标、运行代次和操作条件。不得按当前代次修补旧目标。确认原页失效时返回 `browser_tab_stale`，仅在仍有查询权限且父实例已核实时提供 `browser.uri` 供只读重选。派发结果未知时沿原身份核实，不按失效自动重试。

#### Scenario: 活页切换与重连保持原地址

- **WHEN** 同一真实页面被重复发现、失去焦点、查看端重连或冻结后原地解冻
- **THEN** 其 URI 不变。排队中的操作仍指向原页面，不能跟随另一个窗口的选页。仅看到相同 URL、标题或顺序不能认定页面相同

#### Scenario: 冷回收后同一进程重建页面

- **WHEN** 普通实例冷回收后在同一进程及相同运行代次中从检查点恢复标签，或者进程重启后代次值再次相同
- **THEN** 冷态查询只报告真实状态，不唤醒或把检查点列作活页。通过获准的实例入口恢复后可找回顺序和选中项，每个重建页均有新 URI。旧地址不能触发恢复、命中新页或成为其别名

#### Scenario: 排队时关闭、换代或撤权

- **WHEN** 一个已接纳但尚未派发的调用遇到原页关闭、同网址重建、实例换代、用户锁定 AI 或撤权
- **THEN** 旧操作按实际原因失败，对新旧目标均无副作用。不自动换页、重发或回退到实例当前页。已停止的持久 Chromium 只能由用户显式重开

### Requirement: 元素引用按同一标签页和文档校验

`ref` MUST 是与页面和文档版本绑定的短元素引用，不能替代标签页 URI。文档替换后原引用失效，不能凭相同元素序号、相似内容或备用 selector 自动改投。显式使用 selector 时仍须提供页面 URI。

#### Scenario: 刷新后重读元素

- **WHEN** 同一活页导航或刷新并替换文档，随后模型使用原页面 URI 和旧 `ref`
- **THEN** 页面 URI 仍可读取，旧引用明确失效，引导在原页重新读取。使用新引用才可操作新文档的元素

#### Scenario: 两个标签都有相同序号的元素

- **WHEN** 模型将另一标签的引用传给当前页，或拖拽的 `fromRef`、`toRef` 中一端来自不同页面或旧文档
- **THEN** 在点击、输入或拖拽开始前拒绝，不执行部分动作，不切换页面或回退到其他定位方式
