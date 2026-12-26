## MODIFIED Requirements

### Requirement: 源码调试必须迁移现有工具并复用唯一业务 owner

系统 SHALL 将已有 Node Inspector JavaScript 调试的 adapter、Inspector 连接和目标进程执行迁至 workspace 范围 Debug 插件，Backend 经 Gateway 调用，不依赖 js-debug VSIX。Backend 原 owner SHALL 保留配置／活动方案、断点、动作时间线、配置来源对应的 Workspace 或精确 SessionThread 归属、权限、变量脱敏和审计。保留原 `/debug/node` 的 Thread 入口和原 20 个调试工具合同；追加的工作区入口与发现／选择工具复用同一 owner。Session-only 入口从 catalog 解析真实 main_thread_id，不以别名或当前焦点推断。

Workbench SHALL 沿原 Debug 服务／UI 经 Gateway 进入同一 Backend 调试 owner，再由 Gateway 路由插件；UI 和 Agent 操作同一 run，不创建第二断点集、调试配置权威或调试状态机。Agent 执行本身的暂停／断点／快照继续由原 Backend owner 负责。系统 SHALL 按目标已就绪的插件贡献、适配器和可用运行时声明 Node JavaScript 与 Python 源码调试能力。仅安装 Python 或在配置中出现 debugpy 不代表可用。

同逻辑调试类型 SHALL 沿插件贡献命名空间登记一个原 Debug factory，从冻结的调试 session／run 目标及插件绑定版本分发到原 Backend owner。标签与配置 schema SHALL 按目标版本投影，不因相同 type 合并字段或逐目标覆盖全局 factory；释放一个绑定不得删去其他绑定仍使用的 factory／投影，不伪造扩展描述或新增调试状态 owner。

目标和插件绑定版本 SHALL 在调试发起、首次异步配置解析前冻结，无目标时先沿原选择流程确认。配置解析／变量替换、session 创建、adapter 分发及已支持的 runInTerminal 等 factory 入口 SHALL 沿用该原启动上下文；尚无 session 时不得凭 folder、同名配置或当前焦点猜目标。解析使用原目标 owner 的已支持规则，绑定失效或版本变化明确拒绝，不改投或开放任意用户配置 Provider。

Python 调试 SHALL 由相同工作区范围的调试插件管理目标端 debugpy 适配器、启动器及脚本进程，服从同一运行准入、断点修订、暂停代际、权限与回收规则。运行绑定目标、实际语言、方案修订及插件实例，显式重启须先核实原运行结清。旧引用不能命中新运行，协议连接中断不能当作进程退出或重放有副作用操作的依据。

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
- **THEN** 原业务正常处理且不因此创建源码调试目标；未就绪或不支持的能力明确拒绝，不回退 VSIX 或 Backend spawn

#### Scenario: 远端解释器与插件实例绑定

- **WHEN** 本地和远端有同名工程及相同相对路径，在远端启动 Python 时切换前端焦点或替换目标插件绑定
- **THEN** 焦点变化时仍只在原目标启动，原绑定失效则拒绝，不在本机解析远端路径。撤销一个插件绑定不停止另一目标的调试

#### Scenario: Python 调试进程树与恢复

- **WHEN** 分别在运行中关闭编辑器、显式停止、启动失败、插件异常退出和工作区关闭
- **THEN** 关闭编辑器只解除观察。停止、启动失败及工作区关闭后核实自有适配器、启动器及脚本子孙退出。插件异常退出由原进程管理和对账入口确认，证据不足时保持待核对，不另起替代运行，不影响隔离实例

#### Scenario: 断线期间运行已改变

- **WHEN** 在暂停 A 时发出的继续或求值回执丢失，连接恢复后已进入暂停 B 或运行已更换
- **THEN** 只核对原运行，旧暂停句柄失效，控制命令不自动重放。未经证实的操作不能报告为成功
