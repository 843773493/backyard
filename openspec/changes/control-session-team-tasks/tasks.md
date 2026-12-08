## 0. 可独立接入的列表展示

- [x] 0.1 从现有权威团队快照接入成员标记和只读筛选，保持 main Thread 固定。团队摘要入口可直达对应列表筛选。

真实 Workbench 经 Gateway 验证 Composer 组队、两端筛选及列表断线恢复。一个团队的摘要连续暖读 20 次，每次 494 B，p95 41.74 ms，最大 47.80 ms。两端会话打开分别为 302 ms 和 526 ms，稳定空闲 3.2 秒无业务 HTTP 请求。原始证据在 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/probe.qGXZpI/`，同目录树保留公开合同、fanout 冷恢复、类型检查和完整构建结果。三工作区正式场景在启动 C 节点时未通过 MCP 连接，未进行其浏览器阶段。

## 1. 成员与任务归属

修改共享的协作派发、Thread 列表投影或控制合同前，确认 `unify-thread-task-turns` 对应代码已形成稳定基线。核验协作准入回执可重试和恢复、子 Thread 可精确控制且普通队列保持原义。精确控制依赖的失败须先归因收敛。只读列表筛选可独立推进。

- [x] 1.1 分离委派创建事实和当前成员资格。统一现有成员读写及授权，接入已发布子 Thread 的加入、退出与协作 revision。
- [x] 1.2 从原派发持久回执绑定目标 Turn，支持引用工作区计划。沿原执行 owner 接入用户 steer、暂停、继续、精确打断和取消。结清派发重试、未领取输入、完成竞态及旧资格的迟到回报。
- [x] 1.3 复用既有团队来源发布，按原激活边界应用加入和退出。用真实模型请求封存核对前后正文和 revision，确认计划全文不会随状态更新重复注入。
- [x] 1.4 为协调者 Agent 接入有协作来源的精确补充输入，复用 steer 阶段及回执，核对封存与历史均保留真实来源。

## 2. 工作台交互

- [x] 2.1 在主窗口右侧侧边栏的 Thread 行接入加入／退出及键盘操作，显示明确团队和阻挡任务，复用原对话入口与权威更新。
- [x] 2.2 从统一任务准入投影最近任务时间，复用准入事件更新原列表的顺序，保持右键目标稳定。
- [x] 2.3 接入团队任务可用动作、真实运行计数和面板近期成员变化。复用 Gateway realtime，详情按需加载。

## 3. 验证

- [x] 3.1 在真实 Workbench 和两个独立浏览器上下文验证已有 fork 加入、团队任务控制、退出后继续普通对话、两端同步及断线恢复。同一流程验证状态栏打开团队筛选、新任务重排和输出时行位置稳定。定向覆盖过期控制与取消队列时的实际结算。
- [x] 3.2 复用现有装具测团队摘要暖读和会话打开，记录数据规模、原始时长、p95/max、request_id、源码指纹及未验证范围。执行相关静态检查、前端真实类型检查和 Web 构建。

成员资格子链路已在两个独立 Workbench 浏览器上下文验证。已有 fork 右键加入、键盘退出，两端实时同步且断线后能补读。退出后的普通对话沿原入口完成。上游回放收到的实际模型请求保留两条原先封存的团队来源，并追加各自的撤回 revision。20 次团队摘要暖读每次 494 B，p95 23.71 ms，最大 26.02 ms，两端 Composer 分别在 402 ms 和 516 ms 可操作。原始证据在 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/membership-browser.E3qmI7/`。

两个独立 Workbench 浏览器上下文已验证 Fork 继承历史时不提升排序、真实发送使对端更新列表、菜单打开期间保持行序、关闭后应用新顺序及断线后的目录补读。一个团队、三个子 Thread 的摘要与完整列表分别暖读 20 次，摘要 494 B，p95 87.28 ms，最大 90.72 ms，完整列表 2276 B，p95 107.91 ms，最大 162.37 ms。两端 Composer 可操作用时 317 ms、475 ms，稳定空闲 3.2 秒内业务 HTTP 请求为 0。原始记录在 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/thread-order-browser.Wvzb3k/`。

真实 Workbench 派发带计划引用的团队任务后，两端收到结果，任务板保留原派发 Turn 与 Job。成员的两次实际模型 HTTP 请求均包含计划引用，自动装配未读入计划原件，点击引用才打开工作区文件并定位到第 3 行。原始记录在 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/task-plan-line-browser.pP8uaA/`。

迟到的派发失败保留已登记的任务结论。同一回执的恢复、拒绝改绑和失败竞态已补验，记录在 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/dispatch-race-checks.c00uWg/`。

2.3 的成员历史已接入主窗口右侧 Thread 面板。展开后从原账本返回最近 20 条手动加入与退出记录，团队版本变化通过原实时订阅触发更新。两个独立 Workbench 浏览器上下文验证了跨端加入和键盘退出、最新记录在前、收起时后续变更不请求历史，以及重新展开补读。0～3 条记录的响应为 87～1107 B。原始响应 ID 和结果见 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/membership-history-verified.K71WNy/team-probe-result.json`，前端实际类型检查与构建见 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/membership-history.GYQT9J/`。

1.2 的精确打断已复用原执行 owner。向原打断接口提供 `execution_id` 只结算目标执行，保留同 Thread 队列和无关资源；目标失效返回冲突。真实 HTTP 测试验证了目标校验、已提交工具结果保留，以及同一 Thread 的排队输入仍能正常执行。原始验证见 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/task-interrupt.P9EWnS/`。待派发撤销、原派发回执恢复和精确打断结算的聚焦集成结果见 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/full-control.ib4EfM/focused-integrated.log`。

最终双浏览器验收通过。两个独立 Workbench 浏览器上下文经 Gateway 验证加入团队、状态栏筛选、任务重排、用户与协调者补充、安全边界暂停、队列取消、拒绝错误的执行身份、继续推进、断线恢复和退队后普通对话。取消后同 Thread 的普通输入正常执行。协调者补充的原回执为 `applied`，封存请求与历史回读保留来源，canonical 类型为 `runtime_notice`。模型 HTTP 响应使用仓库回放装具。原始结果、命令、退出码、请求 ID 和源码指纹见 `out/tests/temp/2026/11/29/control-session-team-tasks/artifacts/team-final.jlFzAI/`。

一个团队、两个子 Thread、两项团队任务时，20 次摘要暖读每次 546 B，p95 152.72 ms，最大 194.93 ms。两个 Composer 分别于 330.43 ms、533.44 ms 可操作。最后一次发送的收尾请求结束后，两端连续 8 秒无业务 HTTP 请求。Workbench 类型检查、Web 构建、定向前端 27 项、后端单元 42 项和聚焦集成 8 项通过。补充 checkpoint 检查 67 项通过，历史视图续页另有一项期望 `InvalidTurnCursorError` 而实际得到 `StaleTurnCursorError`。命令和原始输出见 `full-control.ib4EfM/` 和 `checkpoint-final.EQTPHH/`。
