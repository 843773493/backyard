## MODIFIED Requirements

### Requirement: Gateway 拥有所有本地托管工作区

同一原生 Gateway、同一 BoxTeam Home 的本地托管工作区 MUST 默认并且只使用该 Gateway 唯一 owner 持有的常驻 Python Backend。显式声明为外部管理的本地后端、远端/联邦投影 MUST 保持原管理归属，MUST NOT 并入该进程。普通新增或启动只在无现有受管进程时通过原恢复链启动进程。另起后端选项如暂留 MUST NOT 生效。进程句柄和 generation 只由唯一 owner 持有；成员保留自身 UUID、根绑定、业务数据、配置、运行意图、路由和辅助运行时。

根由 Gateway 唯一 registry 绑定，不能从 URL、端口、路径或未登记的目标推断 owner。持久合同不重复保存根；Gateway 不读取工作区业务数据。

#### Scenario: 默认工作区启动
- **WHEN** Gateway 使用有效默认工作区启动
- **THEN** Gateway 启动该工作区、以其自身 UUID 将其注册为托管工作区，并提供后端重启操作

#### Scenario: 外部本地后端
- **WHEN** 工作区指向由用户管理的本地后端
- **THEN** Gateway 提供健康探测，但拒绝重启其进程

#### Scenario: 一个托管后端挂载多个工作区
- **WHEN** 一个托管后端进程按注册表挂载多个工作区
- **THEN** 每个工作区的业务身份独立，同一 Backend 的进程句柄只属于一个 owner；成员关闭不得提前关闭仍服务 sibling 的进程

#### Scenario: 相同 URL 不证明共享所有权
- **WHEN** 外部管理的本地后端与托管 target 使用相同 URL
- **THEN** 外部 target MUST 仍只可探测/转发，不成为 managed owner 的成员，Gateway MUST NOT 创建、重启或关闭其进程

#### Scenario: 普通新增工作区
- **WHEN** A 已挂载且用户普通新增本地工作区 B
- **THEN** Gateway MUST 登记 B 并在现有 Backend 初始化 B；只有 B 能处理业务后才发布其路由，PID 和 A 的路由不变；失败保留 B 的可重试状态，不影响 A

### Requirement: 按服务管理生命周期

共享 Workspace API 句柄 MUST 只由唯一 Backend owner 管理。Terminal、Browser 和其它工作区辅助资源继续按各自资源 owner 管理。仅移除或停止一个工作区时 MUST 只关闭它自身的辅助服务；进程级重启仍只替换 Workspace API，并保留原合同要求继续存在的辅助运行时。

#### Scenario: 仅重启后端

- **WHEN** 安全重启托管工作区后端
- **THEN** 该工作区的 Terminal、Browser 进程及服务 URL 保持不变

#### Scenario: Gateway 关闭或接管共享进程

- **WHEN** Gateway shutdown 或 generation handoff 涉及同一共享 Backend 的多个成员
- **THEN** Gateway MUST 排空全组路由引用，并且只关闭或转交该 Backend handle 一次；每个成员的辅助服务仍按原策略处理

#### Scenario: 移除工作区
- **WHEN** 用户移除已挂载的非默认工作区 B
- **THEN** Gateway MUST 只清理 B 的运行时和登记；其它成员的进程、辅助服务、路由和任务保持，B 的磁盘数据不删

### Requirement: 共享 Backend 生命周期必须显式确认完整 generation 和成员集合

进程级 restart/force 和其它影响完整进程的操作 MUST 继续在 owner 锁内确认匹配的 generation 和完整成员集合，并汇总全部成员的 blockers。普通单目标 start/stop/remove MUST NOT 隐式变成进程级操作；stop/remove 仍保护当前默认工作区。远端与外部管理入口遵守原授权。进程级 handoff、接管和恢复 MUST 按原 Gateway 权威完整挂载集合验证，不能用本机探测或成员请求猜测组归属。

