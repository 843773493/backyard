## Why

用户需要一个可在任意工作区使用的记忆 Agent，从可读的本地和跨端对话提炼长期偏好。普通 Agent 同样需要按时间范围取材。完整处理该范围时，由历史 owner 分页交付原文，由持久任务记录可核验的处理进度。

## What Changes

- 提供可选的内置记忆 Agent 配置、记忆读写工具及使用 Skill。用户可在任意工作区创建该 Agent，并按需通过现有持久任务入口安排定时运行。普通 Agent 和记忆 Agent 共用历史读取工具。
- 将可长期复用的记忆保存在同一 BoxTeam Home 下共享的后端 SQLite。日常提取每个 Thread 保留一份当前结果及其成功输入回执，用于避免重复提取。普通 Thread 默认通过现有 CSM 接收其有权消费的本 Home 记忆视图。
- 支持按来源工作区、时间窗口和各 Thread 已提交上界完整遍历对话。历史 owner 提供原文页和不透明续点。仅任务 owner 保存覆盖进度、已接受结果及未覆盖原因。
- 记忆来源撤回后，CSM 沿原封存 owner 重建仍要发送的上下文，保留历史 sealed assembly。跨端取材复用 Gateway 现有的历史读取检查。用户可将长期记忆显式选为任务输出，并指定写入范围。
- 按需选读和完整遍历供现有 Agent 与任务入口复用。产物内容、形式和位置由任务指令及输出设置决定。
- **BREAKING（规范）** 将禁止任何生产记忆能力的约束替换为有明确 owner、授权及 CSM 来源的合同。已退役的 `agent.memory` 配置和旧 middleware 继续按现有未知配置／恢复错误处理。

## Capabilities

### New Capabilities

本变更扩展已有记忆和历史能力。

### Modified Capabilities

- `agent-memory` 定义记忆 Agent、记忆读写及 CSM 发布、按 Thread 提取和有覆盖证明的历史任务。
- `session-turn-history` 增加按时间查询已提交原始对话的索引和历史 owner 分页合同。
- `context-injection-lifecycle` 定义撤回已封存记忆后下一次真实模型请求的重建边界。

## Impact

涉及 Workspace 的 Agent 配置、内置 Skill 和工具注册、共享记忆存储、CSM 来源、历史读取、跨端路由及持久任务恢复。压缩、模型请求封存和聊天历史格式沿各自现行合同。用户通过原 Agent 配置、工具和任务入口使用此功能。
