## MODIFIED Requirements

### Requirement: 领域 owner 是跨 Turn 资源的唯一权威

每项跨 Turn 资源 MUST 具有稳定的 `resource_id`，并由对应领域 owner 权威维护资源状态、保留范围、不可变创建来源、当前 Thread 关联、operation lease 和外部副作用。保留范围 MUST 是 `thread` 或 `workspace`。Browser、Terminal 等 Agent 资源创建工具 MUST 暴露 `retention_scope` 参数且默认值 MUST 为 `thread`；省略该参数不得隐式创建持久资源。用户或工具参数明确选择 `workspace` 时，资源才可在创建时持久化；从真实 Thread 创建的资源 MUST 保留不可变来源 `(session_id, thread_id)`。仅当用户按持久浏览器合同直接从工作区创建 Browser 时，该资源 MUST 为 `workspace`，其来源 Thread MUST 为空，初始无 Thread 关联；后续 attach 不得改写创建来源。用户或明确的工具操作也可将已有 `thread` 资源提升为 `workspace`。Thread 范围资源只关联其来源 Thread；即使解除关联，owner 仍 MUST 保留来源身份以便 Thread unload 或 Session 删除时清理。`workspace` 资源可以关联同工作区内零个或多个 Thread。工作区持久记录 MUST 存在于 `${workspace_abs_path}/.boxteam/` 下的 owner 存储，并独立于 Session 物理目录；Session/Thread 只保存可解析的资源引用，不复制资源详情或运行句柄。通用 Registry MUST 只向 owner 查询、路由命令并投影结果，不得另存生命周期事实、推断资源是否停止或绕过 owner 修改外部资源。

本 requirement 中的 `workspace_id` 身份与「哪个工作区」的确定方式 MUST 以 `add-multi-workspace-backend-mounting` change 的**已挂载工作区注册表**与显式寻址载体为准：一个后端进程 MAY 挂载多个工作区，`${workspace_abs_path}` MUST 由显式 `workspace_id` 解析得到，MUST NOT 依赖「当前激活工作区」；来源 `(session_id, thread_id)` 所属工作区 MUST 一并作为显式身份保留，跨工作区引用 MUST 使用寻址层身份而非进程激活态。

#### Scenario: 聚合查询返回 owner 当前权威投影

- **WHEN** 用户通过工作区资源 API 请求资源列表，且资源 owner 可用
- **THEN** 每个资源的类型、保留范围、关联和生命周期状态均来自对应 owner 的当前权威记录，聚合器不生成或持久化第二个资源状态

#### Scenario: 资源 owner 不可用时列表不能伪装为空

- **WHEN** 工作区资源列表需要查询的领域 owner 不可用或无法核对状态
- **THEN** API 明确返回 owner 错误或带有明确缺失类型的不完整结果，不得把故障静默投影为资源不存在或空列表

#### Scenario: Agent 资源创建默认非持久化

- **WHEN** Agent 使用 Browser、Terminal 或其它跨 Turn 资源创建工具，且未指定 `retention_scope`
- **THEN** 资源以 `thread` 范围创建并关联精确来源 Thread；工具不得把省略参数解释为 `workspace`

#### Scenario: Agent 显式选择持久范围创建资源

- **WHEN** 用户从现有 Thread 明确要求持久化，或 Agent 工具调用显式指定 `retention_scope=workspace`
- **THEN** owner 创建 `workspace` 范围资源并关联来源 Thread；后续 Thread unload 不会删除该资源

#### Scenario: 用户直接创建工作区持久浏览器不伪造来源 Thread

- **WHEN** 用户未打开会话，从选定工作区创建持久浏览器，随后关联、解除关联或删除使用过该资源的 Thread
- **THEN** 工作区列表在原 Browser owner 下返回该资源及真实关联，来源 Thread 始终为空，按来源 Thread 过滤不会误命中，解除关联或删除 Thread 不会删除资源或 Chromium 资料
