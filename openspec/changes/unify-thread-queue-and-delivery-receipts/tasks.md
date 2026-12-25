## 1. 合同和数据边界

- [x] 1.1 追踪用户发送、运行来源／持久任务、Goal、委派与其他会话通信的真实入口。标出普通排队、引导、信箱、仅发布、恢复及派生执行的归属，核对仍生效的 OpenSpec 及归并顺序，清点所有旧动作值、重复准入和「采用等于完成」消费者。
  - `SessionMessageOrchestrator.submit_user_message` 接收真人普通发送与引导。普通通信、通用持久任务和后台结果经 `RuntimeSourceDispatcher` 提交 rollout 待发输入。Goal 仅在原 Thread 准入允许立即推进时调用唤醒。邮箱归 `CommunicationService`，仅发布归 `publish_context`，暂停恢复归 `resume_execution`，派生执行归 `DerivedExecutionService`。`CommunicationObservationService` 按原采用和实际执行终态观察。当前任务定义、`manage_task`、编辑器和 runtime 使用统一动作值。依赖与 delta 合入顺序见 design 的 Context。
- [ ] 1.2 核对经用户验收的发布基线，用确认的旧版本真实入口生成旧默认和显式 `context_and_run`、旧 `steer` 及已受理未结算记录。先核实顺序、发布与执行效果及原回执，再实现受支持来源的转换。没有可验证基线时记录缺口，以当前格式实施并保留既有迁移。
  - 本地 `bun run release:policy list` 与远端 `refs/backyard/releases/*` 均无登记。开发历史中的 `context_and_run` 用于追溯调用方。现行维护链继续保留，1.2／1.3 的正式升级验收等待经用户确认的已发布来源提交。证据见 `queue-upgrade-current-path-and-baseline.log`、`queue-release-baseline-remote-check.log`。
- [ ] 1.3 通过既有升级入口验证只读预检、两进程争用拒绝、旧推进权退出后交接、迁移中断重入与旧程序接管门禁；验证新进程不会重新领取已派发或结果未知的旧输入，原操作、附件、顺序及回执保持可核对。
  - 原启动维护入口的隔离回归通过 16 项，覆盖现行 rollout、冻结迁移目标校验、活跃 owner 拒绝及只读预检后写入。测试装具将 rollout 降为 v82 时同步移除 v86 的新索引，保证来源结构与声明版本一致。见 `queue-upgrade-current-fixture-fixed.log`。当前结构的队列和派发恢复证据见 2.4、3.6，已发布旧入口生成的真实存量及双版本交接仍待 1.2 的来源确认。
  - 补跑原维护机制的 24 项隔离回归，覆盖迁移中断后重入、所存备份与原 JSONL、回退门禁、未结算维护事务和来源校验失败。见 `queue-maintenance-resume-and-rollback.log`。
  - `run-aab723b7f235` 从实际 Workspace 后端的公开入口留下两条暂停待发项。独立维护进程可以只读预检，后台持有所有权时执行写入入口被拒绝。旧进程强制退出后，同一维护入口取得所有权并确认当前库无需转换。新后端启动后保持原待发顺序及暂停状态，恢复后受控 Provider 按原顺序各收到一次。见 `queue-maintenance-workspace-process-handoff.log` 和 `task-workspace-owner-handoff-actual.json`。
  - `queue-existing-migration-settlement.log` 中 3 项已登记的 v82 迁移装具继续覆盖未结算旧引导的拒绝、旧输入原件保留，以及完成后的旧回执定点查询。正式发布数据仍待 1.2 的来源确认。

## 2. Thread 队列、推进与控制

