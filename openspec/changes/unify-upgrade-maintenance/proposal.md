## Why

升级与维护目前是“各业务各写各的”：

- **触发点分散**：约 20 个状态库在构造时即执行 SQLite 迁移（`app/core/sqlite_state.py` 构造器 `_initialize()`），几十个工作区的启动成本随库大小与库数量线性上升；内置包清理、rollout 维护又各自在 lifespan 里起后台任务（`BundledPackageRetention.run()`、rollout maintenance owner）；配置侧还有文件 watcher 热应用与 pending/restart 意图两套“何时生效”的表达。
- **入口分散**：`configs.boxteam migrate|migrate-runtime-config|migrate-workspace-identity`、`configs.maintenance.session_history`（10+ 子选项）、`model_plans`、终端 v3 JSON 导入……用户不知道该跑哪个、跑没跑完、跑到哪一步。
- **不可观测**：没有统一状态面；重迁移期间只能看进程日志，面板无从展示，也无法暂停/续跑。
- **用户已裁定**：允许后台静默执行大迁移（占用 IO/CPU）；内置插件与配置默认跟随最新版（见 `follow-bundled-plugin-defaults`）；需要一个统一的“升级/维护”面板。

## What Changes

- **统一升级单元（UpdateUnit）与唯一调度器**：各数据 owner 在装配时声明升级单元（层级、预估成本、是否可中断、依赖哪些域先结清、执行入口），由唯一 `UpdateCoordinator` 调度；owner 不再各自起后台维护任务或自行决定是否阻塞启动。
- **分层触发**：
  - Tier 0（制品/绑定解析，如内置插件跟随）：启动或热重载即时完成，不迁移数据；
  - Tier 1（小库 schema、秒级、单事务）：启动阻塞，保持现有语义；
  - Tier 2（大库 schema/回填）：**后台静默执行**，每轮有预算、按工作区串行、可暂停续跑，不阻塞其它工作区启动；
  - Tier 3（长会话/附件/blob/trace 等内容迁移）：后台静默执行，面板可暂停/重试；仍强制迁移、不保留长期双读。
- **不新建第二本账**：状态由各 owner 既有 `schema_migrations`/journal 与 `preview_upgrade` 派生；调度器只做投影与执行编排，重启后按既有账本重新发现待办。
- **跨域顺序声明化**：把现在硬编码的“配置迁移结清才能开库”（`app/core/config_migration_guard.py`）升级为 `depends_on` 依赖边，由调度器拓扑排序（config → gateway state → workspace state → session stores → content）。
- **统一状态 API 与“升级/维护”面板**：Gateway 提供只读维护状态（每域当前/目标版本、阶段、进度、错误、暂停状态），Workbench 设置页新增统一面板，并合并现有“清理旧内置插件版本”入口；后台执行时不打扰用户，仅在面板和状态徽标上可见。
- **失败语义**：保留原件、明确阶段与续跑命令、不自动回滚、不静默失败；暂停只停在安全边界（事务/批次之间）。

## Capabilities

### New Capabilities

- `upgrade-maintenance`：定义升级单元的声明、分层触发、后台静默执行预算、跨域顺序、状态投影与统一面板。

### Modified Capabilities

- `background-maintenance`：后台维护调度新增“升级单元”类别，仍由资源/数据 owner 决定实际动作，不演变成中央回收控制面。

## Impact

- 运行时：`app/core/sqlite_state.py`（暴露升级单元与预算执行入口，保持既有账本/备份/事务原语）、各 owner 的 `migrations/`（仅登记声明，不重写迁移）、`app/gateway` 生命周期（新增调度器，替换零散后台任务注册）。
- 配置：`openspec/specs/mcp-installation-management` 的跟随语义（见前一变更）是本变更 Tier 0 的一部分。
- 客户端：Workbench 设置页新增面板（复用既有设置/诊断容器与主题语义），Gateway 新增只读状态接口；不新增持久类型。
- 验收：几十工作区、上千会话、超长会话下的启动耗时、迁移总时长、暂停续跑、失败保原件与面板可观测性；先在 session catalog + workspace state 两个 owner 试点，再推广。
