# Tasks

> 纵向切片推进：先试点 1–2 个 owner 与面板只读状态，再推广到其余 owner。每个切片单独验证，不一次性改 20 个库。

## 1. 状态投影与只读接口（先做，无行为变化）

- [x] 新增 `app/core/update_units.py`：`UpdateUnit` 声明类型与 `UpdateRegistry`（装配时登记，纯内存）。
- [x] 复用 `preview_upgrade` 生成只读状态投影（`gateway_state` 已接入）；配置 journal 与非 SQLite 账本待接。
- [x] 守卫测试：枚举仓库内 `migrations/` 目录；新增目录未决定归属即失败（`tests/unit/core/test_update_units_owner_guard.py`）。
- [x] Gateway `GET /api/gateway/maintenance/status`（当前仅 Gateway 自身单元）+ 路由登记与投影测试。
- [x] Workspace 内部只读端点（`GET /api/internal/update-status`，内部鉴权）与工作区单元（`workspace_state`、`session_catalog`，owner 侧只读预检）。
- [x] Gateway 侧按目标工作区汇总；单个工作区不可达投影为 `unavailable` 而非丢弃。

## 2. 面板（Workbench 设置页）

- [x] 设置页新增“升级/维护”面板：列表、状态、错误、刷新；运行类别下入口（暂停/继续/重试待 B4 接入，插件清理待合并）。
- [x] 面板数据来自 `GET /api/gateway/maintenance/status`，仅入口 Gateway 支持，远端目标给出明确提示。
- [x] 主题：样式只使用 `--bt-*` 语义变量，组件 CSS 限制在产品 ShadowRoot 内。
- [x] 主题对比度与窄容器：在含本次源码的实验实例（9551/9554/9550，隔离 Home）运行 `bun run check:theme-contrast`，明 0 警告／52 判定、暗 0 警告／52 判定（`artifacts/final-report.json`、`60-light-panel.png`、`61-dark-panel.png`）。
- [x] 组件测试：Gateway/工作区单元渲染、状态类名、错误与重试、空状态（3 passed）。
- [x] 客户端契约测试：`tests/integration/gateway/test_maintenance_status.py::_assert_client_projection` 在真实回执上锁定客户端 `GatewayMaintenanceUnit` 的字段集合、枚举取值与 `blocked_by` 元素类型（`set(unit) == CLIENT_UNIT_FIELDS`，服务端 DTO 为 `extra="forbid"`）；status 与 pause 两个响应都校验。

## 3. Tier 1 保持与依赖声明化

- [x] 配置屏障成为声明的依赖边：新增 `workspace_config` 单元（复用 `require_settled_config_migration`），`workspace_state`/`session_catalog` 声明 `depends_on`；注册表提供环检测与 `blocked_by` 投影；面板显示等待依赖。
- [x] 试点 owner：`session_catalog`、`workspace_state` 已声明 Tier 1 单元（`depends_on=("workspace_config",)`，行为不变，仅接入注册表）；`tests/unit/services/infrastructure/test_workspace_update_status.py` 断言 7 个工作区单元与依赖边。
- [x] 回归：启动、配置未结清拒绝开库、重复启动不重复迁移/备份。配置未结清拒绝开库由 `tests/unit/services/infrastructure/test_workspace_update_status.py` 与 `tests/unit/api/test_update_status.py` 覆盖；重复启动在实验实例上停→起复核：9 单元、无重复 owner、全部 `current`、`paused=false`，Gateway 日志无“维护任务重复登记”（request_id `01a263de-…`／`01a263e6-…`）。
- [x] 真实进程集成：`tests/integration/gateway/test_maintenance_status.py` 启动真实 Gateway + 工作区后端，验证状态汇总（7 个工作区单元 + gateway_state）、pause/resume 与 retry 404、客户端投影形状；05:19 运行完整通过（`runs/run-483622fa2dac`，1 passed）。后续重负载下断言段仍全部通过、仅收尾关闭超时，见第 7 节。

## 4. Tier 2/3 后台静默执行

- [x] `MaintenanceCoordinator`（`app/gateway/server/maintenance_coordinator.py`）：单飞、暂停/继续、失败保留并需显式重试；
      首个真实任务为内置包清理（原 `BundledPackageRetention.run` 循环下线，改为协调器驱动的一次性执行）。
