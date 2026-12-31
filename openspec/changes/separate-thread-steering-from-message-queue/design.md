## Context

`unify-composer-queue-steering` 当前把 Composer 的补充方式保存在普通队列行。Thread 协作已有执行输入、普通派发和信箱，自动后台结果已有按原执行或独立任务交付的合同。以这些已落地行为为前置，见下文的规格叠加顺序。

参考 Codex 的 `start_or_steer_turn` 表达 Thread 输入意图。Backyard 的引导入参只绑定 Thread，采用事实才记录实际执行身份。 [Codex 核心入口](../../../reference_repo/codex/codex-rs/core/src/codex_thread.rs)

## Goals / Non-Goals

让「引导」成为可直接触发的 Thread 消息投递动作，退役普通队列补充和绑定 execution 的旧输入控制，同时清除等待打断后投递。复用工作区现有调度、封存、授权与回执。停止、暂停、继续、取消、审批、信箱和只发布上下文继续由原 owner 提供。

## Decisions

### 1. 同一 Thread owner 决定两条待投递顺序

| 意图 | 权威边界 |
| --- | --- |
| 普通发送或独立工作 | 进入普通 FIFO，按已有前序完成、用户优先、暂停及领取规则开轮。 |
| Thread 引导 `start_or_steer_turn` | 收件时登记独立待采用顺序。活动执行有合法请求准备点时优先取有界引导前缀。可推进且无已领取执行时，可按引导顺序选择根输入。 |
| 显式停止、暂停、取消、恢复或审批 | 提交原控制操作，由控制 owner 核验目标及资格并结算。 |
| 自动后台结果、纯发布或信箱 | 由来源声明用途。只供原执行采用的结果受原关联约束。确有继续意图的结果可经统一准入，由原任务 owner 提供关联、继续授权和原用户优先条件。纯发布或信箱只接收其对应事实。 |

引导顺序是逻辑上的独立队列。归属仍是 Thread 的现有执行／rollout owner，复用原 canonical 正文、附件目录、持久操作身份和派发事务。通信和任务 owner 交付来源、授权、因果关系及操作身份。Gateway 接受完整目标地址并转发权限上下文，调度结果来自目标 Workspace。

活动 A、普通待发 B 与引导 C 并存时，C 可在 A 的下一个合法请求准备点采用，B 继续等待。A 已结算时，已领取的 B 保有执行槽，C 可在 B 的合法准备点采用。B 尚未领取时，显式用户引导可先开轮。协作和后台通过已有授权与用户优先规则取得开轮资格，默认不越过已等待的真人普通消息。若普通候选尚不能被选择，受用户优先约束的引导也等待。

