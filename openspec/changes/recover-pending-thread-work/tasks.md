## 1. 固定真实入口和隔离边界

- [x] 1.1 从 Workspace 挂载和启动链逐项追踪执行、未闭合流、初始输入、通信、后台工作、邮箱、唤醒及其他访问 Thread 的恢复入口，标明直接与间接枚举、写入者、原业务证据及清除边界。核对共享初始化、显式预检和按需读取的区别。
- [x] 1.2 用隔离工作区从真实 `task` 入口生成已结清回报，在可丢弃副本注入局部升级失败，分别重现闲置父历史、确需恢复的故障 Thread、同会话健康 Thread 和同 Backend 第二工作区。记录未修改实现的访问和请求次数。
  - 未改 HEAD 对照使用固定实验 worktree `out/worktrees/2026/12/29/initial_compare`（`33ebd65ded113dcb7bcef0e82c8fb2b7b1a7c7ed`），仅复制当前新增的冷启动场景测试并按 HEAD 的数据库结构去掉候选表轮询；隔离模型事件账本记录 `model.request_received` 4 次、4 个 operation identity。注入闲置父 Rollout 局部 FK 损坏后，HEAD 的真实 Backend 冷启动 readiness 返回 HTTP 500，因而未能得到 HEAD 下启动后的健康 Thread／第二工作区请求次数。原测试版本直接因 HEAD 不含 `thread_recovery_candidates` 表而在计数屏障报 `no such table`；这证明新测试不能原样作为旧版对照。两次受保护命令均退出 1：`timeout 900 bash -c 'ulimit -d 4194304; exec "$@"' bash .venv/bin/python -m pytest -q tests/integration/backend/sessions/initial_execution/test_settled_task_idle_parent_cold_restart.py`。原样版收据 `out/worktrees/2026/12/29/initial_compare/out/tests/integration/backend/sessions/initial_execution/test_settled_task_idle_parent_cold_restart/runs/run-d1cbb411ba65/`；移除候选表屏障的对照收据 `.../runs/run-c179c6def1b8/`，隔离模型事件 `.../runtime/run-c179c6def1b8/node-82920799a487/test-control/events.json`。
  - 追加的 HEAD SQLite 探针在仅测试侧的 `sitecustomize.py` 中审计带测试 token 的 Backend 子进程连接与 SQL。最新运行仍因真实冷启动 HTTP 500 失败，但审计证明失败路径打开闲置父 Rollout **1 次**，该 PID 在该库执行 **17 条 SQL** 后以 schema-incompatible（90→91）退出；全生命周期内该父 Rollout 共 **16 次连接／6942 条 SQL**（其中旧 Backend 15／6925，重启 Backend 1／17）。同会话子 Thread Rollout 为 **17 次连接／4282 条 SQL**。从已结清 task 完成到强制重启前，模型账本仍为 **4 次请求／4 个 operation**；重启 readiness 500 后无健康访问请求可统计。最新失败收据 `out/worktrees/2026/12/29/initial_compare/out/tests/integration/backend/sessions/initial_execution/test_settled_task_idle_parent_cold_restart/runs/run-51f359ceb9e4/nodes/node-82920799a487/artifacts/test_settled_task_does_not_upgrade_idle_parent_history_on_cold_restart/head-startup-sqlite-thread-access.json`，完整 SQL 事件为同 run runtime 下 `sqlite-thread-access.jsonl`。计数包含该场景建造、提交和重启前读取，不把累计连接／SQL误说成启动阶段开销。
- [x] 1.3 将元数据读取收回各 owner 的最小只读入口，移除队列回执等查询触发闲置 Rollout 升级的路径。验证冷历史首次实际访问、并发一次升级、失败保留原件与显式回退方向。
- [x] 1.4 在原生命周期分离共享初始化与单项失败，接入现有状态、错误显示和定点重试。核验失败项不会取消同批工作，不把写权冲突、共享库损坏、基础 worker 退出伪报成健康。

## 2. 建立工作区候选和存量覆盖