- [x] 2.1 使用同一持久普通队列接收全部独立来源，统一队首领取和原操作恢复。迁移运行来源唤醒与任务调用方，清理提前分配运行对象及平行待发路径。保留默认优先、显式顺序、已领取槽、原执行因果资格和普通逐条开轮。
  - Workspace 普通派发读取原 rollout 的单一持久队首。用户、普通通信、通用持久任务和固定排队的委派回报均经原输入身份进入队列。普通任务用公开 API 受理后无 Job、Execution 或 `runtime_execution_wakeups` 记录，解除暂停后按 T、U1、U2 逐条开轮并由受控 Provider 核实。见 `run-1c2f811406c1` 的 `task-queue-manual-order-actual.json`。
  - 普通通信提交时保留协作来源身份。rollout v86 将旧协作引导标记扩展到普通待发项。`queue-communication-cold-current.log` 的 4 项真实进程故障验收覆盖原 inbox 受理、队列接受后 inbox 未确认和领取后尚未确认。
  - 正式团队分派保留看板的原 Job／Turn 绑定，成员初始化、分派及定向取消沿同一持久队首与原派发回执重入。复测通过 8 项，覆盖团队成员初始化不会唤醒父 Thread、原回执重入不会产生第二个 Job、取消沿原派发身份恢复。见 `queue-team-fixed-work-final.log`。Goal 仅以原子空闲条件即时领取，显式恢复继续绑定原暂停关系。
- [x] 2.2 对真实 Thread 的版本和条目身份提交重排、撤回、取回编辑、转引导；按来源、权限和阶段返回逐项能力与拒绝原因。转引导只移动原输入，完整保留附件和来源，保留安全模型边界及合法开轮。
  - 本地协作的转引导在提交、领取和封存时使用原 inbox 的实际引导资格。经真实 Gateway 验证同一普通输入转换并幂等重试，发送方原接收回执不变；仅有普通发送授权的远端消息无法经目标队列转换，仍留在原普通队列。见 `queue-collaboration-conversion-local.log` 和 `remote-collaboration-policy.json`。普通用户项与协作项可混合重排，保留原输入身份并拒绝过期队列版本。目标 Thread 暂停时可撤回普通协作项，来源端取得撤回结果并可在重启后沿原 ID 核对。见 `queue-paging-and-withdrawal-gateway.log`。任务重排与原身份转换由 `run-1c2f811406c1` 验证，真人附件取回编辑见 2.4。
- [x] 2.3 在原调度 owner 提供原子空闲准入供 Goal 普通推进，派生执行消费同一权威队首与忙闲资格。分别控制普通入队与 Goal 领取、Thread 暂停与 Goal 领取的两种提交顺序；验证最后一个阻挡项撤回时能重新判断，被阻挡时没有 Goal 队列、占位 Job 或重复开轮。
  - `queue-final-goal-recheck.log` 在真实 Backend／Gateway／Provider 回放通过四项顺序检查。含未绑定用户项阻挡 Goal 和空闲派生、冷却解除、撤回最后一个阻挡项、空闲暂停先受理，以及 Goal 已领取后暂停并接收下一条普通输入。`queue-final-control-recheck.log` 验证调度临界区与暂停互斥。
- [x] 2.4 在接收后、领取后、转引导后及首次封存后分别覆盖响应丢失和冷恢复；验证原身份幂等、异预像冲突、过期 revision、撤回与领取互斥、支持附件的取回编辑，以及跨任务／跨 Thread 无误调度。
  - 同一操作异载荷返回 409。打断后冷恢复保留原引导身份和附件引用，正式 `for_edit` 取回后原回执收敛为撤回。真实 FIFO 硬退出与重入回归同批 3 项通过，见 `queue-steer-and-fifo-recovery-current.log`。
  - 附件取回改为按原消息 ID 读取并校验其附件，写入时仍复核原项是否可编辑。真实 Gateway／Backend 硬重启复测 `run-5811375ddd0c` 保留原引导操作、消息、接收提交和附件引用，使用正式 `for_edit` 撤回成功。见 `queue-attachment-point-read-cold.log`。
  - `run-9cf4559c643a` 经 Gateway 验证原普通输入转为引导后，动作回执、同键重试与按原输入身份定点读取都报告 `start_or_steer_turn`，封存后仍保留新方式和原输入身份。受控模型先在原 Turn 采用两条引导，原普通队首随后独立开轮。见 `queue-converted-receipt.log`。
  - `run-692547e4c56d` 从真实 Gateway 提交转引导后硬重启，不使用该提交响应，按原操作查询并重试。跨 Thread 转投和过期版本均返回 409，重启后保留原提交、消息及投递方式，另一 Thread 的暂停队列不变，受控 Provider 只收到崩溃前原请求一次。见 `converted-queue-input-cold.json`。其余故障窗口见 3.6。