用户提交草稿引导或点击队列的引导按钮后，消息接收入口只给当前执行发进程内唤醒。模型请求边界从持久队列复核待采用前缀。响应仍在等待或传输时，引导与[单项采用](../optimize-agent-tool-continuation/design.md#模型到工具与工具到模型)按原执行顺序裁决。只裁去未采用尾部，保留历史片段。已采用成员即使尚未启动也须结清，再携带配对和引导独立封存新请求。暂停时只接收引导，恢复后重新裁决。自动投递只等待合法准备点。

Thread 引导在首次消费事务才确定轮次归属。归档、删除或其它状态若关闭新输入准入，由 owner 明确拒绝并保留原输入。已接收的未采用引导遇自然结算时重新裁决合法边界。显式停止先于采用时沿原停止事务结算当前受影响的引导，保留未采用回执及可恢复输入。可继续的暂停保持已接收输入待处理，直到合法恢复或撤回。受原执行约束的结果继续核验来源因果。

### 2. 队列行只提交一次「引导」动作

Composer 状态栏的待发行使用现有按钮控件显示「引导」，随行提供原编辑和撤回入口。窄布局可显示带可访问名称和主题化提示的图标，鼠标、键盘和触屏复用同一动作。普通发送不显示投递策略下拉。草稿通过 Ctrl/Cmd+Enter 引导，输入工具栏不显示单独的「引导」按钮。默认 Enter 普通发送，Shift+Enter 换行。

行按钮发送原 Thread、消息身份、队列版本和本次动作身份。一次事务校验归属、资格和未领取状态，转移该输入的消费资格并发布权威回执。领取或撤回先提交则转移明确失败，其他队列项不改变。重叠调用沿原操作身份和版本裁决。原提交重试只读取最初受理事实，转移动作重试读取既有转移回执。没有通过撤回后重发、先查询活动或客户端猜测分支的窗口。

接收、等待、开轮、首次采用、未采用或撤回各显示自己的提交事实。首次采用与包含输入的成功封存同事务。接收后普通列表移除行，成功应用前可在 Composer 状态区观察待采用状态。冷历史和实时按原消息 ID、权威 Item 与归属合并。复用 Gateway realtime、各自版本与定点对账，遗漏事件时不根据普通队列缺项推断成功。

待发行的编辑仍通过原撤回回执把输入恢复到草稿，与转引导竞争同一份待发资格。撤回为了编辑先提交时，原附件保留承诺继续给编辑草稿使用；转引导先提交时，编辑不得取得这条已转移输入。待采用、未采用可恢复、已开轮和已采用的附件定点读取全部核对原 Thread 与消息身份。

### 3. 退役协议与持久记录

删除两条旧引导路径的注册、调用、派发和恢复。普通队列移除 `supplement` 候选、队首补充、策略编辑和默认策略。执行控制移除 `/executions/{execution_id}/steer`、execution 绑定输入、抢占唤醒、旧活动资格及独立待采用记录。另移除 `after_execution_interrupt` 及已在前置规范退役的 `interrupt_then_send` 接收链。旧名字不得作为现行别名、内部方法、可写 no-op 或降级分支。真正的停止、终态和未完成工具调用的收尾仍走原控制及消息流 owner。

本次设计时 `refs/backyard/releases/` 无登记记录。实施前复核最近两次经用户完整验收且发布的固定提交及候选 SHA。已支持来源的普通待发、已领取事实、历史及回执按原身份保留。预检查明两条旧引导的未采用输入、旧等待打断项以及启用的旧动作和授权，保护正文、附件、操作身份、顺序和实际副作用。原执行内采用、抢占授权与 Thread 开轮授权有各自范围。无授权映射或需要改变投递意图时，预检阻止升级，待原入口结清，或由原 owner 在明确授权后一次性转换。转换复用版本、锁内复核、备份和幂等事务，保留原件。

Insiders 1.0.11 与 1.0.12 按明确授权共用一条 v84→v85 转换。遇到原升级回执时，原 owner 在原锁内按冻结目标和恢复方向结算。活动库仍为 v84 时再写 v85 计划。浏览器只允许等价的旧普通发送沿原操作身份对账和重试，旧引导与等待打断项继续保留冻结输入和原回执。

允许保留旧表示的范围限于不可变封存及其只读诊断、已核实的结算证据、受支持版本的有序迁移及其测试数据、protobuf 保留编号和历史规范。现行历史投影从原归属和已提交采用关系得出。启动、旧调用重试、Fork／Replay 和实际观察禁止复活旧候选、重新封存旧输入或发起抢占。已封存未派发的请求按原先的实际派发事实、恢复合同与权限处理，查询或迁移不得补造副作用。

### 4. 从实际代码入口迁齐消费者

| 审查发现 | 实施落点 |
| --- | --- |
| 普通等待策略和显式「打断后发送」在代码中有两条不同路径。后一条虽已退出模型工具的选项，仍经 Federation、通信 envelope、`InterruptDependency` 和实际控制调用接收 | 普通领取移除等待打断的策略分支、仅服务该分支的初始空闲资格和等待原因。按前置 Thread 协作 OpenSpec 退役仍接受新操作的结构化打断后发送、工作台活动字段、联邦能力与路由。历史上已提交的显式打断及其后继按原操作、目标和已核实控制事实结算，普通停止、取消、终态以及已有打断提醒继续经过各自 owner。 [普通领取](../../../app/services/infrastructure/rollout_context/execution/queue.py) · [通信绑定](../../../app/services/orchestration/communication/service.py) · [联邦入口](../../../app/gateway/federation/rpc.py) |
| 默认协作 Steer 先预选 execution，普通待发可触发降级。Inbox worker 成功回执要求已有 Job 和 execution，活动读取也复用旧 steer blocker | 把 Thread 引导接收与执行绑定分开，使用原 inbox、通信操作和目标输入回执交接。接收后的无 Job 阶段可等待、观察和撤回；崩溃只按稳定 admission 查原提交。目标 owner 提供引导可用性及等待原因，移除旧 steer blocker 和活动快照字段。调用方按实际目标请求受理。 [Thread 接收入口](../../../app/services/orchestration/communication/service.py) · [收件绑定](../../../app/services/orchestration/communication/inbox_admission_worker.py) · [观察与等待](../../../app/services/orchestration/communication/observation_service.py) |
| `JobService` 在实时终态和启动恢复推进待发；领取至启动间有持久 claim。旧准备和封存分别读队首补充和旧精确引导候选 | 统一实时销账、启动恢复、暂停继续和请求准备的选取。复用原 claim 和执行槽，准备与 seal 读取相同的引导前缀。迁齐接收、撤回、首次封存、附件保活／回读、请求裁剪和删除后，物理下线旧候选和旧活动投影。各类输入保留 canonical 角色、显示级别和采用资格。 [调度推进](../../../app/services/business/job/service.py) · [Thread 引导受理与采用](../../../app/services/infrastructure/rollout_context/execution/composer_queue.py) |
| 精确输入 API 和单独的 `execution_steers` 接收记录经旧执行控制唤醒 | 移除旧输入路由及独立候选。显式用户引导从统一队列提交后唤醒原模型调用，由消息流按调用身份局部收尾。 [消息入口](../../../app/services/orchestration/session_messages.py) · [模型调用](../../../app/agents/model_call_execution.py) |
| Provider 前缀预检用 `has_execution_steer()` 查当前和前驱执行，按旧表决定是否重新核验上下文 | 使用实际前缀及选集证据判断原封存工具边界能否继承。追加合法尾部继续复用可证明未变的前缀；前缀成员变更、被排除的历史输出及工具边界失效仍按原 owner 重验。移除仅依赖旧执行表的判定。 [Provider 预检](../../../app/services/infrastructure/rollout_context/checkpoint/owner/context_dispatch.py#L554) |
| 委派结果、MCP 完成和终端完成共用后台结果 receipt；封存依赖来源执行、有效团队资格、目录成员及 CSM 来源版本 | 继续在原来源的发布、恢复及 seal 边界核对这些条件。有效后台输入的暂不可采用由原结果规则结算或等待，不能让无关正文混进用户引导。普通用户引导仍按自身有序前缀处理。后台 recover 先读取冻结 receipt 再决定是否提交，已确认采用的结果不经 fallback 产生另一次执行。 [后台派发](../../../app/services/orchestration/runtime_source_dispatcher.py) · [委派恢复](../../../app/services/orchestration/delegated_result_delivery.py) |
| Composer 行、队列摘要和草稿恢复将 `queueDispatchPolicy` 或 `disposition === "queued"` 当作身份条件；原附件读回也只识别普通待发行、已封存补充和精确 steer | API 和 realtime 给出普通行、引导待采用及实际回执的权威身份，状态栏、输入历史和 Transcript 消费该结果。保留确定或未知的提交、队列转移、撤回后编辑与草稿回收；只在已提交的状态转换上移除行或回收附件。 [队列派生](../../../src/clients/web/src/state/threadStatus.ts) · [输入历史交接](../../../src/clients/web/src/components/composer/Composer.tsx) · [附件读取](../../../app/services/infrastructure/rollout_context/checkpoint/owner/runtime_execution.py) |
| 旧字段跨 Workspace rollout、RuntimeWakeup、Session Control inbox／outbox 以及 Gateway／浏览器偏好；部分预像包含旧策略，协议源同时覆盖两个 protobuf 面及实时 DTO | 各原 owner 迁移自己的数据与版本，历史已知操作先查冻结版本和回执，再决定是否以新合同首次接收。迁齐 Gateway UI setting、浏览器 IndexedDB 偏好、同步类型、旧值读路径、OpenAPI、protobuf 发号保留及生成物。只退役队列默认策略，忙时 Enter 偏好仍按「普通／引导」工作。 [通信预像](../../../app/services/business/communication/admission.py) · [Gateway 偏好](../../../app/schemas/gateway/ui_settings.py) · [浏览器迁移](../../../src/clients/web/src/state/uiSettings/migrations/v2_indexeddb_to_v3_indexeddb.ts) |

## Risks / Trade-offs

- 引导可能落在新轮，最终位置由后端回执展示。要求原执行继续存在的后台结果由其来源业务规则校验。
- 队列转引导会与领取和撤回竞争，提交顺序决定唯一结果。双端验收要覆盖响应丢失、断线和重启。
- 选候选沿现有索引读取有界待采用前缀，普通入队、转移和引导提交采用完整业务响应计时。前端测量至动作可操作及权威回执展示。记录模型与工具等待并执行既有交互预算，避免扫描队尾或历史。

### 规格叠加顺序

先合并前置有效条款，再应用本变更。前置已进入主规格时直接从主规格核对，无需再次叠加。

| 领域 | 本变更覆盖的前置合同 |
| --- | --- |
| 输入、执行、消息流及历史 | `add-execution-steering-boundaries`、`unify-thread-task-turns`、`unify-composer-queue-steering`、`converge-thread-runtime-inputs` |
| 协作、队伍、联邦及后台结果 | `deliver-background-results-at-model-boundaries`、`unify-thread-collaboration`、`control-session-team-tasks`、`decouple-team-and-unify-thread-messaging` |
| Goal、Composer 状态栏和预测 | `align-goal-context-and-execution`、`unify-composer-status-bar`、`configure-agent-derived-tasks` |

现行入口见 [Thread 引导](../../specs/execution-steering/spec.md)、[普通待发](../../specs/session-fifo-message-delivery/spec.md)、[消息流](../../specs/turn-message-stream/spec.md)、[Rollout 历史](../../specs/rollout-checkpoint-storage/spec.md) 和 [Turn 历史读取](../../specs/session-turn-history/spec.md)。归并前置变更时复用这些条款，避免重新引入 execution 绑定引导、旧策略下拉和旧协作回退。状态栏承载动作和回执，归档／删除门由原生命周期 owner 覆盖 Thread 引导和普通发送。预测及历史按实际采用的角色与 Item 归属读取。

| 仍保留的标识 | 保留依据 |
| --- | --- |
| `start_or_steer_turn`、队列行 `/steer`、`pending_steering` | 现行提交动作、转移动作和待采用回执。调用方只提交 Thread 与原操作或输入身份。 |
| `expected_execution_id` | 现行精确执行控制、恢复核验和团队控制仍需要它。Thread 引导、用户打断和暂停提交目标 Thread，由后端受理时决定作用范围。 |
| `execution_steers`、旧队列策略及通信结算值 | 原已结算回执、幂等冲突识别、附件引用、Fork 与封存历史核验，以及有来源约束的迁移。解码旧值不授予派发资格。 |
| `model.failed` 与 `completion_reason=steer`、历史 `steer` 与 `supplement_item_id` | 持久消息流和历史 DTO 的稳定字段。进程内的引导收尾单独命名，模型请求局部结束时保留历史输出和原编码。 |
