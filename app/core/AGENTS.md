# 目录用途

`app/core/` 存放不带具体业务语义的后端通用内核，包括环境读取、路径契约、标识符、事件总线、Trace 中间件和一次性存储迁移。

## 顶层模块导航

先按调用目的定位，再进入专用子包。下面的分组描述模块职责，不表示运行时调用顺序：

```text
app/core/
├── 环境、身份与路径
│   ├── env.py / config_sources.py / distribution_identity.py
│   ├── user_identity.py / workspace_identity.py / backend_identity.py / mounted_workspaces.py
│   ├── path_utils.py / path_segments.py
│   ├── user_storage_migration.py
│   └── logging_layout.py（产品 Home 到日志根目录的解析）
├── 请求、模型与执行上下文
│   ├── trace_middleware.py / execution_identity.py / job_context.py
│   ├── model_delta_context.py
│   ├── execution_admission_context.py / session_thread_context.py
│   ├── turn_execution_scope.py / cancelable_stream.py / search_deadline.py
│   └── session_interrupt_state.py / history_loading.py / checkpoint_config.py
├── 标识、内容与协议基础
│   ├── identifier.py / hashing.py / bounded_json.py / fuzzy.py
│   ├── secret_values.py（识别常见凭据正文，调试和配置导入各自决定展示或拒绝）
│   ├── resource_uri.py
│   └── exceptions.py / failures.py
├── 并发、生命周期与后台工作
│   ├── child_process_state.py（资源账本记录的进程身份与退出状态）
│   ├── key_lock_pool.py / session_lifecycle_gate.py
│   ├── shielded_cleanup.py / phase_observer.py / job_event_bus.py
│   ├── thread_residency_contracts.py
│   └── update_units.py（升级单元声明与只读状态注册表）
├── 文件系统与持久化原语
│   ├── filesystem/ / sqlite_state.py
└── 会话创建、定位与专用持久化基础
    ├── session_control_primitives.py
    ├── session_catalog_resolver.py / session_catalog_components.py
    ├── session_creation.py / thread_creation.py / session_subtree_delete.py
    ├── session_catalog_store/
    ├── session_control_store/
    ├── session_control_thread_catalog/
    ├── session_control_thread_owner_binding/
    ├── session_control_operation_lease/
    └── session_control_communication_ledger/

专用存储子包内部的 SQL、schema、投影与读写 owner 见各子包对应的 `AGENTS.md`。
```

## 任务归属与周期维护

