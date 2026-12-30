# 目录用途

`app/services/infrastructure/` 放服务层中的基础设施型实现，例如配置读取、事件查询与推送、日志、工具、工作区相关能力。

## 模块职责树

下面先列实际子目录，再按职责索引仍直接放在本目录的模块。职责分组只用于查找。

```text
infrastructure/
├── agent_memory/              个人与项目记忆库、视图及远端写入归属
├── attachment_blob_catalog/   附件正文 blob、locator、fork 引用与回收
├── compaction_policy/         摘要压缩预算、候选和使用观测
├── config/                    配置解析、事件游标和重载状态组件
├── config_service/            工作区 ConfigService 实现
├── external_resource_leases/   资源身份、operation lease 与增量事务
├── events/                    有界事件 channel 与 typed 事件合同
├── file_transfers/            私有文件字节接收、验证和传输状态
├── gateway_search/            复用原 Gateway 连接的发现与联邦搜索传输
├── gateway_secrets/           按用途访问 Gateway 私有输入
├── llm_request_logs/          Session 请求日志待写队列和索引迁移
├── message_stream_index/      消息流身份、过程回收与失败活动分页索引
├── mcp/                       MCP 连接、工具目录与 Agent 工具适配
├── persistent_tasks/          持久任务定义版本、运行账本与轻量事件
├── provider_usage/            实际请求尝试、日汇总及交接
├── node_debug/                Node 调试运行时；按 breakpoint/config/process/session 分区
├── resource_platform/         资源观察与已发布快照
├── rollout_context/           rollout、checkpoint、fork、seal 的 I/O owner
├── rollout_history/           RolloutHistoryReader 入口、只读快照、分页和搜索
├── session_trace/             Session Trace 存储、查询、流与恢复
├── update_status/             工作区升级单元登记和状态投影
├── workspace_activity/        工作区活动状态持久化
├── workspace_config_events/   工作区配置事件游标与状态
├── workspace_config_source/   工作区配置来源与快照
├── workspace_files/           工作区文件树观察、operation 与恢复
├── workspace_state_store/     工作区 SQLite 状态库与迁移
└── 根级模块（仍实际放在本层）
    ├── 外部服务客户端与资源租约
    │   ├── browser_plugin_client.py
    │   ├── gateway_plugin_transport.py
    │   ├── plugin_hooks.py
    │   └── terminal_plugin_client.py
    ├── Gateway 通信客户端
    │   ├── gateway_client_common.py
    │   ├── gateway_channel_client.py
    │   ├── gateway_communication_client.py
    │   └── gateway_session_context_client.py
    ├── 会话、队列与后台工作状态
    │   ├── message_stream_store.py
    │   ├── pending_queue_migration.py
    │   └── background_work_store.py
    ├── 工具结果与选择持久化
    │   ├── tool_output_store.py
    │   └── tool_selection_store.py
    ├── 模型请求日志
    │   └── llm_request_log_reader.py
    ├── 前端 HTML 快照
    │   └── html_snapshot_store.py
    ├── 工作区文件与服务装配
    │   ├── file_tree_shortcut_store.py  工作区与会话各自的文件夹收藏
    │   ├── workspace_file_watch_service.py
    │   └── workspace_service.py
    └── 其他基础设施
        ├── artifact_service.py
        ├── attachment_content_service.py
        ├── client_actions.py
        └── rollout_checkpoint_runtime.py
```

新增实现优先归入职责匹配的现有子目录；跨域根级模块只在确实服务多个子域时保留。迁移既有文件时，全量平移导入方与对应测试，并同步修订这棵树；不要只移动文件留下旧路径或重复入口。

## 可修改内容

- 可以新增、修改、删除基础设施服务实现文件。
- 可以补充与外部数据、系统状态或通用能力交互的实现。
- `workspace_files/`承载WorkspaceService装配的文件树观察、operation存储及worker；真实文件事实归文件系统，不借Session catalog或新增第二文件writer。

## 不可修改内容

- 不要把业务规则和流程编排塞到这里。
- 不要把纯模型转换逻辑放到这里。
- 不要为会话数据重新引入顶层 `checkpoints/`、`background_tasks/`、`conversation_history/`、`logs/llm_requests/` 或 `logs/traces/` 等分散目录。

## 规范

- 保持实现可替换，优先通过协议向上暴露能力。
- `llm_request_log_reader.py` 统一发布 Session 请求日志、按 Thread 与用途轮转、提供摘要与精确定位。`list_session_log_summaries` 只读索引。Agent 中间件移交有界的本地视图和安全尝试。日志 owner 限制待写和在途容量，后台编码并发布。删除前关闭对应范围的接纳并结清在途写入。
- 失败时直接抛错，避免“看起来成功”的假默认值。
- HTML快照按metadata创建时刻保留30天，过期读取返回不存在；工作区每小时任务在worker中删除metadata和HTML，并回收超过30天的未发布HTML。只通过catalog逐会话定位并持有原生命周期gate，不递归发现未知会话；回收不读取HTML正文、不在普通读取中扫描目录。
- Context detail 由 RolloutCheckpointRuntime 每 30 分钟按到期索引分批处理，持原 Session 生命周期 gate 调用原 GC owner；worker 只删除已过期且无封存引用的正文，不裁剪恢复依赖、不新建空 rollout、不在请求路径回收。
- 不要引入与 `app/core/` 职责重复的内容。
- 会话专属持久化必须先通过统一会话路径解析器取得物理会话节点，再使用该节点下的对应子目录；禁止拼接或假设 `${workspace_abs_path}/.bkyd/sessions/{session_id}/` 固定路径。
- 新增会话存储时必须同时考虑会话移动、删除、导出和迁移，确保操作解析后的整个会话目录即可完整处理数据。
- 派生索引不得反向覆盖物理目录树；发现重复稳定 ID、损坏 manifest 或越界路径时必须直接报告冲突。
- Thread 执行队列事实归 rollout 存储；Session 聚合、领取持有权与待处理投影位于 `app/services/orchestration/execution_queue.py`。本层的 `pending_queue_migration.py` 只解码显式 v5 迁移输入，不保存第二队列。
- `workspace_state_store/migrations/` 是 WorkspaceStateStore 的静态迁移唯一来源；Python 保留版本顺序和条件数据转换。