- [x] 2.1 核实支持基线、候选 SHA、各 owner 版本清单及实际数据证据。缺少基线时记录未验证范围，继续新结构，禁止虚构兼容来源。为 WorkspaceStateStore 增加有序迁移与新库初始化，核对 UpdateRegistry、只读预检和恢复方向。
- [x] 2.2 实现按工作区分区的唯一 Thread 候选、稳定分页和精确查询。在公共准入与结算中实现同库原子提交、跨库先登记和最后复核，覆盖写入失败、业务未提交、旧回调竞争及准入成功后响应丢失。
- [x] 2.3 对 Workspace v36 → v37 按 catalog 和原 owner 分批补登记，处理覆盖进度、未决证据、重入、新输入抢先访问和删除。验证含 WAL 备份、失败回滚、重复启动无重扫，旧未结项不遗漏。注入末页后再补入较早键、提交后通知前退出及未中断后台推进，验证无漏项和重复派发。
  - 在 `40433e39f` 加回归用例上，`test_thread_recovery.py` 与 SQLite WAL 备份、失败回滚两个用例共 21 项通过。末页后补入较早键，分别在登记前、提交后通知前中断和不中断，重开后均只恢复一次。证据见 `out/tests/temp/2026/12/30/openspec-convergence/artifacts/recovery-01.log`。本项按数据结构验收，不要求指定旧发行提交，也不新增版本兼容声明。
- [x] 2.4 核验创建发布、归档、恢复、删除、导入、备份还原和 Fork 对候选的影响。注入创建意图提交前后中断，证明无重复子 Thread、不继承原执行或回执。
  - Fork owner 已有精确 main／child 创建身份入口；preparing／aborted main Fork 由 catalog 识别，删除预检不打开其不可见控制库。已发布且 attachment settlement committed 时不再逐附件查 receipt，恢复不触碰 idle 登记。`integration-fork-child-publication` 7 passed，覆盖 child 发布中断后的真实容器恢复；`integration-fork-startup-recovery` 7 passed，覆盖 main 冷启动和来源删除后的 detached Fork 恢复。删除 owner 定向入口回归及 aborted child 在 pending／resume 前拦截用例通过。startup 重跑前核实 stale marker PID 已退出、对应 Home 无实际进程持有，并把 marker 与旧 Home 归档到旧 run 的 node/state。
  - 真实 WorkspaceCopy 导入用例 `test_workspace_copy_reconciles_both_sides_of_publish_and_preserves_partial_cancel` 通过：在发布前后屏障重启 Gateway 后，目标 ID、既有导入历史与重放回执稳定；并发重放返回相同结果，取消保留已发布节点并清理待发布项。其旧鉴权探针曾把共享 Backend 下不公开的 `backend_url` 当直连地址，改为核验 Gateway 对内部路径的 404 隔离后，完整导入/恢复场景通过。
  - Catalog 备份核验和 startup 备份还原通过。复现出 `catalog_failure` 的公开异常把路径和损坏字段从原异常正文带出；现在公开信息只保留 owner 提供的逻辑原因，完整原生详情仍进诊断。复建容器前 `AgentSummarizationCompactor.close` 现在排空观测并关闭其策略数据库，避免旧 owner 的 SQLite 锁阻止真实恢复。
  - 定向证据：WorkspaceCopy catalog 单测 `3 passed`；导入真实入口 `1 passed`；`test_catalog_maintenance_errors.py` 与 `test_catalog_sqlite_integrity.py` 合跑 `11 passed`，覆盖损坏拒绝、原件保全、健康备份校验及写回备份后的容器重建。

本轮根工作区以 `33ebd65de` 加工作区改动验证。发布登记为空，未将开发数据视为已验收来源。Workspace v36 → v37 已用实际 SQLite 验证版本预览、覆盖游标重入与空库初始化。升级注册表沿原 Workspace 版本清单，提交新写后不得单独回滚恢复索引。2.4 的完整备份还原回归已在下文完成。

## 3. 统一执行、投递与回执的恢复

