# 目录用途

`app/agents/` 存放 Agent 运行时装配、工具接入、中间件适配和与 LangGraph/DeepAgents 直接相关的运行时边界代码。

## 按职责查找

下图是职责索引，不表示方括号中的分组是实际目录。根目录里的模块仍直接位于 `app/agents/`；带 `/` 的条目才是物理子目录。

```text
app/agents/
├── [Agent 装配与模型调用]
│   ├── agent_factory.py          工具与中间件装配、单代图编译
│   ├── middleware_assembly.py    共享工具与执行中间件装配
│   ├── graph_binding.py、tool_node_adapter.py、model_call_graph.py
│   └── model_call_execution.py、sealed_assembly_dispatch.py
├── [Provider 配置、能力与路由]
│   ├── provider_api_mode.py、provider_capabilities.py
│   ├── model_capability_routing.py
│   └── providers/                 请求协议、消息投影和流响应适配
├── [工具策略、注册与运行]
│   ├── policy/                    工具能力、分组与策略解析
│   ├── tools/                     内置工具实现
│   ├── default_tools.py、builtin_tool_registry.py、custom_tools.py
│   ├── model_tool_schema.py、tool_identity.py、tool_set_producer.py
│   └── tool_result_text.py、tool_invocation_context.py
├── [模型上下文与摘要]
│   ├── checkpoint_recovery.py、manual_compaction_checkpoint.py、execution_checkpoint.py
│   └── summarization/              摘要计划、投影、重试和状态
├── [运行中间件与调用上下文]
│   ├── tool_confirmation_middleware.py
│   ├── structured_prompt_validation_middleware.py
│   ├── structured_tool_call_middleware.py、tool_output_middleware.py
│   └── llm_logging_middleware.py、llm_log_view.py、upstream_attempts.py
├── [指令与 Skill]
│   ├── instruction_producers.py、middleware_prompts.py、skill_catalog.py、skill_context.py
│   ├── agents_md_publication.py   AGENTS.md 文件登记与指令链发布
│   └── tools/skill_loading.py
└── [工作区适配]
    ├── workspace_backend.py        DeepAgents 内部虚拟工作区
    └── workspace_filesystem_tools.py  真实工作区文件工具接入
```

扩展模块时先沿所属职责查找现有 owner；新增物理子目录时同步添加本地 `AGENTS.md`，并把职责加入此索引。

# 可修改内容

- 可以新增或调整 Agent runtime、middleware、provider 和 checkpoint 适配器。
- 可以封装第三方 Agent 框架的私有结构访问，向业务层暴露清晰语义接口。
- 可以维护 Agent 工具注册与运行时配置解析。

# 不可修改内容

- 不要把 API 路由、业务服务编排或用户会话业务规则放在这里。
- 不要在这里硬编码环境变量值或用户 workspace 路径。
- 不要在这里实现前端展示、实时订阅传输或数据库式持久化业务。

# 规范