同一 owner 串行重验 UUID、完整 generation／集合；不得遗漏或增加别的成员。默认保护同样适用于整组 stop。单目标启动不会复活已停止的无关工作区。

#### Scenario: 普通单 target 不能重启 sibling
- **WHEN** 通过单目标入口请求重启共享进程，未确认完整组
- **THEN** 返回 blocked 和真实影响范围，旧 generation、成员和 sibling 业务保持

#### Scenario: 完整组前置条件匹配

- **WHEN** 同一 owner 锁内校验请求 generation 和完整成员集合均匹配
- **THEN** Gateway MAY 执行整组生命周期，并报告完整影响集合；只匹配路径 target 不足以授权执行

#### Scenario: 陈旧请求或并发整组动作
- **WHEN** 进程级重启持有陈旧成员确认或陈旧 generation
- **THEN** 必须在副作用前拒绝，不扩大到后来加入的成员

### Requirement: generation 内成员可独立挂载和卸载

进程 generation 标识进程，不再锁死成员集合。Gateway MUST 在唯一 owner 内协调在线挂载/卸载与进程换代，使用既有本机 runtime 授权及进程身份。受管成员的根来自唯一 registry binding；MUST NOT 猜测根或建立第二份持久化成员权威。停机工作区仍可在 Gateway 登记，重启不擅自复活已停止成员。既有多个旧受管进程收敛时，不允许同一 Workspace 同时由旧、新进程写入。

safe stop/remove MUST 只停止目标准入、排空目标既有任务和路由引用；超时恢复准入并返回准确的目标 blockers。force MUST 明确确认，仅在原 owner 持久化该成员受影响执行后方可关闭，并等实际引用释放。卸载 MUST 先确认 Workspace lifecycle、该成员 catalog 和锁结清，再提交其路由及运行意图；删除时目标登记和成员合同同一发布，非提交不得报成功。进程不重启，其他成员不重发租约。

已停机的 owner 可单独修改目标的停机意图或移除登记，不重新启动业务进程。登记移除、子节点解绑和剩余合同使用原 SQLite CAS；未提交失败保留旧权威，已提交的观察者错误不能回退。最后一个可移除成员退出时关闭空进程，不启动空 mount；当前默认工作区仍受保护。外部管理和远程 target 保留原控制面归属。

新启动或挂载所需的 `.boxteam` 类型和写入条件 MUST 由 Workspace 生命周期在目标工作区校验并提供实际结果。Gateway SHALL 负责登记根绑定、身份、成员范围和进程代次。停止或移除已挂载成员及纯停止进程的入口 MUST NOT 以新挂载的业务目录写入预检挡住排空；实际停机所需的持久化、受影响执行结算和资源释放失败仍 MUST 如实报告。涉及新代次挂载时继续核验完整目标集合和原准备合同。

#### Scenario: 业务目录不满足挂载预检时停止现有成员
- **WHEN** 已挂载且允许停止的目标，或同组其他成员的业务目录不满足新挂载所需的写入条件，用户请求停止该目标
- **THEN** 请求仍进入原目标排空和关闭，由实际结算结果决定成功或失败；不在 Gateway 因新挂载预检提前拒绝，也不改变其它成员的路由

#### Scenario: 停机共享组删除非末成员后恢复
- **WHEN** 已停机共享组删除一个成员
- **THEN** 原 owner 更新剩余合同和 generation，不启动 Backend；之后沿原启动入口恢复

#### Scenario: 停机退出的清理或发布失败

- **WHEN** 停机成员退出的进程/辅助清理、身份校验或原子发布失败
- **THEN** 系统 MUST 保留旧 generation、完整成员和 target 登记并报告原因，不重新启动旧组；提交后的观察者错误不得回退已提交权威

#### Scenario: 远程 target 转发清理失败

