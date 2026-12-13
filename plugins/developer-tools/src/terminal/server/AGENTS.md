# 目录用途

`plugins/developer-tools/src/terminal/server/` 存放持久终端管理后端。它负责启动和管理 PTY、维护终端元数据、通过 HTTP/JSON API 与 WebSocket 提供 attach/detach 和交互能力。

```text
server/
├── entry.js                      HTTP/WebSocket 入口与服务退出
├── terminalInput.js              WebSocket解析、原JSON数值规范化与协议失败公开边界
├── terminalManager.js            工作区终端集合、容量与持久化协调
├── workspaceIdentity.js          UUID格式与权威工作区身份文件核对
├── terminalSession.js            单个终端的交互及状态转换
├── terminalExitCode.js           退出码单一归一入口（无符号 32 位；未知为 null）
├── processes/                    PTY启停协调、操作系统进程与隔离PTY宿主
│   ├── terminalPtyLifecycle.js    PTY启停、身份核实与失败收尾
│   ├── terminalEnvironment.js     cwd解析、shell选择与启停诊断
│   ├── isolatedPtyProcess.js      后端持有的worker句柄与IPC
│   └── ptyWorker.js               worker内的PTY与逐包背压
├── output/                       输出字节边界、重放与逐连接流控
│   ├── terminalOutputMultiplexer.js 模型与客户端输出游标、重放和广播
│   └── terminalUtf8Output.js       UTF-8字节上限、尾部保留与事件切块
├── terminalStateStore.js          已提交记录的差异观察与线程交接
└── storage/                      SQLite事务、schema和显式旧JSON导入
```

包内用例位于 [Terminal 测试目录](../../../tests/terminal/AGENTS.md)。

## 职责边界

单终端业务记录、命令和传输授权归 Session，PTY启停由其组合的 TerminalPtyLifecycle 协调；后者只持有PTY句柄和唯一在途停止任务，不复制业务状态。跨终端策略归 Manager；系统进程是否仍在执行由进程层判断。Linux 僵尸进程已停止执行，父进程尚未回收不构成终端停止失败。

普通列表统一使用 Session 摘要，保留状态、命令、版本和输出游标，不携带 `buffer` 或 `display_buffer`，也不为列表过滤完整输出。原始缓冲仍由同一 Session 持有并持久化；单条详情、增量读取和 WebSocket 快照继续提供正文。

列表的 `resource_id` 查询参数可重复；指定时直接按 Map 取所选 Session，不遍历或计算其它资源摘要。缺失资源返回空清单，由原 Python owner 保留未核实语义，不能据此推断已停止或删除。

`/api/terminals/events` 在首次订阅及已提交的资源/命令状态变化时通知，不携带清单或输出正文；PTY输出、消费游标、普通交互输入和心跳不触发清单补读。断线后读取当前快照，慢订阅者断流，服务关闭前释放全部状态订阅；状态通知不成为恢复事实。

## 身份与传输授权

`TerminalManager.terminalsById`按`terminal_id`保存`TerminalSession`资源实例，含仍保留的非运行记录；它不是聊天Session或Thread集合。管理器内部资源集合与跨层业务身份用具体资源名区分，不保留旧字段别名。

工作区身份校验归`workspaceIdentity.js`；Manager、后端入口与attach静态服务直接引用，不为取得校验函数而加载Session或PTY管理链。该模块只验证显式UUID并读取现有权威身份文件，不创建身份、管理终端或补默认工作区。

`TerminalSession`表示按`terminal_id`定位的Node执行记录，不是聊天会话。`os_pid`是PTY执行根，`pty_worker_pid`是隔离Node宿主，`process_session_id`是操作系统SID/Darwin sess；进程身份、信号和退出确认统一归[processes/](processes/AGENTS.md)，不与资源状态、聊天Session或输出消费状态混用。

传输授权从Manager的一次性grant经WebSocket接线交给Session，内部统一用`TerminalTransportGrant.transportOwnerRevision`表示发放时冻结的owner版本；它不表示模型命令代际、输出sequence或完成事件编号。`expiresAtUnixMs`是授权过期的绝对时刻。公开HTTP字段`owner_revision/expires_at`和状态字段`transport_owner_revision`保持原合同，Node只保存传输所需的版本影子，不成为领域owner。