- `llm_logging_middleware.py` 在当前模型调用内结束尝试记录。`llm_log_view.py` 从最近消息开始截取有界本地视图，只保留图片元信息，移交后不再修改。同步与异步调用均不等待诊断编码和文件 I/O。不要把原异常、Graph 或运行工具留给后台写入者。
- `upstream_attempts.py` 只记录尝试身份、工具集身份、来源及安全结果。禁止采集 SDK 请求、遍历最终网络输入或回填完整响应。需要核验真实参数时使用测试接收端，完整工具定义从对应封存读取。
- 与 LangGraph/DeepAgents 私有字段或私有方法交互时，应集中在适配器内，避免扩散到 business service。
- 工具调用由模型尝试确认，参数拼完不等于采用。协议能确认单项时在 `model_call_execution.py` 登记并交原 `AgentToolNode`，图节点按模型和调用身份接续同一结果。无单项依据的路径等正常终帧。引导只截去未采用的尾部，已采用后不可整次重发。工具不得自行预执行或绕过权限、审批策略及资源顺序。
- `workspace_backend.py` 仅保留框架内部虚拟工作区。会话附件与工具输出通过共享资源导航读取精确单文件 URI；附件 capability 来自 emitting model-call 的原 assembly，不能改为遍历会话私有目录或借用普通文件 relay。
- 运行时配置应通过 `ConfigService` 或显式参数传入。
- 后台工具依赖 `orchestration/background_work/` 的任务注册器与持久邮箱；CustomToolFactoryContext.background_message_bus 是扩展 factory 的既有公开字段名，其值为 BackgroundMailbox，不表示 Job 事件广播。
- Agent runtime 通过装配入口取得 `RuntimeSourceDispatcher` 发布调试上下文。自定义工具 factory 仅接收自身执行所需的上下文。
- `tool_identity.py` 单点定义注册工具的 `ToolDefinitionLike` 和名称提取；策略身份由 `policy/tool_capability.py` 推导，中间件和 ToolSet 注册不再声明同形类型或各自重算分组。
- `default_tools.py::build_default_tools` 只装配固定默认工具，协作子集归 `tools/collaboration.py`；仅传递实际消费的依赖，不转导出领域工厂。策略过滤、扩展工具和执行图仍由 `agent_factory.py` 装配。团队工具由产品固定扩展声明注册，沿发现、封存和调用入口运行。通过工具策略管理可见性和执行；团队成员资格由业务 owner 判断。
- `middleware_assembly.py` 统一维护工具、Skill、压缩、路由和校验中间件的构造顺序；Skill 上下文登记、冻结目录安装与来源变化消费归 `skill_context.py`，压缩工具由 `summarization/tool_middleware.py` 绑定，运行端口由容器注入。工厂不再额外尝试装入空 Skill 中间件。
- Skill 在模型请求边界逐项观察变更，版本和正文取自同一份已发布快照。工具参数校验先于可选审批，第三方并行 Todo 校验随两者中最后执行的节点提交，保留本批已有回执。纯观察和校验不单独增加图检查点。
- `runtime/agent_runtime.py::assemble_agent` 在配置入口将 `tools.custom` 解析为 `ParsedCustomToolSpec`，图装配和 `custom_tools.py::build_custom_tools` 直接消费该类型，不重复解析原始配置。工具构造器只负责逐工具 options 注入、factory 结果及公开 schema 校验，不再包装单字段 Bundle。
- `tool_node_adapter.py` 的 `AgentToolNode` 统一适配 LangGraph 工具节点：在执行边界应用审批覆盖，结果仍配对原模型调用，并保留完整媒体内容；`model_call_graph.py` 调用 `adapt_agent_tool_node` 装入该节点。[人工确认](../../AGENTS.md#thread-自循环与用户操作)仅为显式策略保留，统一归 `tool_confirmation_middleware.py`。不得在装配、模型回调或扩展信封中追加具名审批。事件消费只通过适配器读取已注册工具。
- 直接注册到执行图的 LangChain `Tool` 和 `StructuredTool` 必须提供 `coroutine`（例如用 `@tool` 装饰 `async def`）。`adapt_agent_tool_node` 在装配时检查，工具开始和结束回调必须留在执行事件循环。通过 `invoke_extension_tool` 调用的内部目标不重复登记回调，可以使用同步实现。
- `tool_result_text.py` 统一提取工具输出文本和判定显式状态；Agent 执行 最终回答的匹配引号还原归 `execution/retry.py`。
- 产品级 Skill 源码统一位于 `resources/skills/`；自动目录只展示 Skill 的 `name`/`description`，显式文件导航只公布规范资源 URI，不暴露 DeepAgents 虚拟挂载或宿主路径。`skill_load(name=...)` 独占正文激活与来源追踪；普通目录导航与文件读取不产生这些副作用，Skill 文件可按公布的 URI 显式读取。
- 普通文件目标按用户裁定接受相对路径、目标机器原生绝对路径与资源 URI；三者经同一目标解析后执行，工作区外目标按实际 owner 能力访问或明确拒绝，禁止去除根或盘符后改投工作区。`.` 表示显式目标工作区根；DeepAgents 的 `/` 虚拟路径只存在于内部适配层，补丁内文件名仍只允许相对固定根。源码调试继续遵守其工作区能力边界。
- 失败时抛出明确错误，不要返回虚假的默认值。

- `execution_checkpoint.py` 只适配活动执行的 LangGraph 输入通道、失效 Pregel task 清理和按原消息身份读取最终回复；当前输入 reader 同次返回原消息与 admission，不在消费前单独查询准入；两者随消费回执返回，恢复原 checkpoint 时只读不写。执行准入与 canonical 持久化仍归注入的 Saver owner，不在这里创建准入或另存消息。
- `manual_compaction_checkpoint.py` 是手动压缩的 LangGraph 检查点适配边界：只读取已提交快照。手动请求经运行端口登记原后台任务，检查点采用归注入的 checkpointer；不在此增加消息副本或另一套存储。

- `agents_md_publication.py` 登记工作区 AGENTS.md 文件并发布已接受版本的有序指令链，不管理 Agent 实例；`skill_catalog.py` 在目录构建与来源通知中调用它，冻结链的 CSM 安装归 `rollout_context/runtime/context_sources/agents_md_context.py`。
- `agent_factory.py::assemble_deep_agent` 只构建真实 Thread 的单代图：先构造并校验本地工具，再调用 `runtime/agent_runtime.py::prepare_agent_model` 准备模型候选、路由和指令来源。工具目录由原 `AgentToolCatalog` 直接复用工具工厂与参数声明，不进入执行装配或合成 SessionThread。配置读取、依赖收集和冻结工厂选择归 `assemble_agent`，图复用与释放归 Thread tracker；动态工具一次构造后直接用于执行。
- 本地声明检查覆盖隐藏的内置／自定义工具、工具中间件、启用的运行中间件，以及压缩工具的共享声明；通过后再应用执行可见性。`build_deep_agent_tool_middleware` 不提前按用户 denylist 删声明；目录与执行不得对同名冲突给出不同结论。
- `graph_binding.py` 只声明、校验和解析持久化的图 factory selector；真实线程归属由 `tool_invocation_context.py::ThreadRuntimeBinding` 在执行装配时绑定，两者不再包装成另一种 invocation binding。读取 selector 或注册 factory 不应加载工具执行和 Agent SDK。
- `instruction_producers.py` 定义指令来源及其发布绑定，生产入口 `register_instruction_producer` 将声明登记到唯一 CSM；base/delta、激活和待处理决策由 CSM 的来源生命周期链路生成。
- `tool_set_producer.py` 保存注册工具与结构化输出工具的冻结 schema，按原子 selection 生成模型可见的 ToolSet。结构化输出 schema 的 `None` 表示尚未绑定，空 tuple 表示已绑定为空。图内相同模型和注册工具可复用无覆盖的框架绑定，绑定中不保留转换后的工具表。每次发送仍取本次采用的 ToolSet，实际请求工具列表不参与反向构建。
