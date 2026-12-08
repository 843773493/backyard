# 目录用途

`app/abstractions/` 存放服务之间共享的协议、接口和轻量 DTO 边界，用于隔离业务实现、编排实现和基础设施实现。

## 职责树

下面按协议面归类；Terminal 协议已按资源能力和执行观察职责放入子目录，其余协议仍位于根层。

```text
app/abstractions/
├── 会话边界
│   ├── session_changes.py          工具文件编辑前后观察、Changes 记录与存储端口
│   ├── session_context.py          上下文查询、修订与 fork 传输
│   ├── session_messages.py         用户消息派发与内部 runtime source 投递端口
│   ├── session_read.py             单条／列表读取、Thread 解析与会话读准入
│   ├── session_resources.py        会话资源提供者的列表、控制与清理
│   └── session_subagent.py         子 Agent 与 owner thread 创建端口
├── 执行与消息边界
│   ├── background_mailbox.py       后台持久邮箱收集与提交确认
│   ├── background_task_registry.py 后台任务创建、查询、对账、清理与版本化 handler 端口
│   ├── execution_queue.py          Thread 执行队列编排、领取句柄与 rollout 存储端口
│   ├── job_event_bus.py            Job 事件发布与订阅
│   ├── job_executor.py             Job 输入 owner 与执行状态
│   ├── job_service.py              Job 服务调用端口
│   ├── job_step_executor.py        Job 执行步骤端口
│   ├── trace_event_sink.py         Trace 事件持久化写入端口
│   └── turn_terminal_status.py     Turn 与工具结果终态
├── Agent 与协作边界
│   ├── communication.py            Session 间通信端口
│   ├── custom_tool_context.py       自定义工具上下文
│   ├── embeddings.py               Embedding 计算端口
│   ├── internal_message.py         内部消息值对象
│   ├── team.py                     团队存储、扇出与协调端口
│   └── tool_selection.py           工具选择快照读取
├── 资源边界
│   ├── browser_resources.py        Browser 动作与传输
│   ├── resource_file_content.py    原字节/MIME 读取端口
│   ├── resource_search.py          Gateway 工作区发现与领域搜索流
│   └── workspace_resources.py      资源 owner 的 Session 写准入、Thread 定位与共用传输
├── terminal/                       Terminal 资源与执行观察协议
│   ├── execution_monitor.py        持久终端执行状态观察端口
│   └── resources.py                Terminal owner 与 PTY 传输协议
├── state_conflict.py               客户端状态冲突类型
└── __init__.py                     包声明，协议从对应模块导入
```

# 可修改内容

- 可以新增或调整 Protocol、抽象接口和跨层调用所需的类型定义。
- 可以收紧协议参数，减少 `Any`、`kwargs` 等模糊边界。
- `resource_file_content.py` 只定义文件 owner 之间共享的原字节/MIME 值与读取端口；会话授权仍由各业务 owner 校验。

# 不可修改内容

- 不在本目录实现具体业务逻辑、运行时编排或基础设施访问。
- 不在协议中硬编码某个实现类或容器依赖。
- 不在本目录引入会造成业务层和基础设施层循环依赖的类型。

# 规范

- 协议命名应体现调用方语义，而不是具体实现细节。
- 类型尽量显式，避免把不透明字典作为长期接口。
- 修改协议后需要同步检查所有实现类和调用点。
- 通用 Session 读取协议统一在 `session_read.py`：`SessionReaderProtocol` 只读单条，`SessionListReaderProtocol` 提供会话列表与读准入，`SessionThreadReaderProtocol` 提供 Thread 解析与读准入；上下文、委派和 Turn 历史模块只保留各自领域协议。
- 资源 owner 的 Session 写准入由 `workspace_resources.ResourceSessionAccess` 声明；Terminal／Browser 专属动作分别使用 `TerminalTransport`／`BrowserTransport`，不以通用 `ResourceTransport` 代替专属能力。
- 后台任务能力归 `background_task_registry.py`；`session_resources.py` 只声明会话资源 provider，不承担后台任务注册或消息历史接口。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
