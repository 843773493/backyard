# 目录用途

`app/runtime/` 是工作区后端的运行时组装层，负责把服务层与基础设施实例装配成 Agent 运行上下文，并提供在导入期会拉起重依赖的懒加载能力。它位于 `app/services/`（业务行为）与 `app/agents/`（Agent 构建）之间，不实现业务规则。

## 职责树

以下是逻辑导航；文件仍位于当前扁平目录中，按“组装 Agent → 调用模型 → 处理凭据与可替换运行时端口”查找：

```text
app/runtime/
├── Agent 装配与调度
│   ├── agent_runtime.py       模型准备与执行依赖注入
│   ├── graph_factory.py       注册表到 Agent 装配器的 SDK 懒加载边界
│   ├── context_compaction.py   连接候选 owner 与原后台摘要任务
│   ├── derived_tools.py        派生只读工具复用原文件、调用身份与输出中间件
│   └── tool_test_tools.py      按需装配工具能力测试所需工具
├── 模型 Provider 运行时
│   ├── provider_model.py      本地配置校验与按需模型构造
│   ├── litellm_runtime.py     SDK 懒加载、模型目录缓存与后台刷新
│   ├── model_stream.py        显式配置的模型流传输装配
│   ├── provider_errors.py    Provider 错误分类，使用时才加载 SDK 类型
│   └── embeddings.py         按 provider 配置执行 Embedding 调用
├── ChatGPT 凭据
│   └── chatgpt_auth.py       OAuth 凭据目录、Codex 凭据迁移与模型能力
├── 原生命令保护
│   ├── native_command.py      共用监督器入口与有界标准流收集
│   ├── posix_job.py           独立期限、每进程数据段限额及进程组回收
│   ├── windows_job.py         Windows Job Object整树内存、期限及退出回收
│   └── windows_process.py     长驻子进程真实句柄；挂入原 Job 后恢复并核实退出
├── 原生文件系统
│   ├── windows_fs.py          pywin32懒加载、目录同步、文件身份与私有ACL读写
│   └── native_file_stat.py    文件创建时间的 Linux statx／Windows 投影，沿固定 libuv 语义
├── 本机进程通信
│   └── windows_ipc.py         私有单连接字节管道及原句柄的asyncio IOCP接管
├── 辅助服务传输
│   └── http_tls.py            复用默认TLS信任上下文，不持有请求或连接
└── 可替换运行时端口
    └── runtime_ports.py      后端启动时注入的时钟端口
```

# 可修改内容

- 可以新增、调整运行时装配函数、依赖提供协议与编排入口。
- 可以把导入期会拉起 langchain/langgraph/litellm 等重依赖的包继续收拢到本目录，作为单一懒加载边界。
- 可以维护 Embedding 计算与 ChatGPT OAuth 凭据处理的运行时逻辑。

# 不可修改内容

- 插件通用命令、日志和诊断由 `boxteam_plugin_sdk.commands`／`logging`／`observation` 提供；不在产品目录恢复副本、转发入口或协议别名。完整扩展 API 不属于这些公共运行库。
- 不在本目录实现业务规则或会话状态计算；这些属于 `app/services/`，本目录只做装配与编排转发。
- Workspace 业务服务及其基础设施由 `app/container.py` 装配。Agent 运行时使用显式传入的服务，在所属生命周期内创建所需的模型和执行图。
- 不通过文件位置向上推导仓库根目录；需要全局目录时使用 `app.core.path_utils` 提供的路径函数。
- 不在装配失败时返回虚假默认值：缺少必需依赖（如 checkpointer）必须显式抛错。

# 规范

- 受管 Backend 仅在 listener ready 后开始 MCP 与其余工作区业务启动；普通工作区请求等待所属生命周期 ready。