- **WHEN** DELETE 远程 target 的 SSH 转发清理失败
- **THEN** Gateway MUST 返回真实失败并保留 target 登记及未清理转发供重试，MUST NOT 先删除 target 后留下失去归属的转发

#### Scenario: 删除最后成员被活动任务阻挡

- **WHEN** safe DELETE 删除最后一个可移除托管成员，而 Backend 仍有 Job、tool、background 或代理引用 blocker
- **THEN** Gateway MUST 返回 HTTP 409 的完整 typed blocker 结果，撤销 drain 并保持原 owner、target、运行意图与进程，不经 registry.remove 绕过阻塞

#### Scenario: 强制删除最后成员先持久化中断

- **WHEN** 调用方确认匹配完整 generation 与成员集合，并显式 force 删除最后成员
- **THEN** Backend MUST 先持久化受影响执行的 interrupted 状态，再唯一关闭 handle、清理所属辅助服务并释放 owner/target，且不创建空 mount 进程

#### Scenario: 缺省目标集合不能退出全部成员
- **WHEN** 请求省略 `desired_workspace_ids`，或旧入口显式提供该字段
- **THEN** 缺省不是整组退出；旧的完整目标集合输入不得生效

#### Scenario: 发起成员可以退出完整组
- **WHEN** 用户通过工作区自身入口停止或移除一个可移除成员
- **THEN** 只退出指定成员；若最后一个成员退出，只关闭原 owner

#### Scenario: 显式加入共享组
- **WHEN** 用户启动已登记而未挂载的本地托管成员
- **THEN** 使用当前 Backend 独立挂载，不暂停已运行成员

#### Scenario: 移除一个共享成员
- **WHEN** 安全移除共享进程中的可卸载成员
- **THEN** 只关闭该工作区，保持进程 generation 和其它成员的路由

#### Scenario: A 正在使用时增减 B
- **WHEN** A 正在执行或被观察，B 被挂载再卸载
- **THEN** A 的执行、事件流、端口和 generation 持续有效；B 的数据保留，之后可独立重新挂载

#### Scenario: B 排空或启动失败
- **WHEN** B 的 safe 操作有 blocker，或者 B 的启动失败
- **THEN** 只报告 B 的准确状态；操作重试沿原 owner，MUST NOT 重启 A 或留下第二个 B 写入者

#### Scenario: 读取健康状态与未提交的挂载交错
- **WHEN** A 的健康响应取样时 B 正在挂载，响应到达前 B 的挂载已撤销
- **THEN** Gateway MUST NOT 仅因该瞬时挂载摘要与已发布合同不同而将 A 或共享进程标记为故障；成员回执、进程级启动和接管仍校验完整集合

### Requirement: 重启状态对账

Workspace API MUST 在启动时对账已持久化的执行状态，不能保留没有活动 owner 的 running 记录。共享 Backend 进程故障使当前 generation 的成员路由失效，各成员报告真实离线错误。恢复由原 Backend owner 发起一次，按 Gateway 已提交的登记解析 UUID 和根，不扫描磁盘或按端口猜测。

热接管、显式进程级恢复及进程级配置换代 MUST 校验完整目标成员集合。正常 Gateway 冷启动也须完整校验本次计划启动的集合，但可依据下述两个场景，在确认原进程退出后排除根已不存在的成员。不允许以绑定缺失、身份冲突或未核实的候选挂载代替缺根处理。

#### Scenario: Job 执行期间后端退出
- **WHEN** 启动时发现来自上一 runtime generation 的已持久化 running Job
- **THEN** 系统记录可观察的 interrupted 状态，而不是继续把 Job 显示为 running

#### Scenario: 共享进程退出与启动恢复
- **WHEN** 共享 Backend 退出或 Gateway 需要恢复该 owner
- **THEN** Gateway 只从已提交的登记恢复，验证本次启动的目标集合及实际挂载后才发布路由；身份不符或实际成员不符时报告错误，不能冒充已验证成功

