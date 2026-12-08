## MODIFIED Requirements

### Requirement: 源码调试必须迁移现有工具并复用唯一业务 owner

系统 SHALL 将已有 Node Inspector JavaScript 调试的 adapter、Inspector 连接和目标进程执行迁至 workspace 范围 Debug 插件，Backend 经 Gateway 调用，不依赖 js-debug VSIX。Backend 原 owner SHALL 保留配置／活动方案、断点、动作时间线、配置来源对应的 Workspace 或精确 SessionThread 归属、权限、变量脱敏和审计。保留原 `/debug/node` 的 Thread 入口和原 20 个调试工具合同；追加的工作区入口与发现／选择工具复用同一 owner。Session-only 入口从 catalog 解析真实 main_thread_id，不以别名或当前焦点推断。

Workbench SHALL 沿原 Debug 服务／UI 经 Gateway 进入同一 Backend 调试 owner，再由 Gateway 路由插件；UI 和 Agent 操作同一 run，不创建第二断点集、调试配置权威或调试状态机。Agent 执行本身的暂停／断点／快照继续由原 Backend owner 负责。首批 SHALL 只宣称实际验证的 Node JavaScript 能力，Python 插件运行时不代表 Python 源码调试可用。

同逻辑调试类型 SHALL 沿插件贡献命名空间登记一个原 Debug factory，从冻结的调试 session／run 目标及插件绑定版本分发到原 Backend owner。标签与配置 schema SHALL 按目标版本投影，不因相同 type 合并字段或逐目标覆盖全局 factory；释放一个绑定不得删去其他绑定仍使用的 factory／投影，不伪造扩展描述或新增调试状态 owner。

目标和插件绑定版本 SHALL 在调试发起、首次异步配置解析前冻结，无目标时先沿原选择流程确认。配置解析／变量替换、session 创建、adapter 分发及已支持的 runInTerminal 等 factory 入口 SHALL 沿用该原启动上下文；尚无 session 时不得凭 folder、同名配置或当前焦点猜目标。解析使用原目标 owner 的已支持规则，绑定失效或版本变化明确拒绝，不改投或开放任意用户配置 Provider。

#### Scenario: 调试配置解析期间切换焦点或绑定版本
- **WHEN** B1 发起调试并开始异步配置解析／变量替换，session 尚未构造时用户切焦点至 A1，或 B1 原插件绑定版本发生变化
- **THEN** 前者的解析和后续 adapter 仍使用冻结 B1 上下文，零 A1 参数或变量；后者明确拒绝失效启动，不按新版本或另一目标继续，也不创建错误目标进程

#### Scenario: 同调试类型在两个目标分别运行
- **WHEN** A1 v1／B1 v2 同逻辑调试类型的标签及配置 schema 不同，分别启动调试后解除 A1 绑定
- **THEN** 两个 session 分别使用原目标版本的配置并路由各自 Backend run；A1 解除只释放自身资源，B1 factory／schema／既有 run 保持，旧 A1 句柄不删除 B1 注册

#### Scenario: UI 与 Agent 操作同一 Node 调试运行
- **WHEN** 用户在原 Debug UI 启动工作区 Node 脚本并停在断点，有权的 Agent 随后发现并附加该 run、读取变量和继续运行
- **THEN** 两者使用同一 run、断点和时间线；目标进程由插件创建，原工具结果按原 call ID 结算，Gateway 不写调试业务历史，另一 Thread 的 run 不受影响

#### Scenario: Agent 执行暂停不创建源码调试器
- **WHEN** 用户暂停 Agent 并查看其停止快照，或仅浏览调试配置列表
- **THEN** 原业务正常处理且不因此创建源码调试目标；未实现的 Python 调试请求明确拒绝，不回退 VSIX 或 Backend spawn

### Requirement: DAP 必须遵守原调试时序和真实能力边界

自有 Debug 接入 SHALL 处理 initialize／能力协商、launch／attach／configurationDone、源码与断点、threads／stackTrace／scopes／variables、继续／单步／暂停／evaluate、输出及停止／继续／终止／退出事件、错误和取消。启动须在 Backend 应用权威配置与初始断点后按实际协议完成握手，不依赖 Workbench 之后发送断点。附加只针对后端已发布、可校验且获授权的精确受管 run；握手返回当前状态与后续事件，不重放启动、继续或断点写入。附加态的 `configurationDone` 不释放已暂停目标。显式断点修改及 logpoint／验证结果 SHALL 映射到原配置 owner，禁止以本地全局集合或附加时的空列表写回；协议需要按文件替换时也只能使用对应配置的权威修订，不能借此覆盖并发变更。未实现选项不宣称支持；restart、runInTerminal 等能力须逐项验证，如提供 runInTerminal，目标只由精确归属的 Terminal 插件创建。

调试 run、服务 instance_id 和暂停代际 SHALL 分离；frameId／variablesReference／sourceReference 等协议句柄限定合法 run 及有效代际，源码 URI／版本沿原资源 owner，不能用远端路径伪造本地 file URI。依赖暂停的控制 SHALL 绑定操作者已见的暂停代际或等价的后端句柄，不能在请求送达后用新暂停补齐缺少的上下文；UI／Agent 竞争由同一 owner 裁定。初始暂停快照只发送给附加方，不让已连接观察者再次收到该暂停事件。disconnect、detach 和 terminate SHALL 区分，关闭 UI 不自动终止目标；显式终止／重启核实实际自有目标退出，不强杀未经授权的 attach 外部进程。断连不视为退出，launch／continue／evaluate 结果未知不得自动重放。

#### Scenario: 初始化断点和旧变量引用
- **WHEN** 用户已保存源码断点，Backend 按配置启动后 UI 附加，随后在真实暂停读取变量，再继续并使用旧 variablesReference
- **THEN** 沿后端原断点验证结果及当前暂停初始化，继续后旧引用明确失效，不返回另一暂停或 Thread 的值；源码跳转使用正确目标 URI

#### Scenario: 有副作用求值响应丢失
- **WHEN** evaluate 已使目标计数器递增但响应丢失，之后 Backend 重连原调试服务
- **THEN** 原结果为已知或未知，计数器不因自动重放再次递增；仅按实际能力查询原 run，不假报旧工具执行恢复，显式 stop 后核实自有进程退出

#### Scenario: 附加保持已暂停运行且不写入断点

- **WHEN** Agent 的受管运行已暂停且保存了断点，新的 Workbench 客户端无本地断点缓存并附加该 run
- **THEN** 先获得真实暂停和已有配置断点，零再次启动、零自动继续、零断点写入；随后事件沿同一授权 run 交付，普通断开不停止运行

#### Scenario: 关闭前端与显式停止有不同效果

- **WHEN** 用户先断开已附加的运行或关闭客户端，随后重新附加并显式停止
- **THEN** 前者只释放该观察连接，所选运行保持真实状态；后者由同一 owner 核实进程退出后返回终态，不影响其他运行
