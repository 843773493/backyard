## ADDED Requirements

### Requirement: Agent 可发现并选中本工作区有权操作的受管运行

调试组 SHALL 通过既有固定信封增加 `list_debug_runs` 和 `select_debug_run`。发现范围为当前 Thread 的运行和该 Thread 获授权操作的同 Workspace 工作区级运行；不通过端口、PID、物理路径或 UI 焦点发现，不隐式暴露其他 Thread 的私有运行。列表 SHALL 有界，提供可分辨的配置来源、真实运行状态和精确绑定该运行的受控引用；没有获授权实例时明确为空，不启动新实例。引用不代替当前权限。

Agent 以返回的引用调用 `select_debug_run` SHALL 显式附加；以空值解除所选附加。后续控制、检查和断点编辑沿受信执行上下文解析选中的同一 run；每次执行重验工具资格、归属、访问权与当前运行身份。附加、解除、关闭 Agent 本轮工具调用不转移所有权且不终止运行。已选运行退出、被替换或授权撤销时明确返回失效，不静默改投；解除后才恢复原 Thread 自有运行的默认操作方式。附加本身不改变任何后端运行状态，不抢占人类原生调试焦点。

#### Scenario: Agent 附加用户启动的 Workspace 运行

- **WHEN** 用户启动 Workspace 配置 A，获授权的 Agent 通过固定信封列出并选择 A 的现有运行
- **THEN** 后续检查和单步命中同一 run 与当前暂停；没有再次启动，不把运行归入 Agent 的 Thread，解除附加后原运行继续

#### Scenario: 运行失效或权限撤销

- **WHEN** 已附加的运行被重启或 Agent 失去操作权限后再使用原选择
- **THEN** 明确报失效或拒绝，不改投新运行、不操作本 Thread 默认实例，也不泄露未授权候选

## MODIFIED Requirements

### Requirement: Debugging actions are scoped to the current Agent session

Agent 调试工具 SHALL 默认使用受信上下文绑定的当前 SessionThread。只有显式附加并通过执行点校验时，后续运行控制、检查及对应断点操作才可命中所选的同工作区受管运行；原 Thread 方案管理和 `start_debugging` 不因附加改投工作区运行。工具不得根据 Agent 提供的端口、WebSocket 地址、PID、VS Code 会话 ID 或其它原始内部身份选择目标。

#### Scenario: Actions use the current session runtime

- **WHEN** Agent 未附加其它运行，在自有 Thread 的活动运行中调用继续、单步、断点或检查工具
- **THEN** 只操作当前 Thread 的进程和配置，不借用其主／子 Thread 的状态

#### Scenario: No active session

- **WHEN** Agent 对需要活动运行的工具既无自有运行也未选定有效附加
- **THEN** 返回明确的无活动运行或附加已失效错误，不假报成功

#### Scenario: Starting again replaces the current session runtime safely

- **WHEN** Agent 在自有 Thread 已有活动运行时显式再次调用 `start_debugging`
- **THEN** 先按原规则结清本 Thread 的旧实例再启动；不替换任何附加的 Workspace 运行或其它 Thread 的实例

### Requirement: Human and Agent share one debug session without ownership transfer

系统 SHALL 允许人类通过 Workbench 原生调试与 Agent 通过原工具对同一获授权源码调试运行并列操作。不得要求 `takeover`、`handoff` 或切换控制模式；继续、暂停、单步、断点和求值均进入同一动作时间线，并由同一后端 owner 提供真实结果。附加不转移归属。控制请求绑定实际 run 与适用暂停代际；并行操作导致上下文失效时返回最新权威状态或明确错误，不作用到下一次暂停。

Debugging Skill SHALL 说明人类可能在工具调用之间继续、暂停、单步、停止、改断点、向目标终端输入或编辑源码；Agent 以最新权威状态分析，不尝试为取得控制权而重置已有运行。

#### Scenario: Human advances a model-started debug session

- **WHEN** Agent 启动并暂停后，用户在原生「运行和调试」附加该 run 并单步
- **THEN** 附加不恢复目标，显式单步才推进，Agent 读到相同 run 的最新暂停和动作，无需交接

#### Scenario: Agent continues a human-started debug session

- **WHEN** 用户从原生入口启动 Workspace 调试，随后让有权使用它的 Agent 调查暂停
- **THEN** Agent 发现并附加现有 run，使用已保存断点和最新栈帧，不为取得控制权而重启

#### Scenario: 同一次暂停上的竞争操作

