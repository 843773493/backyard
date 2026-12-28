# 目录用途

`context_sources/` 保存 ContextSourceManager 及来源生命周期的运行时协调代码，负责把已由来源 owner 解析的资源状态转换为待提交的上下文增量。

# 可修改内容

- 可以协调逻辑来源身份、owner 发布的冻结引用、snapshot/tracked 状态及待封存增量。
- 可以接收受信 source owner 已验证的正文，并把结果交给唯一 ContextStore owner。

# 不可修改内容

- 不得自行扫描工作区、创建 watcher、写入 JSONL/SQLite 或决定业务 channel。
- 不得向模型暴露来源的宿主机路径、credential 或内部 locator。

# 规范

- snapshot 每次显式加载采用调用冻结版本，并停止同名追踪；不自动观察更新。tracked 的变化通过已注册观察事件或显式 observe 输入进入。
- Skill 的冻结正文候选与 snapshot/tracked 模式由同一控制事务接受；applied 仍只由 assembly seal 推进，失败不得清理原 pending 或提前切换模式。
- 待封存的显式Skill选择只从发起工具调用的原封存catalog恢复；下一model_call的新目录用于metadata与tracked观察，不能覆盖或拒绝已接受的旧版本选择。冷恢复按原source identity绑定descriptor，原目录缺失或版本不符明确报错。
- 同一来源的未发送变化从选定视图已应用绑定的冻结正文合并成一次增量。Untrack 保留已提交上下文。
- 普通观察合并有序来源标记。正文和应用语义与已提交内容相同时，保留原应用位置，新的 owner 引用可更新观察状态。Prepare 冻结增量、内容校验值和控制态 CAS，跳过未封存中间观察的差分计算。已冻结 batch 独立保存，迟到观察参与下次封存。
- 生命周期机制只返回状态和释放结果，不发布业务事件。
- observe明确区分unchanged、baseline_restored、not_tracked与accepted，pending单独表示尚未封存的更新；持续更新入口必须核验tracked，禁止用布尔回执推断已生效。
- 名称索引按 source_kind 隔离；Skill 模式操作及同名唯一追踪约束只作用于 Skill，不能覆盖或停止同名 instruction。要求 tracked 的重复登记须在变更 descriptor／绑定和持久控制前核对已有状态。

- `agents_md_context.py` 只将冻结 AGENTS.md 指令链交给 CSM；文件登记和实时发布归 `app/agents/agents_md_publication.py`，纯原文与有序拼接归 `business/resource_derivations/agents.py`。不构造 Agent 实例、不重新读取工作区文件。
- `activation_context.py` 消费组合根装配的来源描述和已冻结资源正文，沿现有 CSM 恢复基准、登记、观察和封存。业务来源自行定义正文与可见范围。
- 同一贡献发布多个冻结来源时，每个已跟踪来源保有独立资源 ID。新封存使用 Registry 提供的当前资格，本 Thread 已跟踪的撤回来源生成空修订，普通内容更新继续消费原激活快照。Fork 只沿目标本地冻结切点保留获准复制且有实际接收回执的团队历史。目标未绑定时追加一次停用说明，已停用来源再次 Fork 时原样保留历史与说明。当前资格只认目标绑定，派发和重试仍复核有效来源。
- `search_tools` 沿普通工具历史保留结果。当前调用由工具目录 owner 提供冻结定义；历史搜索回执不进入来源恢复或激活保留。
- `runtime_state.py`只编码显式状态发布intent；原canonical item保留每次发布事实，CSM按同一source/revision合并未封存变化，applied只由seal推进。冷恢复及rebuild从原owner冻结正文，不回读任务定义。
