# 目录用途

实现工作区会话目录、文件夹稳定引用、分页搜索和 breadcrumb 业务规则。

## 模块树

```text
session_navigation/
├── __init__.py                 无业务导入的包标识；Service 显式从 service 导入
├── service.py                  mutation、生命周期与读服务装配
├── read_service.py             catalog 快照、投影与树读取
├── copy_source.py              单会话全部 Thread 与已提交历史的捕获坐标
├── copy_target.py              导入批次推进、目录发布与回执结算
├── catalog_query.py            在线与 Gateway 镜像共用的匹配、分页、breadcrumb 与原 cursor
├── thread_search.py            原 SessionThread owner 名称查询、扫描预算与显式续查
├── executor.py                 mutation operation 执行与提交
├── operations_service.py       durable enqueue、status、snapshot 与 events
├── queue_store.py              队列存储门面与语义方法
├── queue_records.py            队列行投影与幂等 preimage
├── queue_events.py             队列事件 outbox
└── queue_dependencies.py       operation 依赖解析与失败传播
```

`SessionCatalogService` 继承 `SessionCatalogReadService`，统一暴露目录读 API；mutation 与生命周期仍由 `service.py` 协调。读模型只构造 catalog 投影，不扫描或重建物理目录。

会话复制预览由源目录读服务提供摘要，目标复制 owner 在确认后冻结范围并按原 catalog 账本与发布回执推进。捕获、传输和提交使用 Gateway 核定的原路由绑定，回执读取由目标目录独立完成。

## 读快照索引树

```text
catalog revision
└── 可见节点投影
    ├── nodes_by_id                  搜索查父链和页内 DTO
    └── folded_search_terms          按稳定 ID 复用名称、ID、逻辑目录和冻结 UTC 创建位置的 casefold 结果
        └── search                   大目录首屏用 top-K 取页但全量计算 total；游标页完整排序并校验 offset
```

按数据生命周期建索引：catalog revision 变化时重建全量导出和搜索所需投影与搜索键；普通 children、breadcrumb 和指定 ID 读取不依赖该全量快照。

目录版本由工作区 UUID、权威 catalog revision 和投影规则版本计算。不同工作区的计数即使相等也不能共用游标。children、breadcrumb 和指定 ID 确认在同一 SQLite 事务读取有界范围，全量投影只供原 export／搜索缓存。写后立即读取时使用回执的 committed_catalog_revision 作为 minimum_catalog_revision。

目录全量匹配和分页在受保护 worker 中执行，沿用包含快照读取的同一查询期限；取消须等待查询结算，不阻塞事件循环。

# 可修改内容

- 权威会话索引的目录投影、revision、分页、搜索以及受控移动服务。
- Session 稳定 ID、冻结 locator 的路径解析，以及 SQLite-only Folder 的导航投影规则。
- 异步 mutation 队列持久层：`queue_store.py` 门面保留队列语义方法与 `NavigationMutationQueueStore` 类名，`queue_records.py` 承载行投影与跨进程幂等 preimage，`queue_events.py` 承载事件 outbox 链，`queue_dependencies.py` 承载依赖解析与失败传播。同库3表/2索引的静态SQL、首次初始化和schema校验统一属于core catalog；业务模块不建表或修复缺失结构。

# 不可修改内容

- 不实现 Gateway 跨工作区组织或生成器调度。
- 不另写与统一权威索引并行的缓存或 JSON 文件夹关系。
- 不允许业务调用方直接假设或拼接 `.bkyd/sessions/{session_id}/` 固定路径。
- 不得改动 `compute_intent_preimage_hash` 的字段集与字节序，也不得把 `_next_queue_seq`/`_next_event_seq` 的序号分配改成多次查询；并发幂等与序号单调是不变量。
- 不得改动调用方决定的事务边界：队列持久层所有写方法只接受调用方的 `sqlite3.Connection`，不得自行 commit 或另开写事务。

# 规范

- 本业务owner只消费core catalog已初始化并校验的队列结构，不保留补建函数、SQL副本或第二schema标记。
- operation栈装配在worker启动前，以queue唯一行投影核全部保留intent的原始typed参数、镜像身份、workspace归属及既有preimage；正常查询/重放/worker也消费同一投影，不按当前nodes重建历史或改变hash字段集。
- 单个及多个来源使用 move_node。执行器在一次目录事务内校验全部来源、锚点和父链，提交回执并通知受影响的分支。已确认的逆操作只对原操作身份及未被推进的版本有效，未知结果先对账。
- 普通操作和自动标题在原入队事务提交后唤醒同一 worker；通知仅缩短空闲等待，worker 仍按持久队列 FIFO 执行并定期检查，不把通知当作接受或完成事实。

- 权威 SQLite catalog 保存稳定 ID、显示名、导航父链和 Session 冻结 locator；Folder 无物理目录或 manifest，`session.json` 只保存不可变创建 metadata。
- `parent_session_id` 只从 catalog 最近祖先 Session 派生，不回写 manifest；fork、delegation、上下文来源和生成器 lineage 与导航父链分离。
- Session 的物理 locator 为创建 intent 冻结的 UTC 日期桶 `sessions/YYYY/MM/DD/{session_id}`；导航子节点只由 catalog 父链组织，不创建物理 `children/` 树。生成器使用同一创建 owner 建立节点并指定逻辑父节点。
- 损坏、重复或循环关系必须抛出详细错误。
- 删除沿统一停止入口结算目标子树内的 Job、后台任务与资源；外部效果未确认时保留恢复证据并阻止数据删除，不预先拒绝能够取消的活动后台任务。
- 移动、重命名只更新 catalog，不搬目录或改变 locator；创建、删除由对应 owner 协调 catalog 与物理存储。所有路径读取经统一解析器，手工目录漂移必须向 API/UI 暴露错误。
- `from app.services.business.session_navigation.queue_store import X` 的外部导入路径与导出名保持稳定，拆分产物不得反向依赖门面。
- navigation终态事件的写入回读、分页和启动校验使用唯一row parser；事件与保留operation的冻结身份在同一SQLite快照核对，不以当前node重建历史，也不比较后续settlement可变的回执错误。