- [x] 2.5 迁齐 Composer、控制 API、生成协议及 Workspace 调度入口的用户打断／暂停。使用实际 Workbench 和 Gateway 延迟命令，使 A 结束、B 领取后才受理，确认打断绑定 B、暂停关闭 Thread 推进门（含空闲）；让已受理的停止信号在 C 启动后送达或用原身份重试，验证 C 不受影响。让 A 的工具结果和来源回填在 B 活动时到达，确认按 A 的归属结算且未进入 B 的模型请求。
  - 真实双 Chromium 通过 `thread-interrupt`、`thread-pause`。迟到的 A 工具结果及定向来源经实际 Backend 和模型回放验证，B 的请求仅含配对的历史工具结果。产物为 `out/tests/temp/2026/12/24/openspec-followthrough/artifacts/` 下的 `queue-control-workbench-final.log`（取 `thread-interrupt` 用例）、`queue-pause-final-workbench.log`、`queue-late-execution-callbacks.log`，最终控制单测 54 项通过。
- [x] 2.6 验证将队列手工排成 T、U1 后插入 U2 得到 T、U1、U2。覆盖冷却解除后领取原队首、取消或来源到期后推进下一项、证据不可用时保留原项，以及重启后由后端恢复唤醒；读取和重连均不得触发领取。
  - `run-f3331038b429` 经真实 Gateway 将协作 C 与用户 U1 重排成 C、U1，再插入 U2。三条未领取记录均无 Job，SQLite 与受控 Provider 的实际顺序一致。见 `mixed-queue-manual-order.json` 与 `queue-mixed-order-gateway-recheck.log`。
  - `run-4fc0ad31c95b` 加入已在等待的协作引导。旧排序会让引导先于后到的普通协作项，修复后普通位置继续是 C、U1、U2。引导在 C 的首个安全请求被实际采用，未单独领取 Job。4 项 Gateway 回归通过，见 `queue-mixed-steering-gateway.log` 与该运行的 `mixed-queue-manual-order.json`。
  - `run-1c2f811406c1` 验证任务 T 与 U1、U2 的真实顺序。未绑定队首的冷却原因由 Job 调度和同一待发快照交付。`queue-cooldown-head-reason-real.log` 通过 4 项回归，覆盖公开待发 API 的冷却原因、解除冷却后正常采用原输入、撤回后的 Goal 续跑以及恢复后的原 Job 领取。
  - `run-299c794c7a59` 通过 6 项回归。来源资格暂时未知时仍保留 T、U1、U2，待发读取可检查展示资格，真实领取调用次数不增加。调度重新收到就绪事实后 Provider 按 T、U1、U2 接收。事件任务和持续状态任务分别经过暂停、终止后，失效队首均撤回且无 Job、Execution 或封存引用，后继真人输入独立开轮。见 `task-cancel-head-verified.log`、`task-queue-manual-order-actual.json` 和 `busy-task-actual.json`。硬重启、重连与只读恢复另见 2.4、4.3、5.2。

## 3. 采用回执、任务和通信

