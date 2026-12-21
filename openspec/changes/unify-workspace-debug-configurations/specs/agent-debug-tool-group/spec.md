## MODIFIED Requirements

### Requirement: Agent exposes a compatible debugging tool group

系统 SHALL 在启用该能力的扩展工具组中注册以下 16 个 DebugMCP 兼容执行工具：

```text
start_debugging
stop_debugging
step_over
step_into
step_out
continue_execution
pause_execution
restart_debugging
add_breakpoint
add_logpoint
remove_breakpoint
clear_all_breakpoints
list_breakpoints
list_variable_names
get_variables_values
evaluate_expression
```

系统还 SHALL 注册 `list_debug_configurations`、`create_debug_configuration` 两个工作区配置工具，以及 `list_debug_runs`、`select_debug_run` 两个运行发现与选择工具。

工具的模型可见输入 schema SHALL 不包含 `session_id`、`job_id`、`adapter`、`launch`、`runtime`、`program`、`inspectorPort`、`debugpyPort`、`vscodeSessionId`、`threadId` 或 `frameId` 等后端控制字段；会话身份和基础设施依赖必须由当前 Agent 工具上下文注入。

这些目标工具 SHALL 只能通过固定的 `invoke_extension_tool` 入口调用。Agent runtime 的模型工具列表 SHALL 暴露 `invoke_extension_tool`，而不得把上述 20 个目标工具作为独立模型工具直接注册；`invoke_extension_tool.arguments` SHALL 使用 `tool_name` 和目标工具的 `arguments` 承载调用。

#### Scenario: Agent receives the compatible extension tool group

- **WHEN** Agent 使用包含调试工具组的有效工具配置创建运行时
- **THEN** 工具目录包含上述 20 个目标工具，模型工具列表包含 `invoke_extension_tool`，且不包含上述目标工具的独立模型入口

#### Scenario: Backend identity fields stay hidden

- **WHEN** 系统导出任一调试工具的模型 schema
- **THEN** schema 不要求 Agent 提供当前 session 或后端连接标识

### Requirement: Debugging Skill is discoverable and the prompt flow is verifiable

Debug 插件 SHALL 发布 `plugins/developer-tools/skills/debugging/SKILL.md`，说明如何通过 `invoke_extension_tool` 只保存工作区共享配置、启动或附加运行，并保留状态决策、并发处理和安全边界。Skill 不重复嵌入工具参数 schema；需要精确参数时，模型按目标名称通过 `search_tools` 读取注册表定义。Skill SHALL 指导模型优先读取权威状态、只在必要时追加调用，并明确 `invalid_breakpoints` 的出现时机及处理方式；不得要求机械重复查询或为取得控制权而重启。E2E SHALL 从插件加载同一份产品 Skill，不维护副本。

#### Scenario: Agent reads the debugging Skill before acting

- **WHEN** 用户通过 session message 请求调试 JavaScript 源码
- **THEN** 提示词驱动测试可以观察到 Agent 先调用 `skill_load(name="debugging")`，再通过 `invoke_extension_tool` 调用 `start_debugging` 和其他调试目标工具

#### Scenario: Prompt-driven flow reaches a real Node debug session

- **WHEN** 测试模型通过 OpenAI-compatible HTTP 接口从用户 prompt 返回调试工具调用
- **THEN** 真实 Workspace 后端执行这些调用，Node Inspector 返回暂停、求值、单步和结束状态，最终 assistant message 返回稳定完成标记

#### Scenario: Model follows authoritative state branches

- **WHEN** 工具结果分别返回 `idle`、`running`、`paused`、`exited`、`failed`，或在开始/结束结果中返回 `invalid_breakpoints`
- **THEN** Skill 让模型按状态选择最少的下一步：运行中不读取变量，暂停后依据真实 frame 分析，失效断点只作为提醒并不阻断控制，结束后才报告结果；模型不重复启动、不虚构断点命中，也不把普通状态查询当作结束反馈

#### Scenario: External model verification is explicit

- **WHEN** 设置 `BACKYARD_RUN_LIVE_DEBUG_E2E=1` 运行 live E2E
- **THEN** 测试使用当前 Workspace provider 发送同一调试 prompt，并断言真实模型生成了读取 Skill、设置断点、调试控制和完成顺序；未设置时不得隐式调用外部模型