#### Scenario: 成员变更中途进程退出或 Gateway 崩溃
- **WHEN** 正常冷启动发现持久合同与原进程的在线挂载不一致
- **THEN** 只允许核实原安装域、generation、PID 和原进程归属后关闭并等待它退出，再从已提交的登记恢复；候选热接管不得放宽完整成员校验

#### Scenario: 冷启动时某成员的工作区根已缺失
- **WHEN** B 的登记根已不存在，而 A 的根与身份正常
- **THEN** B 保留登记和明确的离线错误，不阻止 A 恢复；原根及身份恢复后可显式启动 B

### Requirement: Backend 生命周期中的成员引用必须使用统一工作区身份

成员、blockers、受影响范围、进程确认、配置 fan-out、接管和启动恢复 MUST 使用工作区自身 UUID；跨 Gateway 同时保留原生 Gateway 归属。owner、generation、lease 和 fencing 不代替工作区身份。热接管严格验证完整运行集合；正常冷启动能在旧进程结算后排除缺失根，再验证候选进程实际挂载的完整集合。不扫描磁盘或按端口猜归属。

#### Scenario: 共享 Backend 的 sibling 阻塞
- **WHEN** 工作区 A 发起重启，而同一 Backend 的工作区 B 仍有活动执行或代理流
- **THEN** 系统用 A、B 的真实 UUID 返回完整影响集合和 B 的 blockers；未经完整组确认不得强制中断，超时后旧 generation 与挂载集合保持可用

#### Scenario: Gateway 重启后恢复共享 Backend
- **WHEN** Gateway 从持久的原生身份合同恢复托管运行时
- **THEN** owner 只恢复一次；只发布身份及挂载匹配的成员，不创建旧工作区别名

## ADDED Requirements

### Requirement: 工作区列表只读取所需的控制面与健康状态

仅查询登记时 Gateway SHALL 返回原登记投影，无需访问 Workspace 业务 API。请求健康检查时 SHALL 读取适用目标的健康状态。工作区列表、入站目录和运行诊断的普通健康投影 MUST NOT 因健康响应成功再发起配置应用状态查询。需要配置应用状态的消费者 SHALL 通过已选连接向该 Workspace 的现有配置 owner 读取。

#### Scenario: 联邦入口读取登记和健康状态

- **WHEN** 客户端读取已登记工作区，随后显式请求检查其中一个工作区的健康或打开该工作区的配置状态
- **THEN** 登记读取无业务请求，健康检查无配置补读，配置读取只到达已选目标 Workspace 并报告其原结果

### Requirement: 已发布 Backend 的健康观察不提交生命周期状态

普通列表和诊断 SHALL 报告取得的探测结果与错误，MUST NOT 从单次超时、连接失败、异常响应或已经过期的探测结果直接写入整组故障状态、撤销路由租约或触发重启。当前进程 owner SHALL 在原生命周期边界核实进程、generation 和适用的成员范围，再对确证的组级故障发布状态并失效相关租约。新候选发布前仍执行原完整组健康与身份核验。

#### Scenario: 单成员探测异常而共享 Backend 仍可用

- **WHEN** 工作区 A 的普通健康探测返回连接错误或无效响应，同进程的 B 仍能处理请求
- **THEN** 列表报告 A 的探测错误，不修改共享进程的故障登记，B 的业务请求和已有观察保持有效。后续成功读取可以恢复健康展示，无需重启

#### Scenario: 原进程故障或旧探测迟到

- **WHEN** 当前进程 owner 确认共享 Backend 已退出，或列表等待中的旧代探测在新代发布后返回
- **THEN** 确证退出沿原 owner 发布并撤销故障代的租约，旧代探测不会影响新代登记与路由

## RENAMED Requirements

- FROM: `### Requirement: generation 内 mount 集合不可变且成员变更必须整组切换`
- TO: `### Requirement: generation 内成员可独立挂载和卸载`