- [x] 3.1 由已有输入、封存请求和执行 owner 分别提供接收、领取、首次采用、Provider 派发及终态。普通开轮关联真实执行，轮内采用关联真正承载输入的装配与执行，避免提前派发、超预算省略误报、完成状态回退及按历史扫描对账。
  - 开轮回执从原队列行读首次包含根输入的封存引用。真实 Gateway 重启回归在已领取未封存处观测空引用，封存后普通开轮与同请求引导关联同一实际装配，越过两个退出窗口后引用不变。另一真实请求证明普通排队输入的新 Turn 与前一轮引导使用不同的装配。见 `queue-adoption-current-source.log` 和 `queue-history-comparison.log`。
  - 定点查询在同一 SQLite 快照从封存关联索引取得首个 Model Call 的派发状态，并从原 Execution 读取终态。`run-ce9db43bf115` 的两个重启产物显示，封存后尚未登记调用时派发为空，实际接收一次、未记账后退出时派发为 `unknown`。两种情况中的原执行均为 `execution_lost`，没有额外请求。两窗均取得完整产物及断言通过，该批次的长历史性能子项超预算，随后整批达外部期限。见 `composer-queue-restart-budget.json` 与 `queue-input-facts-and-bootstrap.log`。
  - 最终回归 `queue-shared-adoption-job-verified.log` 通过 3 项真实 Gateway／Backend／Provider 用例。轮内采用与普通开轮共同返回实际 Job、Execution 和 Turn；Model Call 在本地完成登记后关联原封存。封存后与 Provider 已接收后的两处硬退出按原身份对账，受控 Provider 无重复接收。
- [x] 3.2 将任务动作定义、API、`manage_task` 和生成协议迁到四种动作。覆盖事件和持续状态的校验、状态同值不重复、发布后执行未受理时的原 Run 恢复、邮箱及仅发布不唤醒、`after_delivery` 独立结算，验证轮内采用的用量和取消按真实执行归属。
  - 邮箱动作从原 Thread 邮箱收件，Run 只保存收件引用。`run-3361492f99ed` 经公开任务 API 和真实后端硬重启验证非法持续状态、收件后 Run 记账前退出、原收件身份恢复及 `after_delivery`。收件不唤醒 Thread，模型通过原 `collect_background_messages` 读取一次。见 `queue-task-mailbox-final-real.log`。
  - `run-0d46960950ca` 在邮箱接收后、任务 Run 记账前发起 Thread 删除。删除流程沿原收件身份结算 Run 后回收 Thread，模型调用为零。见 `task-mailbox-deletion-receipt-actual.json` 和 `queue-mailbox-deletion-receipt.log`。
  - `run-1c2f811406c1` 通过 7 项任务回归。验证 `after_delivery` 当前接受的工作继续完成，持续状态同值不重复发布，状态发布后、输入入队前硬重启复用原状态与原 Run 并只请求模型一次。同轮两个任务采用同一实际装配，各只出现一次且均不重复计入共享 Token。见 `task-queue-order-recovery-serial.log` 及 `state-before-input-recovery-actual.json`、`task-steering-shared-actual.json`。
  - 共用执行的任务取消回归见 `task-shared-steering-cancel-real.log`。定向回归 `task-queue-source-read-vs-claim.log` 从受控模型执行实际 `manage_task`，验证仅能管理当前 Thread 的任务。
- [x] 3.3 通信观察按实际采用和真实响应终态推进。按原委派关系登记回报，在已有通信／任务记录中保存确有必要的最小约定和交付结果。清理执行根一次性推断和旧 `steer` 匹配，保留已有团队和跨端权限校验、原通信显式回复及原父子自动回报。
  - 历史收件按原执行与操作身份读取实际采用事实，去掉按旧 `directed.mode` 值选路径的分支。旧已采用引导继续等待原执行终态，旧未采用输入直接取消，后继执行的完成不会串入原等待。`queue-input-facts-communication-unit.log` 共 66 项通过。
  - 最终源码复测 `queue-communication-owner-final.log` 通过 4 项真正的 Gateway／Backend／Provider 用例，覆盖两个来源共享执行时各自观察原终态，以及三种委派回报接受窗口的真实进程恢复。
