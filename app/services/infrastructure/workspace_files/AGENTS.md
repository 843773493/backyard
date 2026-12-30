# 目录用途

承载当前工作区文件树的目录观察、持久 operation 存储及执行 worker，由现有 WorkspaceService 唯一装配。真实文件系统保存文件事实，目录版本、操作及恢复状态由当前工作区 `.bkyd/navigation/workspace-files.sqlite` 持有；普通导航不登记逐文件长期身份。

本目录的 operation、worker、上传 staging 和 202 结构仅适用于 `add-itemized-rollout-context` tasks 10.4b 分支①成立后的实施；本轮 navigation011 的固定量化及独立重算已满足该条件，证据归 tasks 10.7。目录说明不能代替其它范围的量化门控。精确子树失效、单目录替换和权威增量收敛持续遵守原文件树合同。

# 可修改内容

- 目录观察 revision、操作冻结、依赖解析、领取执行及按原 operation 恢复。
- `watch_runtime.py` 用每服务一个共享进程隔离原生监听的 GIL；不保存文件事实或新增文件扫描索引。
- 既有 create 文件/目录、paste 文本、copy、multipart upload 四入口所需的存储与文件执行闭包。
- `receiving.py` 装配共同传输记录与接收状态；纯分片协议、完整性验证及暂存原语归 `file_transfers`。
- `attachment_transfers.py` 按固定会话与 Thread 准入、交付和恢复；附件引用和原件由附件 catalog 权威持有。目录 revision、冲突和发布继续由原文件操作 owner 负责。
- `mutation_lock.py` 提供正文保存与模型文本工具共用的写入临界区；`text_publication.py` 提供有界读取及单文件原子发布。只有带显式版本的正文 PUT 做发布前后复核；模型工具不在成功写入前后复读，不自动恢复旧内容。
- `text_owner.py` 是容器装配并经 runtime 显式注入的唯一模型文本入口，接受具名 create/edit/patch 请求；创建与精确替换的内容准备不留在工具层。
- `gateway_text_mutation.py` 只通过既有签名联邦 relay 传输固定 Workspace files URI；`text_transfer.py` 核逐路径归属与目标观察，禁止 source 文件代执行或自动重放。响应不确认时只返回 unknown 逐路径结果，不猜原件或 diff。
- `text_mutation.py` 唯一执行模型 write/edit/patch 的路径、权限、匹配和逐文件发布；补丁整批预检后逐项重读源文件并重新匹配，移动目的仅在执行时读取，精确编辑直接用一次读取。普通成功写入不读回；只有删除失败需要回读判定效果时读回目标。`text_patch/` 唯一准备 V4A 补丁内容，目标端不依赖 Agent 或复制语法。
- `git_workspace.py` 由原 Workspace owner 持有并协调真实 Git 工作树的读写，在可见订阅期间共享状态快照。默认无 Git 原生观察；只有配置启用且至少一个实时状态订阅者存在时才注册 Git／文件提交观察，最后一个订阅者退出即释放底层注册；下一次观察先丢弃旧投影并读取真实状态。`git_watch.py` 用 Git 忽略与索引在原生注册前计算浅目录范围。`git_changes.py` 接 Git 本地状态、比较和具名写操作；`git_network.py` 只执行目标端 Git 网络阶段，不存储状态或凭据。不保存第二份 index、历史或补丁缓存。

# 不可修改内容

- 不另建文件树 writer、前端版本权威、Gateway 业务存储或 Session catalog。
- 删除、重命名、移动沿原 operation owner；不新增通用 Agent 文件工具或兼容旧同步集合 writer。资源 URI 根模板只消费统一寻址 owner 的定义。
- 不改变正文 PUT 的同步 expected_revision 合同，不把全部工作区锁定为一个 CAS。
- 不扫描磁盘静默重建操作状态，不伪称文件系统与 SQLite 多文件原子提交。

# 规范

