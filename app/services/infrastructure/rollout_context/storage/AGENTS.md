# 目录用途

`storage/` 负责现行 canonical JSONL、catalog、commit 和恢复边界的基础持久化适配；SQLite 结构版本由 [schema.py](schema.py) 的 `ROLLOUT_SCHEMA_VERSION` 唯一登记，与 [CanonicalItemRecord](../../../../domain/itemized/records.py) 的格式版本独立。业务历史只读写当前结构。已登记的 v40／v41／v42／v43／v82／v84／v85／v86／v91 在首次需要 Thread 历史时由原 owner 在独占锁内升级，旧名回执未结算时即使已发布当前索引也先恢复原计划。仅查询版本无关的队列、中断或终态事实时复用旧库的同一只读事务；早期格式已有待执行输入时先升级再读取现行载荷。版本转换由 [migrations/](migrations/AGENTS.md) 管理。

# 可修改内容

- 可以实现 JSONL 编解码、SQLite 索引和崩溃恢复的基础组件。
- 可以调用 `app/domain/itemized/` 的值对象与 JCS hash。

# 不可修改内容

- 不得实现 LangChain、Provider wire、业务规则或一次性 v1 import reader。
- 不得建立第二份 canonical payload 事实源。

# 规范

- JSONL item 必须不可变、使用 RFC 8785 JCS；offset/length 必须与唯一权威 commit 状态一致。
- 跨轮复用只在同一个 SQLite 文件和 Rollout 上有效。`JsonlPrefix` 仅随合法追加推进文件标记，替换、外部改写和回滚使旧证明失效。原文仍按不可变合同保存。
- 失败必须明确报错，不得静默跳过损坏记录。
- 静态结构与迁移SQL唯一定义在 `migrations/`；Python显式加载并保留事务、条件、版本与参数协调。
- 旧团队观察表仅供历史迁移；当前初始化和打开不依赖它，已升级原件保留历史表。冻结正文与生效顺序仍由公共来源和 Seal 管理。
- 新库的 DDL、activation marker 与 owner metadata 沿同一初始化事务发布；后续 schema 片段复用 `execute_atomic_schema_sql`，避免 `executescript` 隐式提交外层事务及逐项落盘。

- 附件引用与系统生成块的消息投影归 checkpoint/projection；基础 storage 不持有附件 projector 或提供转发方法。

- Fork 来源冻结、未发布目标 capability 作用域及其 Session/Thread 节点解析由 `fork/path_scope.py` 独占；storage 只消费该 owner 的 `thread_identity` / `main_thread_id` / `session_node` / `thread_node`，不保留私有路径分支或转发入口。

- 备份/离线恢复的无状态校验只归 `rollout_offline_restore.py`；目录和文件同步复用 `app.core.filesystem`。

- SQLite 连接的文件形态校验、打开方式及 PRAGMA 初始化由 `primitives.py` 的 `_RolloutSQLiteConnection.open` 独占；facade 仅校验 namespace、冻结来源准入和解析目标路径，不复制连接实现。
- 只借用同一 Thread、同一文件的空闲连接。执行期独占检查点游标，事务、快照和文件锁随操作结束。已绑定的 Thread runtime 在执行间最多保留两读一写，允许执行和历史观察并发读，每个工作区最多缓存 64 个 Thread 的连接。不得传递执行状态或游标。冻结来源独立打开，卸载时先关闭空闲读连接再关闭写连接，晚归还的连接直接关闭。
- 同一执行在图和正文追加、普通选集和调用登记期间，仅活动前缀读取可借用原文件锁，用独立只读 WAL 快照读取已提交前缀。最后一名持有者释放文件锁。重写、迁移、完整审计和其他执行仍按原准入互斥。