### Requirement: DebugMCP风格目标通过固定信封暴露，而非16个Provider直接工具

系统 SHALL在ExtensionToolCatalog的`debugging`分组登记以下16个稳定、snake_case目标名称；这些名称只作为`invoke_extension_tool(tool_name, arguments)`的`tool_name`值，不得作为16个独立Provider工具定义。Provider `tools`只包含当前capability profile选出的少量直接工具和始终存在、名称/schema/description固定的`invoke_extension_tool`；信封description不得列出目标名或目标schema。工作区调试配置工具和运行选择工具也须使用同一信封，不借此规格把它们算作16个DebugMCP核心目标：

```text
start_debugging
stop_debugging
step_over
step_into
step_out
continue_execution
pause_execution
restart_debugging
add_breakpoint
add_logpoint
remove_breakpoint
clear_all_breakpoints
list_breakpoints
list_variable_names
get_variables_values
evaluate_expression
```

固定信封的模型可见输入只有`tool_name`和`arguments`。各调试目标的公开参数schema SHALL不包含`session_id`、产品`thread_id`、`job_id`、`adapter`、`launch`、`runtime`、`program`、`inspectorPort`、`debugpyPort`、`vscodeSessionId`、DAP`threadId`或`frameId`等后端控制字段；精确SessionThread、原model-call目录binding和基础设施依赖必须由受信Agent工具上下文注入。模型通过受控bundled调试Skill或同等级来源指引了解目标名称/参数；该指引不改变Provider信封schema、ToolSetRef或执行权限。

#### Scenario: Agent receives the compatible tool names

- **WHEN** Agent使用包含调试目标组的有效配置创建运行时
- **THEN** 内层ExtensionToolCatalog包含上述16个目标且以稳定名称接受信封分发；Provider `tools`只含一个固定`invoke_extension_tool`定义而不直接含这16个名称，目标目录改变不自动创建`toolset_changed` epoch

#### Scenario: Backend identity fields stay hidden

- **WHEN** 系统导出Provider信封和任一调试目标的公开参数schema
- **THEN** 信封只含`tool_name/arguments`，目标参数schema不要求模型提供session、产品thread或后端连接标识；来源指引可描述目标参数，但不得把目标schema并入信封description

#### Scenario: 调试目标启停不破坏已提交前缀

- **WHEN** 调试目标在两个model call间被允许、禁用或更新描述，但Provider直接工具与固定信封未变化
- **THEN** 后一次请求只在既定资源激活边界选中新的ExtensionCatalogBindingRef及必要user-role指引，原ToolSetRef和prefix epoch不变；已经sealed的调用继续按原binding解析并在执行点重验最新权限

### Requirement: Custom target input schemas match the DebugMCP contract

系统 SHALL 将以下输入契约作为扩展目标工具的 `invoke_extension_tool.arguments` schema；除必需性和取值约束外，不得为了当前后端实现增加新的目标参数。固定入口的外层 schema 由 Agent runtime 的 `invoke_extension_tool` 工具定义提供。

```json
{
  "start_debugging": {
    "fileFullPath": "string, required for temporary launch",
    "workingDirectory": "string, optional",
    "testName": "string, optional",
    "configurationName": "string, optional",
    "debugConfigurationId": "string, optional",
    "breakpoints": "array, optional for temporary launch"
  },
  "stop_debugging": {},
  "step_over": {},
  "step_into": {},
  "step_out": {},
  "continue_execution": {},
  "pause_execution": {},
  "restart_debugging": {},
  "add_breakpoint": {
    "fileFullPath": "string, required",
    "line": "integer, required, 1-based",
    "condition": "string, optional",
    "hitCondition": "integer, optional, >= 1"
  },
  "add_logpoint": {
    "fileFullPath": "string, required",
    "line": "integer, required, 1-based",
    "logMessage": "string, required",
    "condition": "string, optional",
    "hitCondition": "integer, optional, >= 1"
  },
  "remove_breakpoint": {
    "fileFullPath": "string, required",
    "line": "integer, required, 1-based"
  },
  "clear_all_breakpoints": {},
  "list_breakpoints": {},
  "list_variable_names": {
    "scope": "local | global | all, optional"
  },
  "get_variables_values": {
    "variableNames": "string[], required, 1-50 items",
    "scope": "local | global | all, optional"
  },
  "evaluate_expression": {
    "expression": "string, required"
  }
}
```