- `write_file/edit_file/apply_patch` 共用目标端文本写入入口，普通本机绝对路径和同机 Gateway 绑定的 files URI 默认可写，受 OS、工具权限与显式受限环境约束。补丁内文件名始终相对所选根，移动源与目的逐项核权。跨 Gateway 的条件发布仍只接收已授权的 Workspace URI。

- 附件目录数据访问、文本发布及文件 operation 始终持原精确目录 holder，操作结束按原待处理事实结清；目录观察恢复只解析稳定 locator，不重建无活动操作的 released 工作副本。观察锁内的 staging 根只读取原 operation 绑定，不反向获取附件 holder。

- operation 冻结明确的 workspace、scope、root、规范路径及认证 actor；不因工作区切换改投，也不把代理选项当成免认证。
- 普通文件入口统一接受目标机器原生路径和资源 URI；业务记录、响应、游标与事件只保存或返回 URI。未注册目录根仅由原生 Gateway 绑定，后台恢复重新解析绑定，不把真实根复制进工作区存储。
- 文件访问边界保留原 `OSError` 的实例、参数、filename、strerror 和原因链，复用共享失败出口登记 URI、阶段及已知原生原因；直接消费者不再仅为隐藏路径重建异常。未登记且没有明确 filename／errno 的错误及 Provider 来源仍按既有来源保护，不能靠正文前缀推断公开许可。写锁和发布的逻辑阶段说明继续由各自 owner 登记。
- Windows 扩展路径只在原生 I/O 边界复用 `native_io_path`；目录扫描与归档仍以逻辑 child 路径校验归属和实际操作 staging，不把扩展前缀用于 URI、目录键或业务持久化。
- 同目标及祖先链依赖沿既有 operation 语义；前序创建者提供 accepted 身份和 revision，禁止从执行时当前版本补缺。
- upload 必须先完整持久保存 payload 与校验清单再返回 202，后台不持有请求 UploadFile 句柄。同一批上传按目录冻结一次前置 revision，不为该目录下每个文件重复扫描或登记相同前置条件；执行与发布前仍复核各目录的原版本。
- 部分或未知外部效果透明返回；恢复只使用原 operation 的可核验证据，不盲重放或伪报回滚。响应丢失沿原 ID 查询或重试。
- 目录查询、操作回执、实时通知共同使用目录 revision。回执携带配对的分页快照，发起方直接应用；其它观察方按受影响目录和原 revision 核对。文件内容 hash 按需计算。
- 文件 owner 提交后按操作 ID 或目录范围发出有界唤醒。实际文件变化由共享 watcher 采集，各订阅按已授权范围投影，就绪后核对现态。交接失败按范围报告失效，观察方按原 ID 或目录键补读。回执与目录 revision 由原账本持久保存。
- 迁齐四入口调用方、DTO、协议、Web 与必要测试后下线旧链路；批次内快速目标静态，核心后集中边界，批末一次 Web build。测试始终使用进程外保护。
- operation 库结构与初始化种子位于 `migrations/`，`store.py` 逐条加载执行并持有事务和参数绑定。
- 初始化成功前，原构造作用域持有并负责关闭 SQLite 连接；schema、owner、SQL资产或原生访问失败都不能遗留未发布连接。错误只公布工作区身份、artifact、阶段及错误事实，物理位置和损坏owner原值留诊断；修复原输入后同一文件服务可直接重试。
- 停止入口先关闭准入，重核排队等待者并等待已接纳准备，再等待唯一原 worker；取消等待不得取消线程中的原写入或提前遗忘任务。准备或写入仍在进行时拒绝关闭 SQLite；已持久受理但未执行的意图沿原 ID 在下次启动恢复，不建立第二停止或恢复链。

- 附件目录只通过显式注入的 `AttachmentDirectoryPaths` 解析，读写、复制和下载复用原文件链。递归消费必须保留明确的附件 URI 根，目的路径在受理及真实发布前都重核派生区写入能力，不从原生路径反推授权。
- 普通文件入口不按目录名限制访问；按目标根、访问权限和文件的正常操作能力处理。Browser 领域的用户媒体仍通过已发布产物 ID 读取，不从文件浏览派生媒体发布权限。
