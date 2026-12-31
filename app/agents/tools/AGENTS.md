# 目录用途

存放 Agent 可用工具的聚焦 factory 模块，按工具所属领域拆分；默认工具由 `app/agents/default_tools.py` 装配，配置扩展由 `app/agents/custom_tools.py` 装配。

终端工具沿一条调用链分工：

```text
app/agents/tools/
├── terminal.py          Agent 工具入口、命令提交和输出收集
└── terminal_contract.py 终端参数、结果结构与输出整理
```

`exec_command` 在创建终端时提交命令，默认使用管道，显式 `tty=true` 使用 PTY。目标终端插件负责选择解释器、构造启动参数和确认退出。工具只消费执行回执，`write_stdin` 沿原身份续读或输入。保留的终端返回 `uri`。已知目标时将该值直接传给 `write_stdin` 的 `uri`。扩展工具 `kill_terminal` 也只接收同一工作区的 `uri`，按 `search_tools` 的发现结果经 `invoke_extension_tool` 调用。只查看输出用 `read_file` 的 `path` 传入精确 URI，经原资源导航与目标授权读取，不推进续读游标或确认完成。临时管道命令若在创建回执中已交付输出、退出码和回收证明，直接消费该回执。其余命令扣除已用的短等待窗口，先订阅工作区 owner 的变化再读取，按终端 ID 唤醒并核实原生退出码；等待窗口到期补读，禁止定时轮询命令状态。

# 可修改内容

- 新增或调整单一领域的 LangChain `BaseTool` factory。
- 放置工具 factory 私有 helper。

# 不可修改内容

- 不在这里实现 Agent runtime 装配、middleware 组合或 ConfigService 解析。
- 不在这里实现 API 路由、前端展示或业务服务调度。

# 规范

- 遵循[Thread 自循环与用户操作](../../../AGENTS.md#thread-自循环与用户操作)。工具自己绑定原目标、参数与操作身份，按业务权限、版本和回执执行。不得把批准票据当作默认执行前提，也不得让工具等到用户回答、登录或操作窗口。拒绝和待本人处理都要按原调用返回可辨识结果。

- 每个模块围绕一个清晰工具领域命名。
- 工具失败时直接抛出明确错误，不返回虚假默认值。
- 工具所需运行时依赖通过 factory 参数显式传入。目录构造不绑定 Thread；custom 工具调用归属只从 `CustomToolFactoryContext.invocation_context.thread_binding` 取得，调用前明确核验，不能再增重复 session_id 或 inspection 身份。Skill／工具发现的目录与执行共用原参数声明，声明不带假回调。
- `collaboration.py` 使用各自已冻结的 Agent 运行模式装配团队能力。运行图和管理目录共用同一工具工厂。
- `extension_invocation.py` 统一执行 MCP 和工作区自定义工具；`custom_tools.py` 仅负责配置自定义工具的构造。参数模型 `CustomToolInvocationInput` 的既有类名参与原始 schema 标题，不表示该入口只执行自定义工具。
- `create_extension_catalog_resolver_from_tools` 从工具注册快照构造固定目录解析器，返回可调用对象；活动执行按原 tool call 通过 Saver 解析持久封存目录，不能用当前工具列表替代。
- `invoke_extension_tool` 有意只作为固定扩展工具入口暴露给模型，不得把所有扩展工具名称和参数 schema 展开到该入口描述或模型 tools 列表中；这样可避免扩展工具数量增长时持续膨胀每次 LLM 请求。
- `search_tools` 是统一的只读扩展发现入口，按任务或精确 ID 读取调用所属的冻结完整定义。它与信封的 Provider schema 固定，不枚举动态目标，也不通过当前同名工具补齐历史定义；参数和策略身份与信封共用。扩展可由发现结果、Skill 或明确文档提供调用契约；使用 Skill 的流程仍须通过 `skill_load(name=...)` 激活正文。
- `run_code` 与直接调用并存，受限 Python 只做编排。子调用复用执行目录、权限、取消、回执和结果处理，扩展仍走 `search_tools` 与 `invoke_extension_tool`。只在已声明并发安全的读取间并行，同一执行最多 10 路。未知结果沿原操作对账，不重放程序。设置草稿和动态预览示例见[随附设置 Skill](../../../resources/skills/backyard-settings/SKILL.md)。
- `tool_discovery.py` 负责 `search_tools` 的工具入口及超预算定义的编码、调用归属和结果物化；Agent 工厂只注入目录、策略、调用上下文和原 `ToolOutputStore`。匹配与分页算法仍归 `mcp/tool_search.py`，不在装配层复制物化回调。
- 动态工具文档的规范格式是每个目标工具的 `tool_name` + `arguments_schema` JSON 对象；不需要重复写固定入口的完整调用示例。参数 schema 应由工具的模型可见 schema 生成或校验，不能只维护一份口语化表格。