`line` SHALL 是从 1 开始的正整数；`hitCondition` SHALL 是正整数；`variableNames` SHALL 至少包含一个且最多包含 50 个非空名称；`scope` SHALL 只能取 `local`、`global` 或 `all`。

#### Scenario: Agent starts a source debug session

- **WHEN** Agent 通过 `invoke_extension_tool` 以 `tool_name=start_debugging`，并使用 `fileFullPath` 和 `workingDirectory` 作为 `arguments` 调用
- **THEN** 系统根据当前工作区解析目标文件，使用选定的调试启动配置创建会话，并返回调试状态

#### Scenario: Saved configuration is authoritative when starting

- **WHEN** `start_debugging` 传入工作区共享配置 ID
- **THEN** 系统 SHALL 使用该方案保存的目标文件、工作目录、profile、参数和断点启动，不得被启动请求中的临时值静默覆盖

#### Scenario: Invalid tool arguments are rejected

- **WHEN** Agent 传入缺少必填字段、非正整数行号、空变量数组或不支持的 scope
- **THEN** 工具调用失败并返回明确的参数错误，不启动或改变调试会话

### Requirement: 信封内目标参数schema保持DebugMCP风格契约

系统 SHALL对`invoke_extension_tool.arguments`按`tool_name`选择以下目标参数契约做后端严格校验；除必需性和取值约束外，不得为了当前后端增加模型必须提供的owner或连接字段。此JSON是内层目标schema，不是Provider `tools`中的16个定义。

```json
{
  "start_debugging": {
    "fileFullPath": "string, required for temporary launch",
    "workingDirectory": "string, optional",
    "testName": "string, optional",
    "configurationName": "string, optional",
    "debugConfigurationId": "string, optional",
    "breakpoints": "array, optional for temporary launch"
  },
  "stop_debugging": {},
  "step_over": {},
  "step_into": {},
  "step_out": {},
  "continue_execution": {},
  "pause_execution": {},
  "restart_debugging": {},
  "add_breakpoint": {
    "fileFullPath": "string, required",
    "line": "integer, required, 1-based",
    "condition": "string, optional",
    "hitCondition": "integer, optional, 1-based"
  },
  "add_logpoint": {
    "fileFullPath": "string, required",
    "line": "integer, required, 1-based",
    "logMessage": "string, required",
    "condition": "string, optional",
    "hitCondition": "integer, optional, 1-based"
  },
  "remove_breakpoint": {
    "fileFullPath": "string, required",
    "line": "integer, required, 1-based"
  },
  "clear_all_breakpoints": {},
  "list_breakpoints": {},
  "list_variable_names": {
    "scope": "local | global | all, optional"
  },
  "get_variables_values": {
    "variableNames": "string[], required, 1-50 items",
    "scope": "local | global | all, optional"
  },
  "evaluate_expression": {
    "expression": "string, required"
  }
}
```

`line`和`hitCondition` SHALL是从1开始的正整数；`variableNames` SHALL至少包含一个且最多包含50个非空名称；`scope` SHALL只能取`local`、`global`或`all`。信封本身仍只暴露固定的`tool_name/arguments`；所有目标参数须经绑定目标的严格schema校验，未知字段、错误类型、非法取值或多余外层字段明确失败，不允许忽略后继续执行。

传入 `debugConfigurationId` 时 SHALL 在当前工作区定位共享配置并启动或附加对应运行，已保存参数和断点是启动依据。另传的路径和 profile 必须与该配置一致，冲突返回 `debug_launch_parameter_conflict`。未知配置 ID 优先返回 `debug_configuration_not_found`。省略 ID 时必须提供脚本路径，创建 Thread 临时运行，配置列表保持原样。

#### Scenario: Agent starts a source debug session

- **WHEN** Agent以`invoke_extension_tool(tool_name="start_debugging", arguments={fileFullPath, workingDirectory, ...})`发起调用
- **THEN** dispatcher用产生该调用的sealed目录binding定位目标，再按当前thread和工作区解析文件/方案，创建仅属于该thread的调试运行时并返回真实状态

#### Scenario: 共享配置启动与 Thread 临时启动

