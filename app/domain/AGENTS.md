# 目录用途

`app/domain/` 存放不依赖 I/O、Provider、LangChain 或编排流程的业务领域值对象与规则。

`background_work.py` 定义精确 Thread 后台任务描述、句柄、步骤、状态与邮箱消息／消费身份；只持有纯数据及序列化。handler 调用端口归 app/abstractions/background_task_registry.py，执行和恢复归 app/services/orchestration/background_work/，控制库直接消费这些领域值，不反向导入运行时。

`context_compaction.py` 定义冻结的压缩策略与阈值顺序；配置来源解析、模型预算和执行调度仍归各自 owner。

`file_transfer.py` 定义固定的分片清单规则和接收时限；清单校验、Gateway 代理和接收 owner 共同消费，私有 HTTP 和文件 I/O 仍归接收实现。

`skill_frontmatter.py` 定义 Backyard 和 Codex Skill 头部的纯语法校验、错误及原正文偏移，经 Gateway 安装和发布、Workspace 读取及 Agent 工具复用。

`session_catalog.py` 定义会话种类、生成来源与 Fork 封存值；`communication_observation.py` 定义供两侧解码的观察错误。实际目录和通信账本读写仍归 Workspace Backend。

# 可修改内容

- 可以新增纯领域类型、枚举、不可变值对象和确定性校验。
- 可以新增不读取文件、数据库或网络的领域序列化规则。

# 不可修改内容

- 不得访问 SQLite、JSONL、会话路径、Provider、LangChain 或 Agent runtime。
- 不得实现迁移输入读取、存储写入、请求投影或流程编排。

# 规范

- 领域对象必须保持不可变、可跨进程恢复并显式暴露非法状态。
- v2 itemized 类型是生产领域事实；legacy 只允许由 infrastructure migration 入口消费。