- [x] 3.4 从公开工具或后端公开接口验证普通与轮内结果、邮箱等待、混合来源不会广播及权限撤回。在子执行终态已提交但父 Thread 未接收回传时重启，核对两处状态并沿原身份恢复；回传已持久但回执丢失时验证冻结载荷。让显式最终回复与自动回报交错提交，测父 Thread 实际接收和采用各一次。
  - `queue-report-recovery-real.log` 共通过三个真实进程重启用例，覆盖子执行终态后尚无回传、已提交引导回执和已提交普通队列回执。`queue-explicit-race-verified.log` 共通过两个公开工具用例，显式回报保留时只采用显式回报，撤回时沿原身份补一条自动回报。两种交错均从持久队列确认唯一采用身份，并在受控 Provider 检查一次实际接收。
  - `queue-communication-recheck.log` 通过真实 Gateway 的封存前后撤回、邮箱收件和消费回执、跨 Gateway 目标受理后重验权限。`run-1cf77d8691c7` 中两个来源的消息各进入同一次真实 Provider 请求一次。使用真实等待时钟，两个 `wait_for_thread` 在采用后仍分别超时并报告 `running`，目标结束后各自取得带原通信身份的完成结果。目标回复和两个来源正文均未广播给等待方。原始证据见 `two-source-execution-observation.json` 及 `queue-communication-real-wait-clock.log`。
- [x] 3.5 从实际 `task` 工具入口冻结 `result_delivery`。真实 Backend 与模型回放的 `test_task_fixed_queue_does_not_join_its_parent_turn`、`test_parallel_delegation_reports_share_one_model_boundary` 和 `test_committed_delegated_result_recovers_before_initial_dispatch` 共 5 项通过。固定排队、方式不符拒绝、无预造 Job、同轮和新 Turn 的结果各一次均已覆盖。固定排队的暂停＋硬重启回归另行通过，恢复后在推进门开启前保留原记录且未新增 Provider 调用。
- [x] 3.6 经真实调度与受控 Provider 注入两个崩溃窗口。领取后且有未派发证据的请求，实际接收数从零到一；Provider 已收到而本地确认未提交的请求，实际接收数保持一且原派发结果未知。断言原输入与执行归属，检查没有重复提交可能已有副作用的工作。
  - 原领取在恢复前后的 Provider 实际接收数为 0→1（`queue-provider-claim-real.log`）。封存后、发送前退出保留封存及未派发证据（`queue-provider-unknown-verified.log`）。Provider 接收后退出的最终用例通过（`queue-provider-dispatched-final.log`），同一请求仍只有一次实际接收，原派发为 `unknown`，输入、封存与 Execution 身份未改变。

## 4. Composer 和任务设置

- [x] 4.1 用同一权威待发投影驱动计数、详情、分页和动作。两条起显示全部待发来源，单条保留原显隐；原发起端首次确认时自动展开一次。只给获准真人项展示编辑，其他来源正文只读。旧行过滤、状态推断和重复前端队列入口迁完后删除。
  - `mixed-queue` 通过双 Chromium／正式 Workbench。真实后台任务与用户项按后端顺序显示，只有发送端自动展开，任务预览留在 Composer 且未进入 Transcript，单条任务沿原显隐。窄宽及明暗主题现场产物见 `out/tests/integration/clients/web/test_execution_steering/runs/run-e9ebc084c51a/nodes/node-5388e22d16af/artifacts/`。其余来源的操作能力继续跟踪。双 Chromium 经实际 Workbench 与 Gateway 加载 35 条待发项，使用键盘跨第 32 条调序，两端收敛为同一顺序。见 `run-9c7a2f8fc77a` 的 `execution-steering.json`。
  - 行操作字段同步由原队列投影经 HTTP、生成的事件校验器和 WS 交付。两个真实 Workbench 核对相同顺序及用户项可编辑、任务项正文只读。见 `run-8623427adf21`。
