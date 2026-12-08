## MODIFIED Requirements

### Requirement: 可移植调试配置按工作区或 SessionThread 归属

Workspace `runtime.debug` SHALL 只定义 adapter 能力、默认值和可选 launch profile。Backend 调试 owner SHALL 按显式配置来源管理零到多份独立源码调试配置：Workspace 配置归来源工作区，Thread 配置继续归已校验的 SessionThread。每份配置包含稳定 ID、显示名、schema 版本、入口脚本、工作目录、参数、profile、断点、源码锚点和修订；其身份包含原生 Gateway／Workspace、来源及配置 ID，Thread 来源还包含精确 Session／Thread。选择配置或更新断点不得写入 Gateway 全局配置或改写 `runtime.debug` 默认值。

可移植配置正文 SHALL 不含归属 ID、PID、Inspector 地址、协议断点 ID、运行时验证、调用栈、变量对象或历史；归属由 owner 的登记确定。入口、工作目录与断点继续采用工作区相对路径和原文件 owner 校验，不从物理路径推断来源。已有 Thread 配置及活动方案选择不自动提升到工作区；未经明确授权不复制或移动到另一来源。保留原支持的 Thread 配置复制 API 和在已解析目标 Thread 配置目录放入可移植单文件的方式，沿原边界发现并校验，不增加新的扫盘范围。

后端重启 SHALL 恢复已保存配置与断点。运行只能按原进程声明和恢复引用核实：没有运行时返回 idle，已核实存活才允许重新附加，结果未知明确报告，不从配置或浏览器选择推断运行，也不自动重放启动。

#### Scenario: 配置在 Backend 重启后仍归原来源

- **WHEN** Workspace 和 Thread 各有一份同名配置，保存不同的跨文件断点后停止实例并重启 Backend
- **THEN** 两份配置各自恢复原身份、断点和适用选择，均不伪报仍在运行；其他 Thread 不因此获得私有配置

#### Scenario: 选择或编辑配置不修改默认值或同名配置

- **WHEN** 用户选择或编辑某份 Workspace／Thread 配置的入口、参数或断点
- **THEN** 仅所属配置有显式修改时更新，不影响 Workspace launch profile、同名配置或客户端焦点之外的启动选择

#### Scenario: 显式复制 Thread 配置不复制运行

- **WHEN** 用户调用已有跨 Thread 配置复制入口，或在受支持的目标 Thread 配置目录放入可移植单文件，且通过目标 Workspace 校验
- **THEN** 可移植内容按目标 Thread 的配置身份解析，不携带源会话动作历史、运行时连接或活动状态

#### Scenario: 未运行时切换活动配置

- **WHEN** 用户或 Agent 在有多套方案且当前没有活动运行时明确选择另一套适用方案
- **THEN** 该选择不会自动启动；后续显式断点操作和启动只命中所选配置

#### Scenario: 旧单文件调试配置不复活

- **WHEN** 会话节点仍存在不受支持的旧 `debug/node.json`
- **THEN** 不新增生产双读、自动扫描吸收或隐式兼容

## ADDED Requirements

### Requirement: 断点定义由单一配置 owner 保存

配置断点的新增、删除、启停与编辑 SHALL 只修改明确选择的配置，并校验访问权限、配置修订、源码归属及适用的源码版本。不得将基于旧源码行号的请求写入新版本。显式删除可以清空该配置的指定断点；展示投影、附加或空的客户端列表不得删除权威断点。一个修改只向该配置的适用运行同步，不影响其他配置。源码锚点、失效状态和现有断点能力边界继续适用；运行时验证、实际绑定行和命中计数不成为另一份配置定义。

#### Scenario: Agent 与人同时修改同一文件

- **WHEN** Agent 先为配置 A 保存断点，随后 UI 从旧修订提交另一次编辑或以空缓存附加 A
- **THEN** 附加不写入；旧修订的修改得到可识别冲突和权威结果，不清掉 Agent 的断点。对其他配置没有副作用

### Requirement: 调试运行由配置来源管理而不是由观察者管理

每个受管运行 SHALL 有独立 run ID，绑定准确配置身份、已解析启动选项和插件版本。Workspace 配置在其来源工作区的生命周期内最多有一个未结清运行；不同 Workspace 配置可并发。同一 Thread 的原单运行与准入规则保持。已有 Workspace 运行时的普通启动 SHALL 返回可附加的实际运行或明确冲突，不暗中替换；用户有权显式停止或重启时才改变生命周期，且新运行不能冒充旧运行。

附加、断开、切换焦点、刷新、关闭任何编辑器或 Agent Turn 结束都不改变运行归属。Workspace 运行不得绑到临时或默认 Thread，不成为无关 Thread 的驻留或删除 blocker；由所属 Workspace 停机／移除、显式停止及原恢复机制核实结清。已有 Thread 运行仍由其 Thread 生命周期控制。未知退出不得以连接关闭、PID 或超时猜为终态。

#### Scenario: 工作区运行没有聊天标签也能启动

- **WHEN** 用户从原生入口选定 Workspace 配置而没有打开 Thread，后端启动成功后关闭前端
- **THEN** 工作区后端继续管理相同 run，不产生代挂 Thread；有权时可再次附加，显式停止或所属 Workspace 停机后由 owner 核实退出

#### Scenario: 多次启动、过期引用和保留旧进程

- **WHEN** A 已有未结清运行，用户再次按启动；或者显式重启后再尝试用旧引用附加
- **THEN** 再启动不生成第二个 A；旧引用不解析到新 run，若旧进程终态无法核实则不创建替换实例；另一配置 B 的运行不受影响

## RENAMED Requirements

- FROM: `### Requirement: Multiple portable debug configurations are stored at session scope`
- TO: `### Requirement: 可移植调试配置按工作区或 SessionThread 归属`