- **WHEN** Agent 和用户同时从同一暂停发出继续或单步，第一项先推进运行
- **THEN** 另一项若已过时则明确失败或被拒绝，不能自动提交到新暂停；真实动作按原 owner 记录

### Requirement: Cross-file stops expose the actual source location

同一调试配置 SHALL 可在多个工作区 JavaScript 文件上保存断点。暂停快照顶层 frame SHALL 返回实际暂停文件和行号。用户在原生调试中选择调用栈，或已聚焦运行使用上游的暂停定位时，原生编辑器 SHALL 显示该 frame 的真实源码位置；其它后台运行不抢焦点。会话右栏只提供此位置的摘要和跳转。

#### Scenario: Execution moves from entry module to imported module

- **WHEN** 已附加的当前运行从入口文件断点继续到被导入模块的断点
- **THEN** 原生调用栈和所查看源码定位到真实命中文件和行；另一个配置或 Thread 的读写和人类焦点不因此混用

### Requirement: Conversation-driven debugging explains and mutates each stop

系统 SHALL 支持用户仅给出自然语言目标后，由 Agent 从工作区源码中定位 JavaScript 入口和相关模块。Agent SHALL 先列举当前会话方案；没有适合目标的方案时创建具名方案，在相关文件设置断点并启动。每次真实暂停后，Agent SHALL 根据最新顶层 frame 说明该处代码的作用，再按用户要求通过 `evaluate_expression` 修改暂停帧中的计数变量，然后继续到下一断点。表达式求值只修改目标进程运行时，不得改写源码。

当前运行的暂停上下文与退出结果 SHALL 可通过原调试 owner 复查；在会话右栏只展示摘要和跳转，完整源码、上下文、动作与重跑入口使用原生工作台。

#### Scenario: Agent creates a missing configuration and debugs across files

- **WHEN** 用户要求模型调试刚创建的入口及相关模块，当前会话没有匹配配置
- **THEN** Agent 列举配置和断点，再创建具名配置、设置跨文件断点并启动，从每次真实暂停解释、求值修改计数器并继续，直到核实退出

#### Scenario: 原生源码位置跟随当前运行的连续暂停

- **WHEN** 用户附加 Agent 的运行并从入口文件断点继续到模块断点
- **THEN** 原生工作台显示实际文件、断点及当前暂停行；会话摘要没有第二套源码视图

#### Scenario: Human reruns the saved model configuration

- **WHEN** Agent 的调试已退出，用户从原生「运行和调试」选择它保存的、有权读取的 Thread 配置并启动
- **THEN** 新运行复用已保存的入口、参数和跨文件断点，并以新 run ID 反映真实动作、输出和退出状态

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

系统还 SHALL 注册 `list_debug_configurations`、`create_debug_configuration`、`activate_debug_configuration`、`delete_debug_configuration` 4 个会话方案管理工具，以及 `list_debug_runs` 和 `select_debug_run` 两个运行发现与选择工具。后两者不是 DebugMCP 核心工具；保留原 20 个目标的名称与参数。

工具的模型可见输入 schema SHALL 不包含 `session_id`、`job_id`、`adapter`、`launch`、`runtime`、`program`、`inspectorPort`、`debugpyPort`、`vscodeSessionId`、`threadId` 或 `frameId` 等后端控制字段；会话身份和基础设施依赖必须由当前 Agent 工具上下文注入。

这些目标工具 SHALL 只能通过固定的 `invoke_extension_tool` 入口调用。Agent runtime 的模型工具列表 SHALL 暴露 `invoke_extension_tool`，而不得把上述全部目标工具作为独立模型工具直接注册；`invoke_extension_tool.arguments` SHALL 使用 `tool_name` 和目标工具的 `arguments` 承载调用。

#### Scenario: Agent receives the compatible extension tool group

- **WHEN** Agent 使用包含调试工具组的有效工具配置创建运行时
- **THEN** 工具目录包含上述全部目标工具，模型工具列表包含 `invoke_extension_tool`，且不包含上述目标工具的独立模型入口

#### Scenario: Backend identity fields stay hidden

- **WHEN** 系统导出任一调试工具的模型 schema
- **THEN** schema 不要求 Agent 提供当前 session 或后端连接标识

### Requirement: Debugging Skill is discoverable and the prompt flow is verifiable

系统 SHALL 通过 Developer Tools 插件贡献唯一的 Debugging Skill，源文件为 `plugins/developer-tools/skills/debugging/SKILL.md`。Skill 提供与原 20 个扩展目标及新增运行发现／选择目标同步的 `tool_name` + `arguments_schema` JSON 契约、通过 `invoke_extension_tool` 调用的方式、面向模型的状态决策流程、并发处理规则和安全边界。流程指导模型优先读取权威状态、只在必要时追加工具调用，并明确 `invalid_breakpoints` 的出现时机及处理方式；不得要求模型机械重复查询或为取得控制权而重启。E2E SHALL 使用同一已安装并绑定的产品插件贡献，不复制到工作区建立第二份 Skill。