- [x] 4.2 使用共享任务定义渲染四种动作和可选的合法参数，运行详情区分收件、保存、排队、采用、派发、响应及回传。继续使用状态栏主题控件、窄容器溢出、无障碍焦点和已有失败反馈。
  - `run-a01eecf4d846` 在真实 Workbench 创建邮箱任务，核对 `state` 与邮箱的互斥、原 Run 的收件详情和空执行队列。窄视口支持键盘操作，明暗主题分别检查 10、11 项文字，均零告警。记录、截图与对比度原始输出位于 `out/tests/integration/clients/web/test_execution_steering/runs/run-a01eecf4d846/nodes/node-a495eba9c346/artifacts/`。
  - `run-19df6f4db2db` 由受控模型调用 `manage_task` 创建定时任务，在真实 Workbench 增加脚本条件并改为引导。任务 ID、定时选项及下次执行时间保留，表单和高级配置重开后读到同一版本，模型再次调用工具也读到新定义。见 `task-model-workbench-retest.log` 和该运行的 `execution-steering.json`。
- [x] 4.3 在两个独立浏览器上下文通过真实 Workbench／Gateway／Backend 检查所有来源、原端自动展开一次、跨端重排／撤回／转引导、批量不覆盖新入队项及断线重连；验证关闭一端及单次操作通知丢失后的有界恢复，确认无历史重拉及业务空闲轮询。
  - `mixed-queue` 验证首端打开批量撤回菜单、次端新增输入后，首端只撤回打开菜单时所见的三项。原活跃执行结算后，次端新增输入是 Provider 实际收到的下一条根输入。两个主题各检查 5 项，均为零告警。命令、实际请求和窄视口截图见 `run-8623427adf21`。
  - `run-710af53929fc` 中次端跨过真实 WebSocket 断开，首端用键盘重排两条用户输入，保持已绑定任务的位置。次端只通过重连恢复原队列顺序，约 1.90 秒，期间有 4 次其他初始化 GET，队列和历史 GET 均为零。次端收到批量撤回后关闭，留在首端且未被撤回的输入仍由 Provider 正常执行。见 `queue-mixed-workbench-reconnect.log` 和对应的 `execution-steering.json`。
  - `run-f6f5db56eb47` 在重连约 1.91 秒收敛后，从次端将原用户项改投引导，两端均显示「引导待采用」并保持操作与消息 ID。重连期间队列和历史 GET 均为零，其他初始化 GET 共 4 次。后续批量撤回与关闭次端后首端继续推进均通过。见 `queue-mixed-workbench-steer-reconnect.log`。
  - 双 Workbench 的 `run-9c7a2f8fc77a` 验证已加载续页在同 revision 首屏到达和跨页调序时正确收敛，单测覆盖旧页迟到。`run-261d38e09431` 中 35 条待发项跨断线和第 32 条调序，约 1.90 秒收敛。恢复期间 4 个初始化 GET，历史和队列 GET 均为零。两端随后都读齐同序的 35 条。见 `queue-pagination-reconnect-final.log`。
  - `run-3d51ae480b8b` 丢弃单次待发更新后断开第二端的连接。两端分别在 2／24 Turn 负载验证重连队列顺序，重开时等真实活动提醒初始化收尾后开始统计，两组业务空闲请求均为零。

- [x] 4.4 普通发送等待附件时冻结本机发送意图并腾出编辑器，沿现有草稿和上传机制恢复，附件全部就绪后用原操作身份提交。覆盖失败、刷新缺文件、重试、取回编辑、撤回与在途回执丢失。经双客户端验证权威队列位于本机等待项上方、后端只收到正式附件、引导需附件就绪和手动提交，以及并发 Goal 或普通消息按权威顺序推进。
  - `queue-waiting-workbench-real.log` 在双 Chromium／正式 Workbench 通过，覆盖普通发送腾空编辑器、引导暂不发送、其他端不观察本机等待、权威普通消息先入队、原操作随后仅提交正式附件 URI。明暗主题文字对比度均零警告。产物见 `out/tests/integration/clients/web/test_execution_steering/runs/run-bfa01925f4e3/nodes/node-cd0a851c0df8/artifacts/`。
  - `run-252358577523` 在首次上传失败后从原行重试，并主动丢弃后端已提交的 POST 响应。原操作经定点回执收敛，实际发送一次，另一端看到队列顺序一致。`run-9ab0d286f148` 注入本机附件源文件缺失，刷新后仍找到原操作及缺文件提示。取回编辑恢复原正文，撤回后两次操作经后端定点查询均未接收。两个运行各自保留 `execution-steering.json`。