关联变化时，Workspace owner只提交变更前后仍合法的不透明关联用于续准现有连接；Node不复制Thread归属。Session为这些连接替换当前授权对象，不修改原票据，未消费旧票据仍失效；只有被移除关联的连接收到4009。停止、删除和恢复同步不保留旧连接，同版本恢复同步也必须撤权。握手失败发送原错误后以4008关闭，不能留下未attach的开放socket。

原始WebSocket JSON只由`terminalInput.js`复用共享解析器解码一次，保留非有限数转null及负零转零的原语义，再直接进入纯协议schema投影。原生解析片段、Protobuf字段原值及未知type只留原服务诊断和cause；普通错误保留阶段、类别及静态消息/字段身份，日志次错不能替换原拒绝。未知扩展type仍在原已附加授权检查之后拒绝，不改变连接队列、一次性grant、PTY输入或detach顺序。

## 交互与命令事实

文本处理先区分“字节边界”和“命令协议语义”：前者归 `output/terminalUtf8Output.js`，后者归 命令状态模块及 SDK 公共标记过滤。两者只接收值并返回值，不持有资源或状态；Session决定何时解析并更新命令事实，Multiplexer决定输出顺序和消费窗口。展示文本只过滤含标记的整行，不替换原始buffer；输入标签是最后一个去掉首尾空白的非空行，不是命令执行结果。

输入标签按CR、LF或CRLF分行，先跳过尾部空白再定位最后有效行，不为全部输入做归一化或逐行分配；无换行走原生查询快速路径。Unicode空白只按trim语义处理，不把行内Unicode分隔符或ANSI当成新行。此结果只更新last_input，交给PTY及广播的输入仍是完整原文；全空白输入不清空既有标签及其来源时刻。

展示过滤按标记位置切除完整LF行，并保留普通正文的原始CRLF、单独CR及ANSI；不把整个缓冲拆成逐行数组。没有标记直接返回正文，有标记只拼接保留区间；该派生值不另设缓存或状态owner。

命令结束标记属于正在运行的模型命令，不属于普通交互输出。Session收到PTY输出时，仅在 `lastCommandStatus === "running"` 扫描保留缓冲；完成后停止扫描，正文记录、序号和广播仍照常进行。恢复记录中的命令状态推导继续由构造入口负责，不把输出回调变成通用历史扫描器。

退出码解析只保留最后一个匹配的数字文本，扫描结束后转换一次，不累计全部匹配数组；换行归一、ANSI处理及显式命令标记的字面量转义仍由同一纯函数负责。末尾残缺标记不覆盖之前的完整结果，缺省标记用于恢复读取，显式标记只匹配当前命令。

## 输出序号与消费游标

本地记录的`created_at/started_at/ended_at`是UTC ISO时间。输出事件的`timestamp`是Session接收消息的观察时刻，同次切块共享，重放沿用；顺序始终由`sequence`决定，不能用时间戳或进程启动标记代替。

Session内部用`outputSequence`表示已产生的最后输出，`modelReadThroughOutputSequence`表示模型已读到的位置（包含该条），`commandOutputBaselineSequence`表示命令写入前最后已有的输出。最后者不是该命令的首条输出，也不单独提供唯一命令代际；完成处理按`TerminalCompletionComparison`联合核对事件与基线。公开/落盘字段仍为`sequence/model_output_sequence/command_start_sequence`，完成请求中的`commandStartSequence`沿用同一基线含义，不与worker包号、UI ACK或传输授权版本混用。

输出身份分三层理解：processes内的worker按IPC包编号计费与回执，Session另行产生输出`sequence`供UI累计确认，聊天消息ID归业务层。processes不处理UI重放和socket窗口，output不拥有PTY句柄或进程回收。

输出的字节边界、增量重放与逐连接流控集中在`output/`，见[输出目录约束](output/AGENTS.md)。Session持有PTY事实与输出序号，output管理保留字节及各消费者的游标，协议编码仍只引用`@boxteam/plugin-sdk/terminal-protocol`。

## 状态观察与恢复落盘

Manager创建在首次等待前登记原容量队尾；关闭先停止新准入，等待该队尾排空，再处理最终终端集合。排队请求和异步cwd检查返回后重核准入，只有唯一合法intent可取得not_created回执；已登记Session的迟到就绪仍由原关闭任务持有。shutdown的一次默认5秒观察超时不取消原任务，重叠调用复用同一执行；全批资源和最终写盘真正排空后失败才允许显式重试。运行中PTY继续沿原合同脱开Worker并标记待恢复核实，未知启动不以Worker退出冒充停止证明。普通信号关闭失败保留HTTP管理入口并允许再次信号重试，致命错误仍退出1。