#### Scenario: Agent reads the debugging Skill before acting

- **WHEN** 用户通过 session message 请求调试 JavaScript 源码
- **THEN** 提示词驱动测试可以观察到 Agent 先通过 `skill_load(name=debugging)` 加载已绑定插件的 Skill，再通过 `invoke_extension_tool` 调用 `add_breakpoint`、`start_debugging` 和其他调试目标工具

#### Scenario: Prompt-driven flow reaches a real Node debug session

- **WHEN** 测试模型通过 OpenAI-compatible HTTP 接口从用户 prompt 返回调试工具调用
- **THEN** 真实 Workspace 后端执行这些调用，Node Inspector 返回暂停、求值、单步和结束状态，最终 assistant message 返回稳定完成标记

#### Scenario: Model follows authoritative state branches

- **WHEN** 工具结果分别返回 `idle`、`running`、`paused`、`exited`、`failed`，或在开始/结束结果中返回 `invalid_breakpoints`
- **THEN** Skill 让模型按状态选择最少的下一步：运行中不读取变量，暂停后依据真实 frame 分析，失效断点只作为提醒并不阻断控制，结束后才报告结果；模型不重复启动、不虚构断点命中，也不把普通状态查询当作结束反馈

#### Scenario: External model verification is explicit

- **WHEN** 设置 `BACKYARD_RUN_LIVE_DEBUG_E2E=1` 运行 live E2E
- **THEN** 测试使用当前 Workspace provider 发送同一调试 prompt，并断言真实模型生成了读取 Skill、设置断点、调试控制和完成顺序；未设置时不得隐式调用外部模型

### Requirement: Breakpoints reconcile with changed source

系统 SHALL 为会话源码断点保存足以识别原代码位置的源码锚点。读取调试状态、执行调试动作或启动/重启前 SHALL 检查关联文件版本；只要关联文件内容发生变化，相关断点 SHALL 保留原请求行号并标记为 `pending_update`，文件删除时标记为 `source_deleted`，不得自动重定位或静默将旧行号安装到新源码。

活动调试进程加载源码后文件发生变化时，状态 SHALL 标记 `requires_restart` 和 `source_changed_paths`，并移除 Inspector 中相关的旧断点映射。源码变化不得阻止 `continue_execution`、`pause_execution`、`step_*` 或 `stop_debugging`；目标进程可以继续执行已经加载的代码。只有用户或 Agent 在所属配置中显式重新设置断点后，该断点才恢复为 `current` 并允许安装。

`start_debugging` 的成功结果以及导致调试状态变为 `exited` 或 `failed` 的最后一个成功控制工具结果 SHALL 顶层包含 `invalid_breakpoints` 数组，列出路径、原请求行号、状态和提醒信息；其他工具不额外返回该顶层字段，但其完整 `state.breakpoints` 仍保留失效状态。

#### Scenario: Lines are inserted before a breakpoint

- **WHEN** 会话已保存断点，随后在断点源码之前插入若干行，且原源码锚点仍可唯一识别
- **THEN** 系统不改变断点请求行号，将其标记为 `pending_update`，不安装该断点；继续或单步仍可驱动当前已加载的目标进程，Agent 在启动结果或最终结果中看到该断点的 `invalid_breakpoints` 提醒

#### Scenario: Breakpoint anchor becomes ambiguous

- **WHEN** 源码变化后存在多个同等匹配位置或原文件已删除
- **THEN** 断点标记为待更新或源文件已删除，并保持未验证状态，不安装到猜测位置；该失效状态不阻断调试控制动作

### Requirement: Thread 来源的调试运行时和持久资源保留精确 SessionThread 归属

系统 SHALL以权威catalog校验的`(session_id, thread_id)`绑定每个 Thread 来源的 Node 调试进程、动态Inspector端口、活动方案、断点、状态和动作审计。Thread 来源只从受信 `ThreadRuntimeBinding` 或已校验的产品入口取得 owner；模型不能以参数选择其它 Thread、Inspector 端口／WebSocket、VS Code 或 DAP 目标。显式附加同 Workspace 工作区运行沿「Agent 可发现并选中本工作区有权操作的受管运行」，不改变本条的 Thread 归属。同Session的main与child是不同调试owner；普通Session产品API只解析其唯一main thread，显式child产品API须验证child属于该Session并最终调用同一thread-qualified服务端口。调试存储路径必须经thread catalog解析到真实thread node下的`debug/node/`，归属manifest、运行状态和动作审计DTO须显式携带并校验`session_id`和`thread_id`；可移植方案正文不得嵌入owner，由受检thread目录/归属manifest建立关联，不得拼接session路径或扫描日期目录猜测owner。