## 5. 集成复审与性能验收

- [x] 5.1 运行受影响的静态分析、生成协议一致性检查、后端定向回归、真实前端类型检查和 `bun run --cwd src/clients/web build`。对实际渲染入口执行明暗主题及相关状态的 `check:theme-contrast`，目检键盘、窄分屏和错误反馈。
  - 复核通过生成协议一致性检查、Web 真实 TypeScript 检查及完整 Workbench 构建。修正活动订阅先启动后登记首个观察者的顺序，覆盖连接建立时立即交付的第一条状态及已加载会话摘要。产物见 `queue-protocol-final-check.log`、`queue-web-tsgo-fixture-recheck.log`、`queue-build-fixture-recheck.log` 和 `queue-unit-fixture-recheck.log`。
  - 分页改动后，后端 39 项与前端 44 项定向单测、Ruff、真实 TypeScript 检查及完整 Workbench 构建通过。双 Workbench 明暗主题各检查 16 项文字，均零告警。见 `queue-paging-unit-verified.log`、`queue-paging-client-verified.log`、`queue-paging-workbench-typecheck.log`、`queue-paging-workbench-build.log` 和 `run-9c7a2f8fc77a` 主题原始输出。
  - 最终应用协议生成检查、完整 Workbench 构建和 Web 的 TypeScript 原生检查通过，分别见 `task-queue-app-protocol-recheck.log`、`task-queue-final-web-build.log`、`task-queue-final-tsgo.log`。额外执行的根 `tsc` 在基线已有的 `spyOn` 推导与 DOM `moveBefore` 声明处报错，见 `task-queue-final-frontend.log`。最新双 Workbench 35 条待发场景明暗主题各检查 16 项，均无告警。

- [x] 5.2 用短／长历史但同等当前待发量的负载，对比冷开、暖读、回执定点查找及一次变化后的两端恢复。核验队列页、观测负载和 SQL 定位与历史长度解耦；记录响应及 WS 帧字节、业务请求数和实际可操作时间。按交互预算验收暖读 ≤512 KiB 的 p95≤500ms、单次≤1500ms，正确 Thread Composer 暖开≤2000ms，首个未缓存读取≤3000ms。
  - 历史启动只从原队列 SQLite 快照读活动 Job 及有限条已绑定待发摘要。Gateway 历史首屏显示受控在途 Job 的真实引用，暂停时的未领取输入没有伪造 Job。`run-ce9db43bf115` 的 2／24 Turn 比较中，首屏最大 15,950／15,966 字节，未新增 Provider 调用。同批长历史首屏暖读 p95 843.75 ms、最大 1,833.54 ms，超过预算，需独立复测。完整待发页及双端恢复尚未完成。
  - 独立复测 `run-ed2cb9742a00` 固定两条待发，以 2／24 Turn 各测 20 次完整 Gateway 响应。历史首屏首读 125.59／123.31 ms，暖读 p95 108.32／129.42 ms，最大 116.85／154.76 ms，最多 15,950／15,966 字节。队列暖读 p95 37.52／53.50 ms、定点回执 40.24／48.72 ms，三条路径都符合 API 暖读预算，未新增 Provider 调用。原始样本及 request_id 见 `pending-read-history-comparison.json`，命令、指纹和退出码见 `queue-bootstrap-isolated-recheck.log`。Composer 可操作时间仍单独验收。
  - `run-8d4698149dc8` 经 Gateway 读取 35 条输入并跨第 32 条重排。过期游标返回 HTTP 409，读取未触发 Provider 派发。首页首读 33.88 ms，20 次暖读 p95 42.53 ms、最大 44.00 ms，样本约 3.3 KiB。真实 SQL 计划确认未结算检查走部分索引、续点按原提交 ID 定点寻址、页行按调度索引定位。完整样本、字节数和 request_id 见 `composer-queue-pagination.json`。
  - `run-6b91e5026f73` 独立测量 2／24 个已完成 Turn、各两条待发时的 Gateway 完整响应。队列暖读 p95 41.98／41.05 ms，定点回执 40.46／39.95 ms，历史首页 110.86／184.27 ms。两项原始样本已落盘，批次在第三项达到进程外期限，分页由上述独立测试通过。
  - `run-3d51ae480b8b` 固定两条待发，2／24 Turn 在真实双 Workbench 的冷开最慢为 507／800 ms，暖开为 328／344 ms。丢弃事件并重连后约 1.99 秒恢复，待发恢复帧为 2373／2379 字节。各有 5 次其他初始化 GET，队列和历史请求为零。两个用例均通过，见 `task-queue-final-workbench.log` 和各自的 `execution-steering.json`。