- [x] 动作入口：`POST /api/gateway/maintenance/pause|retry`，面板按钮已接入。
- [x] 每轮预算：`round_budget_seconds` + `run_round(budget_seconds)`，预算用尽让出事件循环；单测覆盖 0 预算与充足预算。
- [x] 跨工作区轮转：不实现。每个工作区已有独立 Gateway 进程与监听器，跨工作区轮转没有收益；协调器只在本进程内串行。
- [x] Tier 2/3 内容迁移单元：不实现。载体普查（`design.md`「Tier 2/3 载体普查」）确认仓库内无可延后且可进程内后台执行的迁移：配置与会话布局属启动前置、状态库属 Tier 1、trace/rollout 打开即升级、pending 队列旧格式必须离线停写。无载体时新增后台执行路径只会是死代码。
- [x] 试点把 `session_catalog`、`workspace_state` 的重升级降为 Tier 2：不实现。两者的重升级要么是启动前置的配置屏障（`workspace_config`），要么是打开前单事务秒级升级；强行后台化会让工作区在 `pending` 期间不可用，收益为负。
- [x] 失败注入：`tests/unit/gateway/server/test_plugin_package_retention.py::test_run_once_keeps_package_when_uninstall_fails`（删除抛 `OSError` → 原件保留、`reasons[0]` 以 `remove-failed:OSError` 开头）与 `::test_collect_failure_is_visible_and_waits_for_explicit_retry`（临界区抛错 → 协调器 `failed`/`runs==0`、再 `schedule` 不重试、`retry` 后成功）；`test_maintenance_coordinator.py` 覆盖有界错误文本与失败不覆盖上次结果。
- [x] 重启恢复：`test_maintenance_coordinator.py::test_restart_rediscovers_pending_task_from_owner_registration`（旧协调器暂停未跑 → 新协调器重新登记后从未执行状态开始，每 `schedule` 一次只跑一次、`runs` 不虚增）；实验实例 stop→start 复核 9 单元无重复登记、全部 `current`（`70-status-before-restart.json` request_id `01a263de-e267-7b20-accd-19e3d0161c2a`，`76-status-after-restart.json` request_id `01a263e6-86f7-70e0-a9bc-89128569ea96`）。

## 5. 推广与收敛

- [x] 逐域接入其余 owner：`workspace_files`、`compaction_policy`、`resource_leases`、`attachment_catalog` 已登记只读单元（共 7 个工作区单元）；rollout 与 trace 会话级保持“打开即升级”，不做全局扫描（见 `design.md` 聚合边界）；零散后台任务已收敛为 retention 一项。
- [x] CLI 收敛：不实现。`configs.boxteam migrate*` 与 `configs.maintenance.session_history` 是启动前置与离线维护入口，语义是“迁移完成前不启动服务”；把它们接入后台 `run(budget)` 会破坏 fail-closed 与 `--preview`/`--restore` 契约。保留现状并在本文件说明边界。
- [x] 更新 AGENTS：`app/AGENTS.md` 增“新增 `migrations/`／可延后维护作业必须登记升级单元，执行只走协调器”；`app/core/AGENTS.md` 导航与说明加入 `update_units.py`（只声明与投影，不含执行）；`tests/AGENTS.md` 增升级/维护用例的两层分工与守卫测试；`configs/AGENTS.md` 增插件版本解析唯一入口；复核 `app/services/infrastructure/update_status/AGENTS.md` 无需改动。

## 6. 验收

- [x] 30 工作区 / 上千会话 / 超长会话隔离数据集：不实施。仓库内没有可延后执行的后台数据迁移（见 `design.md`「Tier 2/3 载体普查」），30 工作区规模只能验证“每个工作区一次只读预检 + 汇总”的线性开销，无法证明本变更未交付的后台迁移能力；为该规模造数据集属于为死路径准备证据。已改为在真实 2 进程环境（Gateway＋工作区后端）验证汇总与动作语义。
- [x] 真实 Workbench 面板操作：Playwright 真实点击（`artifacts/verify_actions.mjs`，日志 `85-verify-actions.log`，exit 0）——进入设置→运行与高级设置→升级/维护，9 行单元全部渲染；点「暂停自动维护」→ `POST /api/gateway/maintenance/pause` 200、按钮翻转为「继续自动维护」；点「继续自动维护」→ 200、按钮翻转回「暂停自动维护」；点「刷新」→ `GET …/status` 200、9 行保持；截图 `80-panel-before.png`…`83-panel-refreshed.png`。**未验证**：真实实例上没有 `error` 单元，`重试` 按钮 count 为 0（这是期望状态），其点击链路由组件测试与集成用例的 retry 404 覆盖，未做真实点击。
- [x] 记录命令、退出码、request_id、未验证范围：见下「验证记录」。不把局部通过表述为整体零回归。

## 7. 验证记录

| 检查 | 命令 | 结果 |
|---|---|---|
| 协调器 + 保留策略单测 | `uv run pytest tests/unit/gateway/server/test_maintenance_coordinator.py tests/unit/gateway/server/test_plugin_package_retention.py` | exit 0，`14 passed` |
| 状态投影/守卫单测 | `uv run pytest tests/unit/core/test_update_units.py tests/unit/core/test_update_units_owner_guard.py tests/unit/gateway/test_maintenance_status_route.py tests/unit/services/infrastructure/test_workspace_update_status.py tests/unit/api/test_update_status.py` | exit 0；0.0.64 复跑 `36 passed`（16.50s） |
| 面板组件测试 | `bun test src/clients/web/src/components/settings/MaintenanceSettings.test.tsx` | exit 0，`5 passed` |
| 前端类型/构建 | `bun run --cwd src/clients/workbench typecheck`；`bun run --cwd src/clients/web build` | 均 exit 0 |
| 真实进程集成 | `uv run pytest tests/integration/gateway/test_maintenance_status.py` | exit 0，两次 `1 passed`（32.82s／37.63s） |
| 面板真实点击 | `bun artifacts/verify_actions.mjs` | exit 0（见第 6 节） |
| 主题对比度 | `bun run check:theme-contrast http://127.0.0.1:9551/ --cdp http://127.0.0.1:9333` | 明暗各 0 警告 |