- [x] 3.1 将 ExecutionQueue、Job、内部打断和消息流改为按候选 Thread 读取。恢复暂停、顺序、原领取和原执行终态，补齐未交接的终态镜像及修正，验证同 Session 的其他流未被遍历。
- [x] 3.2 将 `task` 初始输入接入公共登记与回执触发，保留创建幂等、父子展示、真实执行绑定和来源权限。仅按原输入的未结回执找回工作，移除历史初始意图遍历和独立委派重查。
- [x] 3.3 完成来源到目标的可靠交接，覆盖双向同时回报、失败和取消、后续普通 Turn、两种投递方式、显式回报竞争与撤回、正文投影变化及同键异载荷拒绝。逐段终止进程并核验目标实际接收和采用次数。限制到单个恢复执行槽，覆盖交叉回传、目标证据裁剪与未知读取，不死锁、不因查无回执重新提交。
  - `gateway-crash5.log` 中 `test_communication_crash_windows_keep_original_identity` 的四个真实进程退出点（源 outbox 已提交、目标接受但源未记回执、目标输入已接受但未领取、执行完成但 inbox ack 前）重启后均沿同一 communication、source lease 和 admission 恢复。用例核对 source/target payload hash 与 admission receipt 一致、每侧只有一个 inbox/outbox、目标只有一个 execution/turn 且没有 runtime wakeup 残留。`initial_execution/test_delegated_result_cold_restart.py::test_terminal_child_result_is_delivered_once_after_backend_hard_restart` 在委派结果提交前强退 Backend，重启后子 Provider 请求和父结果请求各一次，父队列只出现一个 opened operation，子执行不重跑。`test_runtime_source_pipeline.py::test_delegated_result_recovers_across_report_acceptance` 覆盖 queue 与 start-or-steer 以及 child terminal-only 三个切点，核对原 operation、恢复后一次采用和 child 未变化。`receipt-4.log` 中显式回报竞争的 adopted、withdrawn 和 paused 三种场景均通过，分别确认只在原身份采用一次，撤回后走最终 child report，暂停维持候选直至恢复。`recovery-retry-13.log` 的单恢复槽交叉交付测试通过，确认互相调用 `ensure_ready` 不会加入自身恢复任务，失败后各 Thread 仅按原身份重试。
  - 委派显式／自动回报竞争的真实入口回归：`test_delegated_result_uses_one_report_when_explicit_steering_races_child_terminal` 三个场景通过，覆盖显式回报被采用、合法撤回后采用自动最终回报、目标暂停时保留候选并在恢复后采用；每种场景均核对父侧只采用一个稳定操作、结果正文只出现一次、子执行没有重跑。与 `test_invalid_target_receipt_keeps_original_send_retry_identity` 合并运行 **15 passed**，覆盖四种畸形目标 receipt；目标已经接受而 source receipt 未完成时，source outbox 与 lease 保持 routing／settling，恢复沿原身份读回已有目标事实，不增加 inbox 或输入提交。
  - 新增真实双向单槽回归 `test_thread_recovery_single_slot_reconciles_reciprocal_communication_owners`：父 Thread 与成员 Thread 各以真实来源地址和执行身份向对方回传；注入两边目标都持久接受、来源都未收到回执，限制 ThreadRecovery 并发槽为 1，再从原 communication owner 恢复。核对两条不同 outbox/communication/admission 身份、准确目标与正文、双侧都只开一条后继执行、恢复候选最终清除，并以同一 source operation 改正文确认 fail-closed。命令 `timeout 240 bash -c 'ulimit -d 4194304; exec "$@"' bash uv run --no-sync pytest -q --tb=short tests/integration/backend/sessions/test_runtime_source_pipeline.py::test_thread_recovery_single_slot_reconciles_reciprocal_communication_owners`，**1 passed**；Ruff 通过。该双向测试不与委派显式／自动竞争重复相乘，二者是不同通信 owner 竞争场景。
  - 崩溃窗口证据仍来自前述 `gateway-crash5.log`、`test_terminal_child_result_is_delivered_once_after_backend_hard_restart` 和 `test_delegated_result_recovers_across_report_acceptance`。独立双向回传回归不模拟进程崩溃；它专门覆盖单恢复槽下 A→B、B→A 同时待补回执的真实交叉路径。`receipt-3.log` 的 stale `workspace-owner.json` 是已单独复跑并在 `receipt-4.log` 通过的 fixture setup 失败，不作为产品失败证据。
  - 未结的通信收件与发件由原 owner 保留，当前没有按历史年龄裁剪这些记录的产品入口。回执截断、不可读及目标已接收但应答丢失均按原身份核实。未手工删除权威收件来模拟历史清理。
