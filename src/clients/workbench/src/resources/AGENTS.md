# 目录用途

完整工作台的来源、只读文档及运行资源。跨入口共用资源引用、解析、发现和打开能力。

# 可修改内容

来源与运行资源的 Quick Input、共用复制及文件打开命令、Opener、只读文本模型及恢复投影。

# 不可修改内容

不拼装公开 URI 模板、不维护资源索引或上下文激活状态，不以普通文件或文本冒充其它资源能力。

# 规范

AGENTS／Skill 候选的复制按钮直接交原 `resourceActions` 命令，保留来源 Gateway 与工作区，不预先打开资源或读取正文；按钮接受后保留原选择器及输入焦点。

发现工作区根 AGENTS、本地 Skill、已配置 HTTP Skill 与所属 Gateway 发布的 Skill／插件 Skill metadata；后者沿原工作区代理及目标后端的既有认证 Gateway 连接，只投影原发布来源，不绑定来源或启动观察。本地固定一层发现沿原 ResourceNavigation，HTTP 只消费原 owner 的 accepted metadata，不抓取上游、登记来源或编译 runtime。同次 provide 只发现一次、逐键本地过滤，不保留跨打开缓存。查询固定发起 owner，结束选择器或身份失效时取消实际读取，全部 metadata 请求共用三并发限制且各分支独立报告失败。打开复用原 Opener、来源只读 Provider 和编辑器组选项，不额外 describe/read；其它类别按各自原合同继续接入。

终端／Browser 候选只读取原工作区资源清单，保持独立种类、稳定 owner 和所选 revision。管理复用同一 Action／Command 与原 Hook 临时句柄，原组件成功完整替换、失败回读；picker 的独立动作使用同一结算函数，不重放未知写入。stop、detach、delete 使用各自原端点，关联保持明确 SessionThread 与原来源／保留范围。Session 元数据投影携原 ID／revision 进入该命令，完整读取后不悄悄改用新版；原 Session loader 继续负责权威刷新。浏览和二级取消不写入，关闭 picker 不撤销已受理动作；聚焦沿原工作区切换、面板恢复及实例选择，选择 Browser 不自动 attach，MCP 与跨平台验收按各自任务继续。

可选 Browser 编辑器只保存 owner 与资源身份（临时资源所需的 Thread 引用不是关联写入），组移动、重开及焦点用原 Workbench。会话和底部面板复用同一打开命令；HTML 选择冻结目标工作区；已保存截图和录制用该工作区有界清单与原下载交接，不要求来源 Browser 仍存在。

关联优先使用显式 Thread、同 owner 发起 Thread，否则通过原 `thread ` Provider 只选择未打开目标；不从已打开编辑器列表缩小可选范围，也不先打开详情。解除关联只列当前资源的关联，临时资源仍限原 source Thread。Command 等待选择或面板恢复期间持续观察 Gateway，离开后切回不能恢复旧动作资格，结束时释放原订阅。

配置来源沿原 ConfigurationSourceOwner 只读目录；每个选定工作区独立发现，同一已登记 Gateway 只发现一次。来源文件 URI 只消费 owner 回执；没有文件 URI 的正式逻辑来源用既有来源身份打开，不造公开地址。接受时固定目标、source_key、发起编辑器组及打开选项，统一交原设置 JSONC 命令读取、建模和保存，取消或逐键筛选不读正文、不预检或写入。

只有公布 URI 的配置候选显示独立复制按钮，直接复用同一资源 Command；不重新发现目录、不打开配置或读取正文，保留输入焦点和选择器。

可引用来源与配置候选的独立附加按钮同样交原 Composer Command，保留发起接收者。来源多选只向原调用方返回 URI 与 owner，不执行打开或行内复制／附加；无 URI、不可用及诊断行禁用勾选，续页仍沿原按钮。范围在进入只选择流程前明确，发现不查询终端／Browser／MCP／工具结果／变更，不为引用另建资源目录或正文缓存。


附件只发现发起 Thread 在入选工作区内的原 catalog 元数据；显式续页按钮一次读取一页，筛选不重复查询。关闭或身份失效取消原请求，迟到续页不发布；接受冻结原附件引用并进入同一个 Thread 预览，MIME／原件／重建继续归原附件 owner，不伪造普通文本文件。