- **WHEN** Agent 分别使用工作区配置 ID 或脚本路径发起启动
- **THEN** 前者使用同一共享配置及对应运行，后者仅创建当前 Thread 的临时运行

#### Scenario: 已保存方案拒绝冲突启动参数

- **WHEN** Agent传入共享配置 ID，但另传的`fileFullPath`、`workingDirectory`与方案解析出的实际路径不同，或显式`configurationName`与该方案解析出的profile不同
- **THEN** 返回`debug_launch_parameter_conflict`及冲突字段，不忽略已知参数、不激活方案、不停止已有调试进程且不创建新进程；语义相同的Workspace相对/绝对路径规范化后允许启动，显式ID不存在仍优先返回`debug_configuration_not_found`

#### Scenario: 第N次命中只影响当前thread

- **WHEN** Agent通过固定信封为当前thread的普通断点或日志点指定`hitCondition=N`
- **THEN** 后端按本次目标进程对该断点的第N次到达计数，只有该次到达且可选条件同时为真时暂停或记录日志；另一个thread的相同路径/行号不共享命中计数，进程重启后重新计数

#### Scenario: Invalid tool arguments are rejected

- **WHEN** Agent传入缺少必填字段、非正整数行号/命中次数、空变量数组、不支持的scope、未知目标参数或多余外层字段
- **THEN** 目标调用失败并返回与原tool_call_id配对的明确参数错误，不启动或改变任何thread的调试运行时

### Requirement: Conversation-driven debugging explains and mutates each stop

Agent SHALL 根据用户目标定位入口和相关模块，按名称或入口关键词搜索工作区共享配置。搜索按实际修改时间倒序返回有限摘要。用户需要保存且没有匹配配置时，显式创建共享配置并返回稳定 ID。

执行调试时，Agent 按需设置断点并启动。每次真实暂停后，Agent SHALL 根据最新顶层 frame 说明该处代码的作用，再按用户要求通过 `evaluate_expression` 修改暂停帧中的计数变量，然后才继续到下一断点。此类计数变量操作不改写源码；一般表达式会在目标进程执行，可能有其它副作用，未知结果不得重放。

Web 右侧侧边栏的源码预览在没有活动文件、方案或暂停位置时 SHALL 显示明确空状态；创建方案或断点后可以显示对应源码；每次暂停时 SHALL 以最新顶层 frame 为最高优先级切换文件和当前行；程序结束后 SHALL 保留最后调试上下文和退出状态，供用户复查和重新手动启动。

#### Scenario: Agent creates a missing configuration and debugs across files

- **WHEN** 用户要求模型调试刚创建的入口文件及相关模块，而工作区没有名称或入口匹配的调试配置
- **THEN** Agent 先查询共享配置，再创建带有跨文件断点的具名配置，并按配置 ID 启动调试，并在每次暂停后按“解释、求值计数变量加一、继续”的顺序工作直到真实退出

#### Scenario: Sidebar source preview follows consecutive stops

- **WHEN** 模型或用户让运行时从入口文件断点继续到相关模块断点
- **THEN** 右侧侧边栏源码预览从空状态进入源码状态，并在每次暂停后显示实际文件、断点行和当前执行行，不停留在上一文件

#### Scenario: Human reruns the saved model configuration

- **WHEN** 模型调试已退出且用户使用同一工作区共享配置在 Web 点击启动、继续或单步
- **THEN** 用户可以复用模型保存的入口、参数和跨文件断点逐步执行到退出，所有按钮状态、源码预览、控制台与动作历史保持一致

### Requirement: 调试运行时和持久资源只属于发起调用的SessionThread

系统 SHALL以权威catalog校验的`(session_id, thread_id)`绑定临时 Node 调试进程、动态 Inspector 端口、运行断点、状态和动作审计。Agent调用只从受信`ThreadRuntimeBinding`取得owner，模型不能以参数选择其它thread、Inspector端口/WebSocket、VS Code或DAP目标。同Session的main与child是不同调试owner；普通Session产品API只解析其唯一main thread，显式child产品API须验证child属于该Session并最终调用同一thread-qualified服务端口。调试存储路径必须经thread catalog解析到真实thread node下的`debug/node/`，归属manifest、运行状态和动作审计DTO须显式携带并校验`session_id`和`thread_id`；共享配置由工作区统一保存。共享运行独立于 Thread 生命周期。