- [x] 5.3 暖 API 按真实路径到完整响应留至少 20 次未筛选样本，报告 nearest-rank p50／p95／max、首读、request_id、数据规模、源码指纹、命令和退出码。复用原测试装具及进程外超时和内存保护。超预算按证据归因，记录未验证范围。
  - 派发后失联场景空闲读取原复合队列，12 Turn／24 Item，首读 37.15 ms，20 条暖样本 p50／p95／max 为 40.17／54.77／56.52 ms，响应 3444 字节。原始响应、请求 ID 与未筛选样本见 `out/tests/integration/backend/sessions/test_composer_queue_recovery/runs/run-da8904d176ec/nodes/node-3147eae63e70/artifacts/` 中的 `composer-queue-read-budget.json`。长历史、各条目操作和双端恢复仍待按最终权威队列验证。
  - 固定两条待发输入，真实 Gateway／Backend 冷重启后比较 2 与 24 Turn。队列首读为 30.10／38.96 ms，20 次暖读 p50／p95／max 分别为 31.43／53.18／365.34 ms 和 36.08／49.14／53.26 ms，响应最多 2182／2188 字节。定点回执首读为 23.79／31.76 ms，暖读分别为 30.61／98.94／546.89 ms 和 32.66／43.05／54.05 ms，响应最多 597／599 字节。只读对账期间没有新增模型调用。`run-49867caeef69` 保留完整样本和 request_id，`queue-history-comparison-command.log` 保留命令、指纹及退出码。这批测量早于行操作能力字段加入。
  - 加入行操作字段后重测 `run-8dc42f08c473`。2／24 Turn、4／48 Item、18,354／220,315 字节历史，均有两条待发项。队列首读 31.38／33.10 ms，20 次暖读 p50／p95／max 分别为 28.97／40.17／46.15 ms、33.39／40.74／41.19 ms。回执首读 31.78／26.13 ms，暖读分别为 27.19／33.03／33.95 ms、28.20／35.98／38.47 ms。响应最多 2,290／2,296 和 597／599 字节，读取未新增 Provider 调用。原始样本和 request_id 见运行产物 `pending-read-history-comparison.json`，命令、源码指纹及退出码见 `queue-history-row-actions-comparison.log`。完整 Composer 打开及双端断线恢复的预算仍在 5.2 跟踪。
- [x] 5.4 复审当前 owner 依赖和写入链，核对普通队列、回执、前端操作权限及旧策略调用方。核对 OpenSpec strict 状态。经确认的发布数据和双版本写入权交接由 1.2／1.3 验收。
  - `RuntimeSourceDispatcher` 和真人准入提交至同一 rollout `execution_queue`，原 Job 调度领取统一队首。接收、采用、派发与终态引用原输入、封存、Model Call 和 Execution；通信及任务 owner 保留各自结果与原引用。Composer 消费后端行能力，动作在原 owner 内重新校验。生产代码已无 `context_and_run`。仍使用 `steer` 的动作名指转引导操作或原执行的引导原因，投递策略统一为 `start_or_steer_turn`。`expected_execution_id` 仍用于恢复暂停执行及定向团队控制。复审与严格校验证据见 `openspec-followthrough-final-strict.log`。