- 随实例关闭的长期协程由所属 [LifetimeScope](../../sdk/python/src/backyard_plugin_sdk/lifecycle.py) 持有，例如 `scope.start_task(observe, label="observe")`。传入可调用对象，先取消并排空再释放依赖。当前函数内能结清的短期并发留在原调用方。
- 固定间隔的工作加入 SDK [start_maintenance](../../sdk/python/src/backyard_plugin_sdk/maintenance.py) 的原任务集合，例如 `MaintenanceTask("prune", interval_ms, False, prune)`。工作区装配见 [workspace_lifecycle.py](../workspace_lifecycle.py)，清理资格和引用检查留在数据 owner。Gateway 可暂停的[按需维护](../gateway/server/AGENTS.md#按需维护)另有调度语义。
- 需要重启后恢复的 Thread 工作走[后台工作注册器](../services/orchestration/background_work/AGENTS.md)，工作区持久任务走[原编排](../services/orchestration/persistent_tasks/AGENTS.md)。进程内句柄不能代替持久回执。

## 共享读取与收尾

- [start_in_flight_read](in_flight_read.py) 仅合并未完成的等价读取。各请求先鉴权，由 owner 的实例范围与键共同保证目标、授权、代次、版本和查询条件等价。不能证明时独立读。等待者独立取消时参考 [MCP 基线读取](../services/infrastructure/mcp/connection_service.py) 的 `await asyncio.shield(pending)`，owner 仍负责观察失败和关闭。不要合并写入或当作结果缓存。
- 异步清理用 SDK 的 `await run_cleanup_shielded(cleanup)`，默认等待清理完成而不重抛等待期间收到的取消。需要随后传播该取消时传 `propagate_cancel=True`。必须等同步 worker 完成才能释放准入时用 [run_sync_shielded](shielded_cleanup.py)，例如 `await run_sync_shielded(store.prune)`。不要用清理保护包住整个可取消的业务请求。

## 共享原语与专用子包说明

- 进程内生命周期、异步收尾和周期调度由 `backyard_plugin_sdk.lifecycle`／`maintenance` 唯一实现。request_id 上下文由 SDK `request_context` 持有，Trace 中间件只绑定和恢复。fork 恢复、Terminal steering、Gateway 与 federation 自身维护继续沿原 owner。
- `execution_identity.py` 持有执行作用域的 Gateway 和操作者身份。HTTP 中间件负责从传输解析并绑定，独立后台执行由创建方从原业务事实显式传入。
- `child_process_state.py`：资源账本使用的进程身份与退出状态值；它不创建或管理进程。Gateway 的进程生命周期继续由 `app/gateway/runtime/` 负责。
- `http_cache.py`：对显式登记的 HTTP 路由模板统一设置失败响应 no-store，Backend 与 Gateway 共用；沿 Starlette 的路由模板匹配，不解析资源 URI、不处理权限或正文校验器，不改变其它接口策略。
- `shielded_cleanup.py`：同步 worker 结算前保留调用方准入；线程桥接以结果值传递原异常，再在原异步任务抛出，保留异常身份、cause 与 notes，避免标准库重建 TimeoutError 等异常。正常返回的异常对象仍为返回值；取消继续等待 worker 结算。
- `turn_execution_scope.py`：Turn 注册表持有原 scope／inbox 直到资源与控制文件清理成功；失败或等待者取消保留同一身份供重试，迟到关闭须核对象身份，不得删除后继登记或文件。inbox 经异步 open 加载，控制文件读写及删除交既有受保护 worker，提交结算后才在事件循环发布命令；控制提交与关闭沿原锁串行，不新增写入链。清理执行与重试由 `backyard_plugin_sdk.lifecycle.LifetimeScope` 单点拥有，不新增关闭任务表。
- 后台任务与邮箱的纯数据合同位于 `app/domain/background_work.py`，handler 端口位于 `app/abstractions/background_task_registry.py`，执行与恢复位于 `app/services/orchestration/background_work/`；不在 core 中增加第二套后台工作实现。
- `thread_residency_contracts.py`：residency blocker及其source port的纯合同，供生命周期原语与编排owner共同消费；不计算idle策略、创建runtime或反向导入`app/services/orchestration/`。
- `execution_pause.py`：原协程的进程内安全边界准入；Job 时钟只扣除没有在途模型或工具的静止暂停时间。暂停期间，尚未准入的工具单独冻结执行预算，已启动的工具继续计时。Thread 调度、控制 API 和持久任务状态仍归各自 owner，不在此实现崩溃恢复或另一套状态存储。
- `failures.py`：产品公开错误与诊断的共享出口，复用 Python SDK 的纯提取、校验问题、脱敏与预算原语；Provider 标记、文件 I/O／SQLite 分类及原控制语义保持。普通、Provider 与校验异常保留有界脱敏原因，校验仅提供字段段、code 与原因，不输出 input/context。公共 Error 沿 code/message/details 合同构造；公开 JSON≤16 KiB、message≤8 KiB，诊断正文≤64 KiB、帧合计≤64，原因后代≤8、深度≤4，原更严格预算优先。诊断在构造时限量，不采集 locals，不再传 raw exc_info 或完整校验输入；原日志 sink 失败以安全诊断附在原异常上，保持主失败结算。身份／路径 owner 的独立公开事实合同保持原归属。
- `sqlite_state.py` 的运行时拒绝复用 `failure_detail`；路径、VFS、进程锁与 schema 规则的原原因保留位置及日志次错，普通错误保留逻辑 artifact、阶段、SQLite 版本与系统码。`sqlite_transaction()` 结算单连接的提交和回滚，连接锁、回滚失败后的隔离、业务版本及提交后通知由存储 owner 管理。不得为日志故障改变锁、连接或迁移顺序，也不补建损坏账本声明的表。
- `resource_uri.py`：资源 URI 的唯一纯 grammar、值对象与构造器，供 domain、Gateway 和 infrastructure 直接消费。只校验逻辑地址，不访问 catalog、正文、文件系统或网络；资源绑定、revision、能力和联邦策略仍归各自 owner。旧 `resource_platform/virtual_resources/grammar.py` 下线，不增加重导出 shim 或第二解析器。
- `filesystem/` 提供原生路径、同步、同目录原子发布和显式私有访问。普通发布遵循目录权限，私有读取校验实际句柄，数据 owner 决定何时使用私有权限及只读保护。
- `search_deadline.py`：Gateway 与各领域查询共用端到端期限，区分传输中的 UTC 时间和实际执行的单调时钟。
- `time_schedule.py`：interval/cron、时区及skip/run_latest/catch_up的纯计划点计算，Gateway旧生成器与工作区持久任务共用；不保存游标、不调度执行。
- `update_units.py`：升级单元的唯一声明与只读投影（`UpdateUnit`/`UpdateRegistry`），供 Gateway 与工作区后端按同一形状汇总状态。只做声明、依赖/漂移校验与状态投影，不含执行句柄、不调度、不读库；执行仍由各数据 owner 的既有迁移入口负责。
- `key_lock_pool.py`：进程内 per-key 串行锁的中立实现（`KeyLockPool` 固定分片锁池）。
  同一 key 经 `crc32` 恒命中同一把 `asyncio.Lock`，锁对象数量恒为分片数，不随历史
  key 数无界增长。会话创建、child thread 创建与子树删除三条链路共用，单点承载。
- `path_utils.py` 的 `SafePathRoot` 只在调用方同一次受保护操作内固定真实根，逐目标仍解析链接并验证边界；`safe_join` 的单次调用复用同一实现。不得跨请求缓存根或省略目标校验。
- `path_utils.py` 提供路径与上下文绑定，不导入会话持久实现；由 Backend 在 `session_catalog_components.py` 装配实际 catalog owner。
- `session_control_primitives.py`：per-session `session-control.sqlite` 各垂直链路共享的形态原语（`CONTROL_DATABASE_NAME`、`SHA256_HEX_PATTERN`、`EXECUTION_BINDING_ID_PATTERN`、`EXECUTION_JOB_ID_PATTERN` 与 `validate_claim_fields`）。只放跨子包共用的形态约束与校验器，不放任何表的 DDL、行投影或读写方法。
- `session_control_thread_catalog/`：thread catalog 与 lifecycle fence 一条垂直链路（main/child 权威指针、生命周期闸门 CAS、已发布 child 的冻结 locator 解析、当前 GraphBinding 列形状校验）。只放这两张表的职责；creation record、execution intent、operation lease、owner binding 与通信账本不放这里。
- `session_control_thread_owner_binding/`：thread owner binding 字段槽一条垂直链路（`thread_owner_bindings` 行投影、canonical JSON 列表槽解析、2.1 负面合同校验、ensure/get/update，以及该表行插入的唯一 SQL 实现）。只放 owner 侧记录槽；prefix epoch 的语义仍属 ContextStore domain owner，ToolSet applied 唯一权威为 sealed assembly binding，本表不得保存 desired/applied ToolSet 镜像。
- `session_control_operation_lease/`：通用 operation lease 一条垂直链路（`session_operation_leases` DDL 与非终态索引、行投影、create-or-get 幂等准入、fencing token CAS 链与读取）。只放持久准入/操作 lease；`SessionOperationLease` 的 typed 字段集与状态闭集仍由 `session_lifecycle_gate.py` 单点定义。
- `session_control_communication_ledger/`：精确 Thread 通信的 `communication_outbox`／`communication_inbox` 结构和持久操作，负责原身份下的发送、领取、绑定、撤回、失败与对账。回复沿同一账本核验原通信的反向精确地址。
- `session_control_store/`：per-session `session-control.sqlite` 的读写入口，装配 Thread 创建记录、执行准入及后台任务。同一 Thread 的协作和后台信箱共用 `background_mailbox.py` 的收件、分页和消费回执。团队看板、成员资格和派发账本由团队模块消费，普通 Thread 创建只提交目录、绑定及适用的初始执行。历史转换见所属库的 [migrations](session_control_store/migrations/AGENTS.md)。
- `session_catalog_store/`：workspace 导航权威库 `session-catalog.sqlite` 基础设施 `SessionCatalogStore` 的唯一实现点（facade 在 `__init__.py`，保留类声明、连接生命周期与 schema 闸门、模块级符号再导出）。其下按垂直链路分 mixin：canonical 校验器与生命周期栅栏（`validators.py`）、不可变投影 DTO 与错误类（`contracts.py`）、nodes 表读写（`nodes.py`）、fork retention claim（`fork_retention.py`）、creation record journal（`creation_journal.py`）、fork source capture journal（`fork_source_capture.py`）、共享创建行读取/投影（`creation_record_rows.py`）、subtree delete journal 与空 folder 删除（`subtree_delete.py`）、只读查询（`queries.py`）、备份与目录一致性（`backup.py`），表 DDL 与共享列清单收敛在 `_schema.py`。`write_transaction` 的事务边界与 `_bump_generation` 提交前无条件调用顺序是 8.1-F/10.3b 依赖的不变量，不得改动。

# 可修改内容

- 可以维护跨业务模块共享且没有领域流程的基础能力。
- 可以为 `session_control_*` 子包补充目录索引与职责边界说明；新增垂直链路时同步在此登记。
- 可以在 `path_utils.py` 中定义全局目录、工作区目录和会话物理树根目录；权威索引读取、完整性校验及按稳定 ID 查找节点的规则必须集中在正式会话路径解析器中。
- 可以在 `user_storage_migration.py` 中实现配置安装维护入口所需的用户级存储迁移。

# 不可修改内容

- 不要放入会话、消息、Agent、工具或 Gateway 的业务流程。
- 不要让路径初始化隐式创建默认工作区、安装用户配置或修改 Gateway 注册表。
- 不要通过当前文件的 `parent` / `parents` 向上猜测仓库根目录。
- 全局控制面只能在产品 Home 内写入，工作区会话只能在工作区元数据目录内写入。

# 规范

- 全局根目录统一为 `${BACKYARD_HOME:-~/.backyard}/`，工作区业务根目录统一为 `${workspace_abs_path}/.bkyd/`。
- 路径函数应返回明确的绝对路径；调用方必须显式提供工作区路径或从受控运行时状态取得它。
- 工作区目录初始化只处理当前显式工作区，不产生与该工作区无关的全局副作用。
- 禁止业务调用方把 session ID 直接拼到 `.bkyd/sessions/` 后定位会话；会话路径必须由权威索引解析，并校验对应物理目录。
- 存储操作必须先检查目标、不得覆盖新数据；无法可靠归属的数据应移入 `.bkyd/orphaned/` 并保留可诊断信息。
- 失败时抛出包含稳定 owner、逻辑资源与操作阶段的明确异常；原生参数、展示与诊断位置按目标机器和字段职责保留，不得作为第二权威定位关系或虚假默认路径。
- `distribution_identity.py` 唯一读取发行 manifest 并推导 inline 身份；拒绝只公布逻辑 artifact、阶段、字段与规则，安装位置及非法原值保留诊断。原生访问保留错误类别/错误码与原因，失败不修改输入或缓存默认身份。
- `workspace_identity.py` 独占工作区UUID文件的读取、首次创建和显式绑定；同目录候选文件写完并 fsync 后，以不覆盖的硬链接原子发布，随后同步目录。普通失败仅公布`workspace_identity`逻辑artifact、阶段、UUID或错误事实，位置及原异常留诊断。保持原生错误类别/错误码/直接cause和解码坐标，正常缺失与并发已创建仍沿原流程处理，不重建损坏身份、不覆盖并发文件，不重复包装读取失败。
- `backend_identity.py` 独占目标 BACKYARD_HOME 的稳定安装域身份，首次发布沿跨进程锁及原子写，正常读取不重复加锁或写盘。Backend 健康响应与 Gateway 本机启动、接管共用该身份；进程组 owner、成员、端口和 generation 不构成安装域身份，损坏记录不得重新分配。