- [x] 3.4 迁齐普通排队、引导、内部唤醒、协作消息、后台任务和邮箱。复用持久任务与 Goal 的已有调度入口，保留派生请求首次访问对账。验证无客户端推进、暂停优先、定时任务到期、原身份重试与未知外部效果不重放。
- [x] 3.5 在 Workspace 生命周期接入受管理的有界恢复，合并同 Thread 在途处理，按需优先访问。验证公平分页、并发准入、排空、强制退出、重新挂载与旧持有者失效。用受控 Provider 分别核实派发前后崩溃时的实际请求次数。验证空队列暂停后无候选重启、旧快照不覆盖新控制、在途核验结束前收到新唤醒。
- [x] 3.6 核对所有调用方，移除被替换的启动全扫、旧恢复入口和测试替身。核验初始化完成后即使长期空闲再重启，也不会因历史记录存在而访问已结清 Thread。

- [x] 3.7 将写前登记、结算后复核和首次准入接到真实公共输入、后台工作、回执及流入口。清掉业务调用方重复通知和可跳过登记的生产路径。以不直接引用恢复模块的新来源验证无需修改启动流程，提交后通知前中断仍可找回。
- [x] 3.8 在工作区装配处将原 owner 的精确检查和接管／推进操作一起绑定，移除生命周期内分散的业务清单。验证必要绑定缺失、重复绑定、失效代次和同一 Thread 并发进入时的处理，保留局部异常隔离。
- [x] 3.9 合并同一轮复核的重复意图、终态及控制库读取。用同 Session 大量无关未结租约核实存在查询范围、打开次数和调度次数。覆盖结算与新接纳竞争、仅临时计算零额外登记、工具已提交效果仍可沿原业务身份恢复。


本轮验证以原业务提交次数和实际模型请求数为准。日志目录见第 5 组。

- `idle-parent-2.log` 与局部故障隔离回归覆盖真实 task 回传结清、父历史 v90 外键损坏、重启不打开闲置库、首次访问报错保留原件、同会话健康 Thread 及共享 Backend 的另一工作区。强退前后请求数保持 4 次。`assembly-verify4.log` 37 项通过，含 Rollout 升级。`owner-assembly.log` 59 项通过。
- `queue-final.log` 三项真实强退分别覆盖仅持有 claim、已封存但缺乏可安全重放证据、Provider 已接收。重启后累计请求数为 1、0、1。保留原执行、输入及控制状态，不能证明尚未提交时不重放。`handoff-final.log` 四项通过，含换代、双 Thread 与两种协议的委派。`comm-12.log` 122 项通过，`gateway-crash5.log` 八项通过。
- `recovery-retry-13.log` 16 项覆盖缺失与重复绑定、同 Thread 合并、新旧代次、结算竞争及单恢复槽交叉回传。公共入口负责跨库写前登记和提交后唤醒。按 Thread 查询租约的测试在同会话放入 300 条无关记录，检查限定身份的单条查询和构造次数。未建立第二份工作或回执账本。

## 4. 独立实施工作区空闲释放

- [x] 4.1 按配置、Git、文件、缓存、数据库、外部事件和持久终端／浏览器逐项核实使用者及可释放条件。复用生命周期和现有维护触发，默认空闲 30 分钟，与 Thread 空闲期并行。
  - 配置由挂载期 `ConfigService` owner 持有当前发布快照、shadow runtime 与文件 watcher；watcher 是检测用户配置修改所需的活跃能力，没有“停 watcher、休眠后重新验证来源并恢复 shadow runtime”的公开操作，因此 idle handoff 不关闭它。`ConfigSourceLayersMixin._build_source_graph` 的 URI memo 是每个图闭包内的临时缓存；其余配置缓存是单个当前 schema／配置计划，不是按请求增长的资源表。不可从生命周期层清空，否则会绕开配置 owner 的发布和候选语义。
  - Git 订阅归 `WorkspaceGit.events()`：订阅数归零即停底层 watcher/task 并清空 layout/status 快照；重新订阅先失效旧投影并重读真实仓库。普通文件操作没有常驻观察者；文件 watcher 跟随实际订阅队列。
  - SQLite owner 的连接按操作／事务打开关闭；存活对象持有数据库路径和有限的业务状态，不持有等待 idle 回收的连接池。全局或按 owner 有界的纯计算缓存不带外部句柄，也没有通用的逐工作区释放入口，不能由 Workspace 生命周期强制清除。
  - 外部事件通道按每个 subscription 的取消退出；需要在无人客户端时继续接收并推进的事件由原调度／owner 持有，不以客户端订阅数假定事件已经结清。`ExternalResourceLeaseLedger.active_kinds` 按未停止资源和未结 operation 聚合实际持有的资源类别。Gateway 插件配置 owner 通过 `resource_plugin_bindings` 将这些类别与 MCP 依赖映射到有效绑定，工作区生命周期只向驻留状态发布该 owner 支持的资源类别，不读取插件 ID 或维护插件清单。
  - WorkspaceRuntimeResidency 合并 Thread 执行租约、显式资源 lease 与外部资源 owner 的活动边沿，使用单调 30 分钟期限；Gateway handoff 不停 Backend，也不改配置、持久任务、写权或资源 ledger。无法证明可重建的持有项继续阻止插件休眠。
