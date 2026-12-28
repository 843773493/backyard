# 目录用途

`resource_platform/sources/` 存放实际资源来源 owner。当前内置工作区文件 owner 负责稳定读取文件并把结果发布为可供多个 Agent runtime 使用的快照。

# 可修改内容

- 可以维护文件来源 owner，以及认证 Gateway Skill 原始快照的 typed 消费 owner。
- `resource_navigation.py` 是 Workspace/Gateway 共用的固定根只读导航实现；普通导航不经过来源登记、快照或上下文激活。
- 工作区文件预读、采用复核和供 FileService 校验 Webview 缓存的普通文件 `describe` 都从实际打开的只读句柄取元数据，核权时不读正文。Windows 上路径与句柄的 `st_ctime` 语义可能不同。目录只取路径 stat。原生失败复用文件访问错误归属，不以旧字节或额外权限缓存回退。
- 工作区本地 Skill 发现只枚举固定 `.bkyd/skills` 和 `.codex/skills` 下一层有 `SKILL.md` 的包，合用原根边界、文件节点能力和导航预算；Codex 包以 `codex_` URI 根名前缀区分。普通发现不解析正文或建立 accepted 目录，超出预算、路径拒绝和既存 URI 路由冲突须明确失败。
- list／glob／content 续页按路径前缀及当前文件内命中定位；已完成文件不读正文、不逐项 stat 或核 ignore 版本，当前文件内续页才核必要观察值。没有可靠续点时允许 partial 且无 cursor，不创建快照或搜索会话。path／fuzzy 保留自身原导航契约。
- 目录扫描保留同次 `scandir` 的 `DirEntry` 类型与 stat 观察；普通子项复用已核验的实际父目录，不逐文件解析整条祖先路径。符号链接和 Windows reparse point 仍解析实际目标并走原 `_contained` 边界，私有根收尾重核及续页前缀校验保持。
- 会话产物仅经注入的原 owner 读取端口访问精确单文件；模型调用必须显式传入其 SessionThread capability，拒绝后不得回退到容器读取端口。附件 MIME、预览与保活归附件 owner，工具输出只开放单文件读取与正文搜索。
- `gateway_resource_navigation.py` 只经已配置 Gateway 传输固定 URI，复用联邦 read grant；响应根、文件匹配及 authority 的校验由同一函数负责，不能在 source 读取远端宿主路径。
- 未登记的导航 HTTP 错误由同步、异步与 API 共用同一失败投影，保留状态、目标 URI、request_id 和原 request/response/cause；远端原始正文只留诊断，不复制到普通响应或工具错误，不重复记录已投影错误。
- 可以定义来源的虚拟 URI、revision、可用性和错误状态。

# 不可修改内容

- 不得把文件读取、变化观察和 Skill/AGENTS 的业务注入规则写进同一个 middleware。
- 不得直接写 ContextStore、checkpoint、JSONL/SQLite 或向模型返回物理路径。
- 不得按请求重新扫描工作区；不得为每个 SessionThread 创建独占 watcher。

# 规范

- 显式追踪的本机文件来源必须通过共享 `WorkspaceFileWatchService` 接收变更并稳定读取；Gateway Skill 来源仅接受认证 owner 的无路径快照，在接受时校验身份、受众及 UTF-8/hash，不得回读 Gateway 宿主路径。普通导航从固定根有界读取，不创建 watcher/source/revision；Gateway 导航沿既有认证连接与 Workspace audience 交给同一个文件导航实现。
- 快照是不可变值；错误状态显式返回，旧有效快照只能作为保留事实，不能冒充新版本。
- `observed_source` 统一登记来源的公开拒绝。已知文件操作的原生 I/O 错误可附带目标路径和具体原因。其余未登记异常只发布类别、阶段等事实，原原因沿统一脱敏日志排查。标记保留原异常实例、类别、原因链与来源状态。
- 新源码目录必须遵守仓库的四段式 `AGENTS.md` 约定。

- workspace attachments 目录沿唯一文件路径 owner 导航，单文件读取复用原附件 owner 的 MIME/完整性及原正文投影；工作区资源访问不借用 Session 私有附件的 assembly membership。旧 Session 产物仍只消费调用者精确 capability，拒绝后不得回退。
