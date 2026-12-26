# 目录用途

`app/core/session_control_thread_catalog/` 承载 per-session `session-control.sqlite` 控制库中 thread catalog 与 lifecycle fence 一条垂直链路的唯一实现：`thread_catalog` 的 main/child 权威指针、`lifecycle_fence` 生命周期闸门、GraphBinding 四字段唯一运行时 authority、已发布 child thread 的冻结 locator 解析，以及 `thread_catalog` 当前 schema 的完整列校验。

# 可修改内容

- 可以维护 `thread_catalog.py` 中 `ThreadCatalogMixin` 的 thread catalog/fence 方法族（`_require_thread_catalog_columns`、`initialize_main_thread`、`get_thread_graph_binding`、`initialize_fence`、`cas_fence_transition`、`get_main_thread`、`get_fence`、`verify_matches_catalog_main_thread`、`get_published_child_thread_locator`、`get_thread_catalog_revision`、`list_child_thread_rows`）。
- 可以维护本模块自有的 `thread_catalog`/`lifecycle_fence` DDL 常量、`ChildThreadRow` 投影与 `validate_thread_relative_locator` 校验器。
- `search.py` 在调用方的同库读事务中按稳定 Thread ID 有界投影 main／已发布 child 名称。子 Thread 标题由 Thread 目录提供，创建记录只核对发布状态。查询不读取团队资格或执行历史。
- 当前Thread发布版本变化使用同一`ThreadCatalogRevisionChangedError`，供名称及消息发现保留原owner／版本冲突原因，不将它改标为普通读取故障。
- [activity.py](activity.py) 在 Thread 写准入内登记跨库提交并按代次、目标和原报告结清。执行事实与恢复投影由 [Rollout 执行入口](../../services/infrastructure/rollout_context/execution/directory.py) 提供。目录只保留每个 Thread 最新的一条摘要，不参与调度。
- [directory.py](directory.py) 按准入时刻与 ID 双降序选页。成员、归档、删除或排序变化使续点失效。只在同一读快照投影该页，遇到未结清项由调用方释放快照后有界重试。
- 可以维护对应的单元测试；测试仍放在 `tests/unit/core/` 下。

# 不可修改内容

- 不得在本目录实现 creation record、execution intent、operation lease、thread owner binding 或跨 Session 通信账本等其它控制库职责。
- 不得保留 `app/core/session_control_store.py` 的转发 shim、兼容别名或双套实现；公开符号必须只在本模块定义一处。
- 不得把工作区级会话位置/父子权威索引（`session-catalog.sqlite`）的解析搬入本目录，也不得在此扫描物理目录树。
- 不得静默吞掉不一致：库被外部改动、main row 缺失或多行、懒等冲突必须直接抛错。

# 规范

- 静态结构 SQL 位于同包 `migrations/`，所属 Python 模块只加载和协调原执行顺序；SQL 资产不自行提交事务，不保留内联结构副本。

- `ThreadCatalogMixin` 只依赖宿主类提供的 `database_path`、`_connection` 与 `_ensure_open()`；不得假设 `SessionControlStore` 的其它方法存在。
- `thread_catalog` 只保存与工作区 catalog 冻结的 `main_thread_id` 匹配的 per-session 指针，不维护第二套会话层级。
- child thread 的物理定位必须继续读取同一发布事务冻结的 `thread_creation_records`，交叉校验失败即 fail closed。
- main 与 child 的 GraphBinding selector 四字段仅写入 `thread_catalog`；旧 JSON 不迁移、不读取，历史空行不得按当前 registry 回填。
- 错误分类沿用 `session_control_store`：`KeyError` 目标行缺失、`RuntimeError` 库被外部改动或语义冲突、`ValueError` 输入形态非法、`TypeError` 输入类型错误。
- 修改本目录后运行 `uv run ruff check` 与带进程外保护的 `uv run pytest tests/unit/core/test_session_control_store.py`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