- 新增依赖时更新所属装配入口，复用现有依赖协议及 owner 的公开操作。
- 懒加载：需要重依赖的模块只在运行时真正使用时导入，不要提到模块顶层。
- `anthropic_messages.py` 只把最终 Messages 正文交给 LiteLLM 的传输与响应解析，复用已有连接池、认证、工具名还原和错误分类；不得重新转换历史或维护另一份请求正文。
- `image_preparation.py` 在调用时加载 Pillow，统一图片源字节／像素和预览编码预算；附件与 `read_file` 复用它，UI 可请求较小缩略图。原件、资源版本与模型能力判断仍归原 owner，不在此建立缓存或持久化状态。
- Windows文件系统的pywin32依赖只在`windows_fs.py`函数执行时加载；目录句柄与ACL错误保留公共文件系统的OSError子类及Windows错误码，不回退到外部权限命令或吞掉查询失败。
- `native_file_stat.py`只补 Python 标准库未暴露的 Linux 创建时间；ctypes 在调用时加载，statx 错误保留原 errno，明确沿固定 libuv 的已核实传统 stat 分支，不构造另一套文件 I/O 层。
- 日志的文件身份由 `boxteam_plugin_sdk.logging` 从实际描述符读取；Windows 使用原生卷序列号与文件索引，POSIX 使用描述符身份，与 Node 的 bigint fstat 表示一致。
- `windows_process.py` 只适配通用子进程边界的长驻 Process／管道：原线程挂入 Job 前保持 suspended，失败须终止并等待原进程、释放原句柄；不承担原生命令监督器的期限／内存预算或 MCP 业务。pywin32 仅在方法执行时加载。
- `windows_ipc.py` 仅适配当前用户受保护ACL、拒绝远程客户端的单实例字节管道；asyncio持有原句柄和流控，不增加线程、TCP回退或RPC编码。CPython私有IOCP接点限定本模块并明确标记升级复验；取消须覆盖首次调度前并等待listener结清。
- 失败必须显式抛出包含上下文的异常，禁止静默降级。
- 本目录的单元测试放在 `tests/unit/runtime/`，外部边界（模型、认证服务）必须显式替换。
- ChatGPT/Codex 凭据读取和结构拒绝只向普通调用方公布逻辑 artifact、阶段及适用的原生错误事实；文件位置和原始读取异常留在诊断，日志不得记录凭据正文。凭据迁移、同步与写入仍由本模块唯一持有。
- 凭据I/O与具名字段拒绝共用 `failure_detail`，文件位置只附在原异常notes；日志次错附到原异常，不能覆盖原类别／cause、打断发布失败清理，或让Provider可用性响应泄漏日志位置。
- 首次迁移与过期刷新共用唯一临时文件发布链：前者只link到尚不存在的目标，后者原子replace。权限设置、写入、同步及关闭均由原stream持有描述符；主失败与临时清理再次失败保留两份原因，不删除其他尝试的临时文件，不以并发目标已存在为由覆盖它。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

命令保护由持久任务脚本检查、测试matrix及Windows开发目标按平台复用；Windows原生库只在Windows入口加载，不在测试支持目录保留副本。

- `http_server.py` 是 Gateway 与受管 Backend 共用的 Uvicorn 入口；lifespan 可交付 listener-ready 启动回调与关闭前钩子，不在 runner 构造业务 owner。退出请求唤醒原 server，不等待下一次计时检查；实际排空和 lifespan 仍由 Uvicorn 完成，不能将 ACK 当作进程退出。

- `agent_runtime.py::assemble_agent` 统一读取配置、注入依赖并解析 acquire 从精确 Thread authority 读取的冻结 selector，不再次读取 catalog；代 key 与实际图使用同一 selector。`graph_factory.py::assemble_deep_agent` 在真实执行的编译 worker 中加载实际装配实现，Workspace 启动不预加载执行图或 OpenAI 资源。本入口仅返回真实执行图，工具目录不进入 runtime 装配。闭集 selector 注册不得触发 SDK 导入。
- `provider_model.py::encode_responses_payload` 仅在生成 Responses 正文时加载官方编码器；正文投影仍由 `wire_finalize.py` 持有。
- `agent_runtime.py::prepare_agent_model` 只准备模型候选、路由和指令来源，返回具名字段的 `AgentModelSetup`，仅供正式执行使用；它不创建 Thread、工具或图。模型实现与路由依赖在该函数内加载，不能为读取声明导入 SDK。
- 队首冷却查询通过 `provider_model.py` 复用正式装配的连接和账户身份。OAuth 查询只读现有凭据，账户未知时交原执行准入处理。
- 正式 Thread 装配在模型构造成功后、解析候选能力之前，将其 `aclose` 登记到既有 Thread generation 的 `LifetimeScope`，后续绑定失败也能释放；先排空该代 lease 再关闭池。不为模型另建常驻回收器；直接使用低层模型工厂的调用方仍持有并关闭自己创建的模型。
- 工具管理目录及其缓存归 `business/agent_tool_settings/catalog.py`，纯转换归 `mapping/tool_catalog.py`；runtime 不导出目录 DTO。压缩请求冻结当前选中模型的 recipe 与真实历史范围；后台 handler 独立构造模型，预算模拟不构造额外模型或图。
- `context_compaction.py` 只编排原候选 owner 与 BackgroundTaskRegistry，不持有第二份任务状态。冻结 detail 后释放 Session gate，再提交原注册器；等待不持写事务。