- [x] 4.2 接通用户访问、到期和外部唤醒，覆盖关闭与新使用竞争、双客户端共享观察、关闭一端、配置变更、失败重试和旧代清理。验证恢复候选不强制常驻，真正持有的资源不会被误关。
  - 受保护单测覆盖单调时钟到期后的新 lease 竞争、真实 `ExternalResourceLeaseLedger` 的 terminal/browser 持久资源类别通知，以及只在最后一项结清时重置空闲期限。真实 Gateway 用例 `test_workspace_activity_wakes_latest_version_and_ignores_stale_idle`（`out/tests/integration/gateway/test_workspace_plugin_activity/runs/run-2a8634a4f6e1`）覆盖休眠绑定切换到新配置版本、旧活动修订不覆盖新状态、旧 Backend generation 被拒绝、停机后重新激活产生新实例和 attempt。`test_service_plugin_workspaces.py::test_workspace_plugins_follow_owner_configuration_and_independent_lifecycle` 通过，覆盖两个独立工作区的插件配置和生命周期。Git 双客户端共享单仓库扫描及单端关闭见 4.3。
  - 同代配置快照竞争和关停后迟到的资源释放先在 `residency-race-before.log` 复现，修复后 `partial-handoff-final.log` 263 项通过。真实终端经认证交接到期，实例、插件和 PTY 进程未更换，仍能执行命令，见 `test_terminal_plugin_lifecycle/run-ac1c953baa88` 的 `terminal-actual-idle-handoff.json`。真实浏览器和 MCP 生命周期另见 `residency-live.log` 与 `test_mcp_plugin_lifecycle/run-6a1e369788a5`。
- [x] 4.3 使用可推进时钟和真实资源重复激活与释放，记录进程、句柄、观察者及内存，验证无人打开时的定时推进、事件追赶与最终停止无泄漏。
  - 受保护的 `test_workspace_residency.py` 与 `test_workspace_git_residency.py` 共 **7 passed**。真实 Git watcher 连续四次释放并重新激活，活跃时一个观察队列、一个 Git 观察任务、一个文件提交任务、12 个 Linux inotify watch；最后一位退出后队列与任务清零、watch 数归零，状态与布局缓存清空。共用 watcher worker PID 未变化，RSS 约 40 MB。另用 20 ms 生命周期期限验证无外部唤醒时定时器会发布休眠。逐轮样本见 `out/tests/unit/services/infrastructure/workspace_files/test_workspace_git_residency/runs/run-4dd0109cc3c5/nodes/node-2743141a35b5/artifacts/workspace-git-residency.json`。双客户端实测共用单仓库扫描一次，15 个原生观察路径和 40224 kB worker RSS，详情见 `out/tests/unit/services/infrastructure/workspace_files/test_workspace_git/runs/run-bd9585450fcc/nodes/node-90ef8fe9dc6c/artifacts/git-native-watch-cost.json`。单调时钟到期后重新取得真实资源租约，复核维持活动状态，没有发布休眠边沿。Windows 原生句柄数和完整 30 分钟墙钟运行未实测。
