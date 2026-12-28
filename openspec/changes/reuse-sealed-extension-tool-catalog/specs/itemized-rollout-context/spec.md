## MODIFIED Requirements

### Requirement: Provider ToolSet 与扩展工具目录必须分别封存且共同可重放

`ToolSetRef` SHALL只封存Provider `tools`中可见的直接工具和固定`invoke_extension_tool(tool_name, arguments)`信封；内层ExtensionToolCatalog、MCP目标schema/description、连接generation和target执行权限 SHALL不作为ToolSetRef manifest或Provider信封description的一部分。每次model-call assembly SHALL另封存`ExtensionCatalogBindingRef`及相同激活边界的MCP指引source revision，绑定精确owner、model-call、catalog semantic hash、稳定target/schema identity、策略revision和受保护snapshot ref。目录变化 MAY生成新plan/binding及尾部user-role指引delta，但在Provider ToolSetRef不变时 MUST不生成`toolset_changed` epoch。retry、restore与history MUST使用封存binding；fork历史另核目标本地snapshot归属与原封存binding/lineage，不读取当前MCP目录或悄悄路由到同名新target；binding自身不成为canonical Turn item，不计入`item_count`或`elapsed_ms`。

由同一模型请求发出的扩展工具调用 MUST 优先复用该请求准备阶段已经解析和校验的不可变目录绑定。需要从持久快照恢复时，同一个恢复批次 MUST 共用原请求目录的一次恢复及完整性校验。目录查找 MUST 按调用所属的原封存请求精确定位，单个调用不得再次读取、重建或计算整份目录的摘要。每个调用 MUST 独立核对调用来源、目标身份、原连接执行资格、当前执行权限和本次参数。缺失或不一致的原绑定 MUST 明确失败。

#### Scenario: MCP目录变更不改变Provider工具集合

- **WHEN** MCP目录新增/删除target，下一资源激活边界取得新目录与派生指引，而直接工具和信封schema均不变
- **THEN** 新assembly保留原ToolSetRef与prefix epoch，以独立user-role source item追加指引delta并封存新的ExtensionCatalogBindingRef；同epoch父wire bytes逐字节相等

#### Scenario: 普通请求没有完整重放副本

- **WHEN** 原请求只在内存冻结，展示和普通 Rollout 提交尚未结束，同一批出现只读查询及需要审批的外部写操作
- **THEN** 已准入的只读查询可使用该批冻结目录。外部写操作在必要批准及原绑定、目标和参数证据提交前不能执行。允许冷恢复的操作沿原绑定与回执核验，不依赖日志或整份请求 hash。无证据不能按当前同名目标重做
- **AND** 目录、授权和原连接分别核验。精确操作仍需要的绑定随引用保留，调用批次结束只释放无依赖的内存引用

#### Scenario: 恢复旧扩展调用

- **WHEN** 旧sealed model call的`invoke_extension_tool`调用在MCP重连、目录变更或进程重启后收敛
- **THEN** dispatcher按旧binding精确解析并用有效generation lease与最新权限返回真实terminal结果或明确拒绝；tool result与原tool_call_id配对且保存内部target/schema revision，不能用当前同名target替换或重放为另一工具

#### Scenario: 同一模型响应的扩展调用共享封存目录

- **WHEN** 同一模型响应发出多个扩展工具调用，包括并发调用
- **THEN** 所有调用复用请求准备阶段的封存绑定，逐调用目录快照读盘、整目录重建和整目录摘要重算均为零，各调用返回自己的真实结果

#### Scenario: 同批恢复继续检查每个调用的执行资格

- **WHEN** 多个调用恢复后仍属于同一次原模型请求，其中一个目标已撤权或原连接资格已失效
- **THEN** 同批调用共用原封存目录的一次恢复及完整性校验，撤权或失效调用明确失败，其它调用按各自资格结算，当前目录中的同名目标不会接管原调用