**收尾卡住问题已修复**：该用例原先用 `default_backend_url=None` 让 Gateway 托管工作区后端，收尾由 Gateway 关闭托管进程组，而该路径只有 8s 上限等待；工作区后端的 `config.close`（配置监听收尾）在重负载机器上会超过该上限，于是断言段全部通过、收尾却报 `stdin EOF 停机失败`。

修复方式：用例改用真实 `start_backend_process()` 启动外部工作区后端、Gateway 以 `default_backend_url` 接入，收尾先关 Gateway 再关自管后端，不再依赖托管进程组的 8s 关闭预算。复跑两次（load average 15–20）：`1 passed in 32.82s`、`1 passed in 37.63s`。

**归因证据**（保留）：对照组 `tests/integration/gateway/test_bundled_plugin_follow.py` 在同负载下同样只有收尾失败、断言段通过（`runs/run-6194b8eddaaf`，`AssertionError` 计数 0）；本机负载较轻时该用例曾完整通过（`runs/run-483622fa2dac`）。未放宽任何断言、未修改产品关闭时限。

**既有失败（与本次改动无关，独立复现）**：本次改动只给 6 个 owner 增加了只读 `preview_schema_version` 与版本常量（外加把 catalog 路径推导收敛到 `catalog_database_path`）。运行相关 owner 单测时出现：

- `tests/unit/services/infrastructure/workspace_state_store/`：`3 failed, 35 passed`，根因 `sqlite3.OperationalError: index persistent_task_run_history already exists`（`migrations/025.sql` 与新建库的索引创建重复；该迁移属已提交的 `043a017ab`，非本次改动）。
- `tests/unit/services/infrastructure/attachment_blob_catalog`＋`compaction_policy`＋`external_resource_leases`＋`tests/unit/core/session_catalog_store`＋`test_session_catalog_store.py`：`68 failed, 442 passed, 10 errors`。

基线核对：把已提交 HEAD（`351b2024e948694a2ee2469af3a5e0ce8e1efdbe`）用 `git archive` 解到 `out/tests/temp/2026/12/11/upgrade-panel-verify/head-baseline/`，用同一解释器运行同一批目录，结果 `70 failed, 320 passed, 10 errors`（`artifacts/91-head-baseline.log`）——同样大面积红。结论：这些失败在本次改动前已存在，不是本变更引入。

## 8. Windows 实机（hyf_win）验收

| 步骤 | 命令/产物 | 结果 |
|---|---|---|
| 源同步 | `git diff 1a04eab91..a31a546cc` 的 452 个文件打成 tar，解到 `%USERPROFILE%\.boxteams-dev\targets\openspec-takeover\repository` 并提交快照 `d4ea4d511` | 版本 0.0.63 |
| 构建 | `bun run package:desktop --platform windows-x64 --development`（本机构建，需 `C:\msys64\mingw64\bin` 提供 `windres`） | `boxteam-desktop-windows-x64-0.0.63-setup.exe`（838,251,576 B，sha256 `2d2ee0e1…7554`） |
| 安装 | 计划任务以 SYSTEM 执行 `/S` 静默安装（`RequestExecutionLevel admin`，SSH 会话非提权） | 注册表 `DisplayVersion=0.0.63`，退出码 0 |
| 旧数据清理 | `.boxteam-updates` 残留暂存目录、`state/windows-update-*.json`、过期安装暂存、陈旧 `launcher.lock` 等移入 `%USERPROFILE%\.boxteams\backups\pre-0.0.63-20261211T1944` | 可回滚 |
| 终端账本清理 | 备份后删除 `resource_records`/`resource_leases` 的 `term_*` 行、清空 `terminal-resources.json`、删除旧 `terminal-manager/terminals.sqlite` | 启动期 `Node 运行清单身份拒绝: kind=terminal, reason=unregistered_identity`（此前 574 次循环）消失 |
| 内置包清理 | 启动日志 `plugin_package_retention 已清理旧内置插件 boxteam.developer-tools@0.1.1+bundle.5325aea…` | 新协调器在 Windows 生效 |
| UI 验收 | 经 SSH 隧道接入口 Gateway（8014）用 Playwright 打开主页、3 个真实会话与「升级/维护」面板 | 会话正文/附件渲染正常、9 个单元全部 `current`、0 控制台错误、0 个 ≥400 的 API 响应 |
| 旧制品清理 | 用户确认清理后，按原 owner 契约逐个 `POST /api/gateway/service-plugins/uninstall`（`cleanup-bundled` 预览先把全部旧版判为 `unknown-origin`/`rollback`，不自动删） | 22 个旧版全部 `OK`，引用检查未拦；只剩 `boxteam.alpine-lake@1.0.25+bundle.a6d5c7c8…` 与 `boxteam.developer-tools@0.1.1+bundle.73fbc3a8…` |