关闭观察到期返回当前创建排空、资源关闭或最终写盘阶段，以及仍未完成的已登记终端身份。原关闭任务即使在观察者到期后失败，也经唯一产品日志入口记录工作区、阶段、资源集合及完整原异常；日志再次失败聚合两份原错并保留cause。阶段与在途集合只用于本进程诊断，不成为资源或停止证明的第二份事实源。

唯一cwd解析使用异步stat，Manager和Session调用方全部等待同一实现。路径解析、原始诊断及cause、工作区外绝对路径和持久相对表达保持原合同；不另建同步兼容入口。线程池排队不会证明原生文件操作已取消，完整shutdown总期限与未知进程接管仍按OpenSpec后续验收。

cwd检查、PTY启动及启动失败清理的四个诊断出口共用`terminalEnvironment.js`的`recordTerminalFailure`；日志正常返回原错误，writer次错按发生顺序保留原错误和诊断异常。普通文件cwd拒绝仍保留原公开说明且不构造自引用cause；启动／清理双错作为内层原因整体保留。原unknown落盘、进程树停止证明、worker句柄及创建回执顺序保持。

Worker退出诊断也复用同一函数，日志次错延至原进程树停止尝试之后再传播，停止若也失败保留全部原因。原退出失败回调在日志次错时仍广播并等待状态保存，再让未能记录的诊断故障进入既有致命处理器；存储或广播再次失败保留各原异常。正常日志继续沿原后台处理合同，不新增错误队列、状态writer或恢复链；不以本片证明未知进程接管、所有异步事件或整个生命周期的错误闭包。

Manager拥有唯一在途状态保存：同轮请求共享批次确认，再取当前终端记录串行写入；写入期间新增请求由下一轮快照覆盖。每个调用只等待包含其状态的批次成功，后续输出不延长此前等待。快照或writer的同步、异步异常交给当前及尚未开始批次的等待方，不追溯已确认调用；释放在途Promise、保留待写标记，让后续显式保存可恢复，不缓存旧异常或自动重试。同尺寸resize也必须提交失败后尚未落盘的状态，或等待既有在途保存；干净的同尺寸请求不重复写入。

StateStore的`TerminalStateWriteSnapshot`只承载Manager本轮恢复记录；`.boxteam/terminal-manager/terminals.sqlite`是唯一恢复事实，使用SQLite WAL。主线程保留最近成功提交的不可变记录引用，仅比较字段和顺序，将变化记录交给独立Worker编码与事务写入，不复制未变化的输出正文。每批的增删、顺序和`updated_at`一起提交，确认后才推进差异观察；Worker意外失败后丢弃观察，下次显式操作重新读库。顶层`updated_at`在Manager组装记录前生成，不表示提交完成。关闭在最终保存后关闭数据库和Worker。

StateStore按实际阶段发布workspace/artifact/stage/code，真实位置与完整原异常保留在日志和cause。事务失败回滚整批，保留已提交记录，Manager释放在途保存后仍允许下一次显式请求，不自动重试。回滚或诊断也失败时通过AggregateError保留原异常，公开主错误码和阶段不变。真实PTY/HTTP验收通过SQLite事务失败核原进程身份、解除故障后的同尺寸保存和真实资源回收。

旧schema 3 JSON只允许停止终端服务后显式一次性导入：从应用根目录执行`node plugins/developer-tools/src/terminal/server/storage/migrations/v3_json_to_v1_sqlite.mjs --workspace <绝对工作区路径> --workspace-id <UUID>`。命令核对现有工作区身份、全部记录和唯一身份，要求目标库不存在，通过独占临时数据库和拒绝覆盖的原子发布完成导入；原JSON保留作离线原件。普通链路只有SQLite；目标库缺失但存在旧JSON时明确要求导入，不自动迁移、不双读双写。

Session 的 `toRecord()` 是恢复事实的唯一组装入口，供 Manager 落盘。SQLite v1 记录只存一份原始 `buffer`，可选的 `buffer_dimensions` 记录保留正文中已观测到的 PTY 尺寸变化及 UTF-16 偏移，最多保留 256 个边界。旧记录的正文仍可直接读取，缺失的历史尺寸不回填。`snapshot()` 派生 `display_buffer` 及过滤命令标记后的 `display_dimensions`。正文和尺寸边界均不进入普通列表；派生展示及从当前句柄取得的 `client_count` 和 `pty_worker_pid` 不落盘。