- [x] 4.4 将 Thread 取得执行资格及终端等实际使用接入 Workspace 活动边界。经原认证交接驱动独立插件进程，覆盖双 Thread 一次激活、远端只读零激活、持久资源阻止释放、旧代次、关闭竞争及离线重连。验收不引入额外清单策略或 Thread 对具体插件的依赖。覆盖同代次通知丢失和乱序、无运行注册的首次打开、部分休眠后激活及资源创建与释放竞争。
  - `tests/integration/gateway/test_workspace_thread_plugin_handoff.py` 经真实共享 Workspace Backend 的两条 Thread 消息／Job、模型回放屏障、Backend 原认证活动通知及 Gateway 独立插件进程，验证并发 Thread 只唤醒一个实例且两个 Job 都完成，1 passed。证据：`out/tests/integration/gateway/test_workspace_thread_plugin_handoff/runs/run-de1db63ca8f5/nodes/node-f0cef9720d09/artifacts/thread-plugin-activity.json`。真实独立工作区插件交接通过 `workspace-slots-1.log`；真实发行模板休眠切版与下一次活动唤醒通过 `bundled-final-6.log`；MCP 依赖变更后唤醒插件及冷启动复核通过 `cold-mcp-2.log`。这些均使用隔离 Gateway／Backend 和测试 Home。
  - 双 Gateway 下读取及预览保持远端休眠，见 `test_assisted_plugin_settings_relay/run-aa8003b27651`。真实运行时覆盖首次打开、旧代拒绝、重新连接后激活、终端持有和部分释放。通知丢失、乱序、离线重试、同代快照和并发释放用可控时序在 owner 入口核验，未在真实网络注入丢包。MCP 强退与配置解绑重验见 `test_mcp_plugin_execution_loss/run-395f91d149cc` 和 `test_mcp_plugin_reconfiguration/run-1e01f2d2c08b`。
  - 真实工作区 Hook 投递、终端与浏览器按工作区激活、调试准备与冻结的旧注册拒绝、两端共用观察及最后释放，见[独立插件验收 6.2](../package-workspace-team-plugin/tasks.md#6-工作区独立插件与休眠的交接)。双 Gateway 设置查询、原操作核验和同名目标隔离复测见 `test_assisted_plugin_settings_relay/run-1676ecd07bb9`。

## 5. 综合验收与清理

- [x] 5.1 通过真实 Workbench、Gateway、Backend 验证故障复现和恢复前后健康、目录、会话打开、消息发送及错误重试。核对原件、回报次数及无关历史零升级。若涉及前端，完成类型检查、构建、主题对比度及双客户端验收。
- [x] 5.2 按 100 个已挂载工作区、三个待恢复 Thread 对比空闲历史规模变化，记录恢复发现的索引读取、实际打开库数、就绪时长、恢复完成时间、内存、累计写入与净增量。用测试装具区分共享初始化与恢复开销。极端并发另按仓库 16 会话／128 活跃 Thread 口径，缩小实测和外推分列。
- [x] 5.3 记录首次及至少 20 次暖读的原始样本、p50/p95/max、request_id、响应大小、实际渲染和可用时间，含后台恢复与休眠唤醒。按原预算处理超限，不新增生产监控或放宽断言。
- [x] 5.4 更新受影响目录指引和架构入口，检查没有第二份业务账本、额外轮询或重复登记。用进程外超时与内存保护完成相关静态检查、真实入口回归和 OpenSpec 严格校验，记录命令、版本、产物、退出码及未验证范围。

- 未改版本对照和修复后结果见 1.2、3.3 及 `idle-parent-2.log`。原版冷启动即被 500 阻断，修复后 `test_bad_thread_recovery_data_does_not_block_sibling_or_second_workspace` 覆盖同会话和共享后端另一工作区继续使用。
- `task-owner-final.log` 的 174 项通过，另一个 Fork 探针直接运行缺少 matrix watchdog，已用 `bun run test:matrix -- --suite=unit-execution-failure-settlement` 重跑，`job-matrix-final.log` 全部 279 项通过。原持久任务、Goal、邮箱和后台工作调度按原身份恢复。
- `real-ui-fault.log` 在隔离服务停机后注入真实损坏和候选，重启后目标请求返回 503、阶段为 prepare。两个浏览器上下文均显示局部错误，恢复原件后一次重试，编辑器分别在 353.16 和 353.78 ms 可用。首次读取 42.9 ms，20 次暖读 p50 35.5、p95 51.9、最大 60.2 ms，每次 1415 B。样本与请求身份见 `test_thread_editor_identity/run-cae72e2fd617` 的 `thread-editor-result.json`。
- 休眠后的活动交接至真实插件 ready 为 891.48 ms。随后工作区 GET 首次 11.576 ms，20 次暖读 p50 10.343、p95 20.405、最大 24.229 ms，均为 469 B。原始样本见 `test_workspace_plugin_activity/run-2a8634a4f6e1` 的 `workspace-plugin-activity.json`。这组单独计 API 读取与唤醒，页面可用时间以上面的 Workbench 测量为准。

- `app/services/orchestration/AGENTS.md`、`app/agents/tools/AGENTS.md` 与 `docs/architecture/runtime-distribution.md` 已更新。未结编排只在原消息流工具待结行保留操作定位和精简回执，随父工具同事务释放。直接工具和扩展信封的待重启、目标离线、卸载成功和回执缺失重开检查均通过。相关回归见 `ptc-verified-unit-2.log`、`relay-receipt-2.log`、`wb-receipt-final.log`，协议、Ruff 和四个提案严格校验均通过。

本轮隔离验证使用根工作区 `33ebd65de` 加改动，命令和退出码见 `out/tests/temp/2026/12/29/pending_thread_recovery/artifacts/`。

- `real-ui-restore.log` 通过。真实 Workbench 双浏览器上下文、工作区歧义拒绝、同一 Thread 分屏与重开、损坏导航项、结构化故障提示及一次定点重试，见 `test_thread_editor_identity/run-d79e702f7df2`。该例仅替换首次 bootstrap 的错误响应验证 UI。首次 32.6 ms，20 次暖读 p50 33.3 ms，p95 47.9 ms，最大 49.7 ms，每次 1410 字节。原始请求标识见 `thread-editor-result.json`。完整 Workbench 类型检查、构建、Web 构建和协议生成一致性检查通过。
- `test_thread_recovery_capacity/run-512978cd60cd` 在 100 个真实 Workspace SQLite 库中只登记 3 个 Thread，覆盖完成后发现阶段 Catalog 读取为零。原始 I/O、内存及 16 会话、128 Thread 合成负载见 `thread-recovery-capacity.json`。此装具未启动 100 个完整运行容器。
- `cold-history-2.log` 中选取的 81 项冷历史和读边界回归通过。单独执行的 `turn-interrupt5.log` 两项真实 Turn 打断通过。后端强退后恢复已结束子执行回报用例通过，未重放子执行。

- `test_thread_recovery_capacity/run-de2e0290cab4` 两项通过。100 个真实工作区 SQLite 库、3 项待恢复，闲置会话 0、1000、5000 三组从启动到恢复完成分别为 0.487、0.110、0.094 秒，恢复发现未读取历史 catalog 页及无关 Thread。另测 100 库重开 0.747 秒，16 会话／128 Thread 合成写入 2944 项用时 0.292 秒。独立目录的原始时序、资源与写入数据见 `thread-recovery-idle-history-gradient.json` 和 `thread-recovery-capacity.json`，不外推完整服务的内存和就绪时间。
- 重生成两份 OpenAPI 快照，包含 Thread 定点重试、显式调试准备和插件库存／实例状态。接口、Proto、SSE 和 Gateway 声明专项 50 项通过。正式 Workbench 构建、296 份转换源码类型检查、25 份变更脚本转译、Ruff 与协议一致性通过，见 `debug-http-contracts-fixed.log`、`web-build-after-export.log`、`web-typecheck-after-export.log`、`mjs-last.log`、`ruff-final-consumers.log` 和 `protocol-final-consumers.log`。明暗主题与实例交接见插件 6.2。
- 扩展 API 合同检查 337 项通过、21 项失败。用未改产品源码的 `33ebd65de` 复跑失败用例，15 项 Fork 异常日志捕获、5 项旧 SSE 心跳路径和配置、1 项损坏快照错误文案均同样失败。对照见 `http-contracts-after-export.log` 与 `http-unrelated-baseline.log`。这组未计为通过。