对于 Thread 来源，调试 start/stop/restart 及独立 Web/API mutation MUST在Session生命周期准入下由既有execution lease或专用debug operation lease覆盖，防止catalog删除与进程创建交错；debug owner MUST向唯一外部资源lease账本提供typed`node_debug_process` identity、真实进程状态和恢复引用。该跨Turn占用由debug owner以每次启动唯一`process_instance_id`持有，独立于本次tool/Web operation lease；在spawn前必须durably登记绑定精确thread、lifecycle generation、launch preimage和一次性nonce的`launch_pending` claim。spawn后只有核对nonce、OS进程起始身份与Inspector握手，才可把PID/端口登记为该实例属性并转入运行态；不能以PID、端口或内存句柄单独识别旧进程。`starting|running|paused|stopping`及尚未核实的`launch_pending`均是该thread的idle blocker，30分钟idle计时只在进程经owner核实进入`idle|exited|failed`、相关lease结清且其它blocker为空之后开始/恢复；不能由scope close、仅凭内存字典缺项或TTL宣称stopped。stop失败、进程状态不可确认或恢复未完成时保留`reconcile_required` blocker，不能进入cold。正常终态后debug owner释放该blocker，residency manager只消费已核实状态，不推断进程业务规则。

#### Scenario: Actions use the exact current thread runtime

- **WHEN** 同一Session的main与child各有一个调试进程，child Agent调用`continue_execution`、单步、断点或检查目标
- **THEN** 系统只控制child thread的进程和状态；main的暂停点、断点、活动方案、端口、动作审计及ToolSet绑定均不变

#### Scenario: No active debug runtime for this thread

- **WHEN** 当前 Thread 未启动调试进程、也没有显式附加工作区运行，即使同 Session 其它 Thread 正在调试，Agent仍调用需要活动上下文的目标
- **THEN** 该调用返回当前thread无活动调试进程的明确错误，不借用其它thread状态或虚报成功

#### Scenario: Starting again replaces only the current thread runtime

- **WHEN** Agent在当前thread已有运行中调试进程时再次调用`start_debugging`
- **THEN** debug owner先真实停止/清理该thread旧进程，再创建新进程；同Session其它thread和其它Session均不受影响

#### Scenario: Session与child产品入口解析同一权威owner

- **WHEN** UI/API使用Session调试入口或明确的child thread调试入口读写状态、方案与断点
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

#### Scenario: 旧Session调试文件定点迁移

- **WHEN** itemized的显式maintenance迁移旧Session节点`debug/node/`数据
- **THEN** 静态接线的调试domain迁移步骤只按冻结的Session→main thread映射和已登记文件manifest在共享maintenance gate内定点迁入main thread节点，保留方案identity/revision/lineage和正文bytes/hash并校验完整性；活Inspector连接不复制，普通runtime不提供旧目录reader/alias、不扫盘补缺，失败保留旧原件及可恢复迁移状态而不半发布

#### Scenario: 可移植方案复制到目标thread

- **WHEN** 同Workspace公开fork按其模式复制可移植调试方案到target thread，目标本地方案ID可能与source不同
- **THEN** debug owner冻结目标有效Workspace debug配置revision/hash，对被选方案的入口、工作目录、每个断点路径、有效profile及adapter/runtime逐项校验并在发布前复核配置revision；缺失、漂移或不兼容使整个fork在target发布前失败，不跳过方案、不改用默认profile；target使用本地方案ID与source lineage，但不自动激活任何方案、不复制进程/端口/动作审计，source进程继续独立运行

#### Scenario: 跨Workspace方案复制不冒充公开fork

- **WHEN** 调用方试图通过公开fork、Gateway federation grant或migration-only child copy把调试方案复制到另一Workspace
- **THEN** 本次变更明确拒绝该操作；无owner的可移植正文仅是未来独立授权export/import协议的格式基础，不代表当前已提供跨Workspace方案复制或绕过目标Workspace校验的能力

## RENAMED Requirements

- FROM: `### Requirement: 调试运行时和持久资源只属于发起调用的SessionThread`
- TO: `### Requirement: Thread 来源的调试运行时和持久资源保留精确 SessionThread 归属`