`/health`的`terminal_count`直接读取Manager当前资源Map的大小，含仍保留的非运行记录，与列表条目数量同义；它不是活跃PTY进程数。健康计数不生成、排序终端展示快照，也不读取或过滤输出buffer。

就绪前失败已取得原生PID时，Session先保留unknown和原身份，再复用`terminateForRelease`核实整棵进程树、worker退出及终态持久化；全部成功才签正式failed创建回执。停止失败保留原句柄，created/unknown可由原管理kill入口重试；没有PID的created不能伪报已终止，native未交付身份的接管仍为TODO。

Manager在调用Session.lifecycle.start前先经原writer发布created/unknown意图；就绪后沿原身份捕获和持久化链转为verified。首条意图写入失败时，只有原创建调用确认start尚未派发，才能将同一身份关闭为deleted/verified并签not_created；收尾也写入失败保留unknown与两份原错、不签回执。冷Manager缺少PID不能使用该原调用证明，也不能因缺少就绪记录将资源判为不存在。

资源摘要可补发 `creation_receipt`。它要求同一版本的运行状态与原启动时间已经由状态 writer 提交，且当前快照仍是已核实运行状态。工作区 owner 用该回执核对创建超时留下的原 lease。

历史配额只裁剪deleted/verified记录；unknown或reconcile_required即使已标deleted仍保留原身份、版本和恢复记录，不占已核实历史的256条配额。冷启动和新建之前共用此裁剪入口，不能借裁剪消除待核实操作或重新使用其资源身份。

Worker退出后，非运行unknown记录保留完整PID、系统会话与启动标记时，原管理kill/delete仍可进入同一停止链；无句柄时必须先核对当前PID、进程组、系统会话和启动标记，核验失败不发送信号，保留unknown与原身份。Backend重启不补造Worker或重建执行，缺少身份的记录也不借此获得停止许可。

Linux原根已退出且持久PID、进程组与SID保持原PTY根的同一身份时，继续交原进程树链核实整个SID；根缺失不代表后代停止。仍存在的PID身份不符或原身份不完整继续拒绝，不放宽其它平台的冷停止边界。

PTY自发退出也须经原Worker关闭入口确认宿主退出后才清除句柄，等待期间保留unknown；重叠kill/delete共享原Worker关闭任务，迟到退出处理不覆盖管理结果。退出处理失败统一标unknown，仅移除已确认退出的Worker；仍存活或未确认的原句柄交由既有停止链重试。进程树清理结果和Worker退出都确认后写verified，不写回插件关闭期间的待核实状态。旧Windows安装若已保存插件关闭期间的正常退出凭据，却仍遗留待核实状态，仅当原PID已消失才沿原恢复入口结清；这不授权终止任何冷记录的PID。

## 测试工作区

`terminalManager.test.js`的工作目录场景只使用本次正式输出根下的目录：工作区内子目录、工作区外的兄弟目录和移动后的新根均由fixture创建，不依赖宿主`/etc`等目录。目录链接在Windows用junction、Linux/macOS用dir符号链接；断言仍核对链接路径保留、越出工作区后的相对表达及缺失目录明确失败。链接类型选择不等于对应平台已经原生验收。

## 可修改内容

- 可以新增或修改终端 manager、HTTP 路由、WebSocket 协议处理和状态持久化逻辑。
- 可以维护测试友好的假 PTY 注入边界。
- 可以调整终端状态 DTO 字段，但要同步 Python 资源视图和前端 attach 页面。

## 不可修改内容

- 不要把主聊天前端组件放到这里。
- 不要直接依赖 FastAPI 容器或 Python 服务。
- 不要把终端状态持久化到 `.boxteam/terminal-manager/` 以外的位置。

## 规范

- 使用 Node.js ESM。
- 产品诊断统一使用 `@boxteam/plugin-sdk/logging`；独立启动时显式提供 `BOXTEAM_PROJECT_ROOT` 或从 application root 启动。PTY 和网页 console 原始输出不经过诊断等级过滤。
- 失败时返回明确 HTTP 错误或 WebSocket error 消息。
- detach 只断开客户端，不杀死 PTY；kill/delete 才终止终端。
- 保留“模板示例；在整理 `AGENTS.md` 时请保留此行。”这一行。
