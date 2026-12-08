## MODIFIED Requirements

### Requirement: Workspace 配置按生效范围分类

Workspace SHALL（必须）为有效配置路径声明可观察的生效范围。模型、Agent 和开发运行参数的变化 MUST（必须）至少对后续 Job 生效；默认 Agent 的变化 MUST（必须）只影响后续依赖该默认值的首次受理；UI 和按请求读取的配置变化 MUST（必须）对后续读取生效；当前 Job、已创建 Thread 的既有选择和已经建立的请求 MUST（必须）保持原语义。产品诊断日志 SHALL 属于 Gateway 的 `logging.runtime`，不再由 Workspace logger 决定，日志等级与格式不属于 Workspace 必须重启的配置。已完成安全替换验收的 MCP Server 连接字段 SHALL（必须）按工作区受控热应用，通过目录激活边界影响后续模型调用，不重建正在运行的 Agent 或改投已封存调用；未覆盖的依赖 MUST（必须）继续明确分类为需重启，不得将未知字段一律当作可热应用。

#### Scenario: 修改模型或 Agent 配置

- **WHEN** 有效 llm 或 agents 配置热重载成功
- **THEN** 后续 Job 使用新配置，正在运行的 Job 不被替换或重建

#### Scenario: 修改默认 Agent

- **WHEN** 有效 default_agent 发生变化
- **THEN** 新建会话使用新的默认 Agent，已有 Thread 继续使用其已持久化的 Agent 标识

#### Scenario: 修改已被启动时缓存的运行时依赖

- **WHEN** 修改按当前有效策略仍不能安全替换的 Workspace 运行时依赖
- **THEN** 系统报告 Workspace backend restart required，并不得声称该配置已经即时生效

#### Scenario: 修改产品日志等级

- **WHEN** 用户修改 Gateway 有效 `logging.runtime.level`
- **THEN** 系统走产品进程日志热应用，不要求重启 Workspace，也不改变工作区业务配置的合并顺序

#### Scenario: 修改受支持的 MCP 连接配置

- **WHEN** 有效 MCP 服务绑定、已登记连接参数、认证引用、enabled 或增删变更通过相应监督替换验收和候选准备
- **THEN** 在当前工作区受控切换、确认 active 后对后续允许边界生效，其他工作区和旧封存调用保持各自身份

#### Scenario: Server 根路径不能放行未登记字段

- **WHEN** 分类尚未登记的 MCP Server 子字段或监督字段，或者候选包含当前 schema 不接受的字段
- **THEN** Server 增删规则不递归放行未知子字段，未登记路径保持需重启分类；schema 无效候选明确报告 invalid_config，上一份 active 快照、连接和已提交事件保持原样，不将先前应用路径说成本次字段已应用

### Requirement: 配置来源必须与非配置控制面状态分离

系统 SHALL（必须）为每一种修改入口声明来源层、权威存储、expected revision/digest、是否产生配置事件和生效范围。用户级/工作区级 JSONC 与配置 API/UI 修改配置层时进入对应配置域 SQLite 和配置事件流水线；工作区 SessionDefaults、Thread 当前 Agent 与模型方案、Gateway 用户 UI 视图状态、registry 手动 CRUD 和远程投影 MUST（必须）保留在各自控制面，并不得伪装成 Gateway/Workspace 配置提交。

#### Scenario: Workspace runtime override API
- **WHEN** API/UI 修改一个明确属于 Workspace runtime override 的配置字段
- **THEN** 请求携带 active/layer expected revision，更新 Workspace 配置 SQLite 层并产生配置事件，按该路径策略决定后续 Job/会话或重启生效

#### Scenario: Thread 级 Agent 设置
- **WHEN** 用户只修改某个既有 Thread 的 Agent 或模型方案
- **THEN** 系统使用 Thread 选择的权威存储和 revision 更新该 Thread，不修改 Workspace `default_agent`，也不产生 Workspace 配置事件

#### Scenario: Gateway 用户 UI 设置
- **WHEN** 用户修改只影响个人界面布局或视图的 Gateway 设置
- **THEN** 系统使用 Gateway 用户视图状态存储和 view revision 更新，不改变 Gateway runtime 配置，也不产生 Gateway 配置事件

#### Scenario: registry 手动 CRUD
- **WHEN** 用户通过 registry CRUD 手动创建、更新或删除目标
- **THEN** 系统使用 registry revision 和 owner=`manual` 执行控制面变更；Gateway 配置 watcher 不得把它当成 config owner 或覆盖该目标