可用附件的复制按钮将原规范 file_id 和冻结 owner 交同一资源复制命令及 URI parser；不提前打开预览或读取原件，复制后保留选择器与焦点。不可用来源不展示复制动作。

附件引用按钮复用原 Composer 命令，只追加规范 URI。provide 在 Quick Input 夺焦前捕获原 ThreadPane 和原草稿 owner，范围选择往返继续持有同一临时句柄；明确没有发起者时才使用原可见 Thread 选择器，后来获得焦点的 Thread 不成为默认接收者。关闭、未就绪或凭据变化均明确失败，不上传附件、不读原件、不发送消息。

工具结果候选仅发现发起 Thread 的原历史元数据，续页携原 view 与 revision；接受复用原 around／ToolRow 的 typed 定位，浏览不读正文或重放工具，不伪造资源地址。

来源和工作区 Git Diff 复用原生内容 resolver 和文本模型。Git 比较按 Gateway、工作区、仓库、文件和比较组恢复，不发布公开 URI、不读历史快照。

文件树单击沿原会话资源预览；原生菜单的打开、预览、侧开及打开方式通过 IEditorOptions.sourceGroup 固定右键发起组作为选组起点，普通打开用 ACTIVE_GROUP、侧开用 SIDE_GROUP；锁定、已有编辑器复用、侧开方向与后台焦点沿唯一原生选组算法。下方打开只传单次 sideBySideDirection 意图，不自行查找或创建分组；明确拖放或当前编辑器内部切换仍可指定目标组。执行时或打开方式选择后原组已关闭则明确拒绝，不由活动组隐式接收。

配置 URI 的 Opener 先经唯一 grammar 解析，再匹配原配置 owner 公布的 URI／source_key 并交原 JSONC 来源命令；远端 reference 仅由同一 parser 在目标 owner 上归一，不截取文件名推断来源、不交普通只读文档 Provider。发起组、选项和 owner 在异步读取前冻结，凭据或 Gateway 改变拒绝迟到打开。

所有规范 URI 的打开共用单次身份生命周期，覆盖解析、重解路由、main Thread 查询及只读模型取得；已绑定 Gateway 离开后切回仍失效，不继续读取、不创建侧边组或打开旧输入。已取得的模型引用仍沿原 resolver 释放，结束时释放凭据与 Gateway 订阅。不追加健康探测或自动重试；复制引用同样拒绝本次生命周期中曾失效的结果。

来源发现的首次可接受候选沿原 Quick Input 聚焦，后续更新按稳定 ID 保留；已聚焦目标消失后清空，不改投其它候选。聚焦不生成已选择项，Esc 取消仍零交付。来源范围及运行资源二级选择在原 picker 隐藏后继续监听本次凭据与 Gateway 身份，结束即释放。

文件、来源文档及精确 Thread 的复制引用共用 `resourceActions` 的原 Action／Command，编辑器菜单、文件菜单与 Quick Access 不另写复制逻辑。规范引用由 Gateway 唯一 URI owner 提供，包含明确 Gateway；Thread 只交付已有稳定身份，不查历史或启动目标。复制不打开资源、不读取正文、不固定版本或激活来源。

配置候选复制直接使用原来源目录已公布的 URI；已打开的来源编辑器只还原原 target／source_key 并重读该目录元数据。不从文件名生成规范地址，不读取配置正文或保存；没有 URI 的逻辑来源明确拒绝复制，仍保留原设置编辑能力。

只读来源／更改的损坏恢复记录沿原 TextResource serializer 保留原件及明确原因，使用原 EditorPlaceholder 和组关闭移除展示记录；没有可核验资源身份时不得发起路由或正文读取。正常引用仍交原 TextEditorService，工厂／服务故障不得误判成记录损坏，也不建立第二恢复存储。

HTML 独立预览从文件树、编辑器标题栏、标签和正文右键共用 fileOpenMenu 的两条命令，固定源文件连接和发起组，侧开用 SIDE_GROUP。HtmlPreviewInput 与源码标签独立，共用 BrowserEditorPane 和 Thread 的 HtmlPreview。仅可见时持有专属 Browser，原文件保存后沿同一资源刷新，隐藏或关闭时释放，不能借用活动会话或停止其他 Browser。已有 Browser 选择 HTML 沿原资源导航。截图与录制下载共用 browserCaptureDownload，始终保留原 workspaceRequestKey。