- [消息流 owner](message_stream_store.py) 按[消息流提交合同](../../../openspec/changes/relax-streaming-text-sync/specs/turn-message-stream/spec.md)在原 Turn 锁内接纳、按序发布。新流的正文、思考、工具参数增量只进内存投影和有界重播窗口。业务原件归 Rollout 和各操作 owner，不另写过程日志、快照或逐片 Trace。
- 超过实时交付剩余容量时，Transcript 只发带展示代的快照引用。HTTP 同版同投影复用编码结果和投影文本块，请求信封与读取占用独立。进程最多同时接纳 8 份不同快照，每位读者预留 32 KiB 逐块转义空间，读取退出才归还。旧版本不再共享的正文计入交付占用，超限终止慢读取，业务和活动流继续。HTTP 快照在协议转换前给工具参数共用 64 KiB 展示预算，优先保留最近调用。超限结构化参数只标记省略和不完整，不能当作工具输入或覆盖原参数。
- 公开观察和有限读取共用 Thread 及进程读取名额，超限在建流前明确拒绝。短重播和实时交付沿同一游标逐帧读取，不为每位观察者复制整页。终态在同一 Backend 内按最近读取顺序共享 16 条、16 MiB 缓存。订阅和有限读取期间保护原流，最后一位读者离开时重新核对额度。
- 同一后端进程的工作区共享 64 个活动展示名额，按每 Turn 3 MiB 预留合计 192 MiB。未取得名额的执行沿原展示缺口流程继续，工具尝试、控制和 Rollout 提交仍生效。该次执行不在中途拼接不完整前缀，读取正文明确报告容量错误，历史版本观察继续。此限制不代表整个后端的 RSS 上限。
- 历史定位与实时展示按各自的顺序交付，共用同一执行的在途额度。交付前只提取定位字段和图片标记，不能在等待提交时持有原图或工具正文。
- 工具体放行前，消息流登记原调用与执行尝试。业务结果提交后沿写入器回执按原尝试结清，展示完成和历史定位不能代替提交确认。
- 活动索引登记流、执行和 Job 身份、未闭合工具、打断、终态交接及失败摘要。显式操作按原身份核对回执，拒绝异载荷重试，自动生成的展示 ID 不归档。投影丢失不能作为操作未执行的证据。
- 续读只在同一 `stream_epoch` 的连续窗口内成立。短重播最多 32 条且最多 256 KiB，越界使用原快照。重建投影分配新代，历史由原读取入口接管。单个订阅失败不能改变业务结果或阻塞其他订阅。
- 启动恢复与精确读取按活动索引登记的格式核验。1.0.23 Insiders 原有 JSONL、快照和幂等文件仍走完整冷校验，缺失或损坏不可解释成内存流。校验成功后才发布缓存。公开错误只带稳定身份、artifact 和错误事实，物理路径及损坏原文留在诊断日志。
- 消息流过程完成精确终态和持久投影交接后进入回收候选。Workspace 每分钟经原目录索引分批触发回收。同一流锁串行化读取占用与过期发布。原文件清理期间持有 Session 删除流程等待的操作锁，普通写操作继续经原 Session 写准入。恢复与精确读取识别已过期记录，历史版本与失败摘要仍由原 owner 提供。
- 消息流ID定位由原store统一验证：请求、索引、生成端及三个文件模板共用单一文件名约束；不得把路径或URI解释为ID，也不得将显式空值当成未提供而回退，保留既有合法不透明ID格式。

## Workspace 发起 Gateway 请求

- 新增普通产品调用从[跨端调用表](../../../docs/architecture/cross-end-routing.md#workspace-发起的-gateway-请求)找到领域客户端，经容器注入的 [GatewayRequests](gateway_client_common.py) 选择 HTTP 方法和正文，沿上层截止时间发送。派发语义来自生成的路由合同，复合操作在协议 owner 解码后判定。按原角色核对目标、登记和回执，禁止根据 HTTP 动词判断是否可重发。
- 同步工具通过工作线程使用原工作区循环，异步入口直接等待。专用观察和字节协议由各自 owner 管理连接、心跳、取消及释放。不要在工具或业务入口另起事件循环、重拨连接或重放写入。
- 产品插件的有限请求和专用观察分别走 [PluginTransport](gateway_plugin_transport.py) 的对应入口。新增调用路径时核对[架构检查中的领域范围和专用协议样例](../../../tests/unit/services/infrastructure/gateway_clients/test_gateway_request_boundary.py)。