调试start/stop/restart及独立Web/API mutation MUST在Session生命周期准入下由既有execution lease或专用debug operation lease覆盖，防止catalog删除与进程创建交错；debug owner MUST向唯一外部资源lease账本提供typed`node_debug_process` identity、真实进程状态和恢复引用。该跨Turn占用由debug owner以每次启动唯一`process_instance_id`持有，独立于本次tool/Web operation lease；在spawn前必须durably登记绑定精确thread、lifecycle generation、launch preimage和一次性nonce的`launch_pending` claim。spawn后只有核对nonce、OS进程起始身份与Inspector握手，才可把PID/端口登记为该实例属性并转入运行态；不能以PID、端口或内存句柄单独识别旧进程。`starting|running|paused|stopping`及尚未核实的`launch_pending`均是该thread的idle blocker，30分钟idle计时只在进程经owner核实进入`idle|exited|failed`、相关lease结清且其它blocker为空之后开始/恢复；不能由scope close、仅凭内存字典缺项或TTL宣称stopped。stop失败、进程状态不可确认或恢复未完成时保留`reconcile_required` blocker，不能进入cold。正常终态后debug owner释放该blocker，residency manager只消费已核实状态，不推断进程业务规则。

#### Scenario: Actions use the exact current thread runtime

- **WHEN** 同一Session的main与child各有一个调试进程，child Agent调用`continue_execution`、单步、断点或检查目标
- **THEN** 系统只控制child thread的进程和状态；main的暂停点、断点、端口、动作审计及ToolSet绑定均不变

#### Scenario: No active debug runtime for this thread

- **WHEN** 当前thread未启动调试进程，即使同Session其它thread正在调试，Agent仍调用需要活动上下文的目标
- **THEN** 该调用返回当前thread无活动调试进程的明确错误，不借用其它thread状态或虚报成功

#### Scenario: Starting again replaces only the current thread runtime

- **WHEN** Agent在当前thread已有运行中调试进程时再次调用`start_debugging`
- **THEN** debug owner先真实停止/清理该thread旧进程，再创建新进程；同Session其它thread和其它Session均不受影响

#### Scenario: Session与child产品入口解析同一权威owner

- **WHEN** UI/API使用Session调试入口或明确的child thread调试入口读写临时运行状态与断点
- **THEN** Session入口只解析main，child入口验证parent Session并绑定精确thread；响应/SSE/trace返回实际product thread identity供展示与审计，不把客户端给出的旧session缓存或模型参数当owner证明

#### Scenario: cold runtime与thread删除分开处理

- **WHEN** child存在`starting|running|paused|stopping`调试进程，fake clock越过30分钟idle阈值；随后进程经owner核实终止，或该child被正式删除
- **THEN** 活动调试进程期间thread仍resident，`blocking_reasons`标示脱敏debug blocker；核实终态和lease结清后才重新起算30分钟；thread删除则经lifecycle fence排空有效调用后由debug owner核实并停止本thread进程，释放其资源，旧generation callback不得写入新owner或其它thread

#### Scenario: backend重启或停止失败不得漏掉进程

- **WHEN** backend重启后持久lease仍显示调试进程占用，或stop失败/实际进程状态不可达
- **THEN** debug owner按精确thread和恢复引用核实进程/端口并恢复状态或返回`reconcile_required`，residency保持阻断；不从`LifetimeScope`关闭或服务内存消失推断停止成功

#### Scenario: spawn与持久登记之间崩溃或PID复用

- **WHEN** debug owner已持久登记`launch_pending`但在spawn前、spawn后尚未登记进程属性、或终态lease结清前崩溃；重启时相同PID/端口可能属于新进程
- **THEN** 恢复只按该thread的`process_instance_id`、nonce、OS进程起始身份与启动preimage核实原实例：证实不存在才结清，证实仍运行才接管/按owner策略停止，不能证实则保留`reconcile_required`及idle/delete blocker并提供诊断；不得认领、停止或回调写入仅PID/端口碰巧相同的其它进程

#### Scenario: Fork 和删除保持共享配置原样

- **WHEN** 用户 Fork 或删除 Thread
- **THEN** 共享配置的 ID、修订、断点及修改时间保持原样，工作区运行继续由工作区管理
