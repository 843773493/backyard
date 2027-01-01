# 目录用途

存放会话视图状态、Turn 时间线读取、会话目标控制器、会话动作聚合、会话资源装载与浏览，以及会话运行／生命周期动作、消息流订阅和后台会话活动对账的可复用编排。

本目录与同级会话子包的分工边界：

- `hooks/sessionEventStream/` 编排 Trace 实时订阅、游标失效恢复与批次更新，工作区后台活动复用其中的领域游标恢复策略。Turn 消息由本目录的 `useSessionMessageStream` 管理。连接与传输重试统一归[实时订阅入口](../../api/stream/realtime.ts)。
- `hooks/sessionTurnHistory/`：Turn 历史分页与详情加载，本目录只读取其结果、不实现分页。
- `hooks/sessionTraceHistory/`：Trace 历史分页，与 Turn 历史相互独立。
- `hooks/sessionResourceExplorer/`：会话资源树同步与生成器资源的纯逻辑，本目录的 useSessionResourceExplorer 只负责编排调用它。
- `hooks/session/`：会话级视图状态（滚动位置、工具详情展开、follow latest）、当前 Turn 时间线读取、会话 Goal 控制器、会话动作聚合、会话运行与生命周期动作、消息流订阅、后台活动对账、会话资源装载与浏览、会话信息剪贴板、子会话加载；不管理事件流连接实现，也不实现历史分页。

# 可修改内容

- `useInlineThreadConversation.ts` 持有侧栏选中 Thread、冻结的报告目标和独立草稿。历史读取交给 `hooks/sessionTurnHistory/useInlineTurnHistory.ts`，消息提交与回执采用精确 Thread 的既有入口。

- 会话历史快照与实时更新；编辑器阅读位置和折叠由 Workbench 原生 view state 保存。
- 当前 Turn 时间线与终态 Turn 加载入口。
- 会话 Goal 控制器只把 `hooks/persistentTasks/useTaskGoal` 的后端镜像投影至 AppState；读写、版本处理与恢复共用该 hook，不另建 Goal 轮询或 Trace 同步源。
- 执行队列快照确认归 `useSessionExecutionSnapshot`，在初始化、重新订阅和可见性恢复时读取，与 Goal 生命周期解耦。
- 会话生命周期动作与运行动作的聚合编排。
- 会话消息流订阅与后台会话活动对账。主视图和内嵌历史共用 `observeTranscript`，执行控制和队列共用 `observeThreadExecution`。同一目标的不同连接分别观察。停止时由原订阅发出 `ObservationFailure` 和可用的恢复动作，编辑器通过 `threadSyncReporter` 按来源更新。业务读取只结清本来源的问题。测试首帧前失败、两视图同时重试并关闭一端、撤权，以及错过终态后历史交接。
- 一页最多观察 16 个不同的 Thread，分屏和内联视图先复用同一观察。按每份投影 2 MiB 和乱序帧 256 KiB 估算，活动观察合计至多 36 MiB，不含已交接历史、传输和 DOM。超额增量撤销续点，重取的快照仍超限就报告该范围的错误，不循环重试。
- 主、子 Thread 与团队目录由 `useSessionDirectory.ts` 按实际路由、Session 和查询共享可见观察与有界闲置快照。目录事件先于快照，按同代连续水位补读。`useChildThreadLoader.ts` 首次打开先展示普通目录首屏，沿续点读完才按首屏水位核实期间变更并保留快照。过期续点重新核实，刷新中保留旧列表与选择。单条报告、团队成员精确查询和归档页保持独立。
- 会话资源列表的装载、刷新和失效。
- 会话资源浏览器的自动同步与资源树选择，以及会话信息剪贴板。
- 与上述逻辑直接相关的纯函数测试。

# 不可修改内容

- 不实现事件流连接、重连计时器或 Turn 历史分页。
- 不定义后端协议类型的权威来源，不实现 UI JSX 组件。
- 不吞掉后端错误；错误必须写入状态或继续抛出。
- 浏览器视图与 Thread 历史缓存通过显式 onError 交给宿主展示，不用普通状态文本推断错误；停止失败与校准失败并存时，拒绝的异常也保留两条原因。
- 不伪造会话业务状态，成功状态只来自后端返回值。

# 规范

- outbox 只给已交付可见出口的终态／本地持久化异常附加 `ReportedError` 回执，保留原错误原因；未报告的身份、HTTP 或 revision 故障继续正常抛出。

- 会话视图状态与 Goal 请求优先复用 `state/` 下的纯函数和既有会话子包结果。
- 依赖精确 Thread 状态的动作统一消费 `useThreadActionAvailability` 的结果。展示只消费可用性及原因；原动作在发出请求前读最新同作用域结果，异步准备后仍须核对。传输层不决定业务准入，其它领域沿用这一分工，不导入 Thread 规则。
- 会话资源首次订阅和提交后刷新由 `useSessionResourceObservation` 统一调度，复用同文件的资源 loader；宿主传入明确 owner 和可见性，不重复维护轮询实现。切换 owner 或隐藏视图时释放自身订阅；同一资源的其它观察者继续接收，不触发业务停止。
- 导入其他 hook 或共享模块时使用显式相对路径，禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 目录对账由共享工作区事件流 的提交通知触发，首次连接及重连先读快照，不再空闲定时查询；尚未受理或结果未知的本地操作保留同 ID 的短时查询与重试，受理后停止。目录刷新失去发布权使用共享 `CatalogReadSupersededError`；保留原事件水位并在重连后重新对账，不将其显示为业务失败。真实 HTTP、版本或混合批次故障仍须报错，不按文案判断取消。
- 跨分支读取遇到目录推进时，只有较新的权威 export 确认全部已读版本后，才在原重试上限内整批重读；精确 children 请求的非根父节点 404 还须由该完整节点集证明全部父节点已撤销。不发布混合页、不提前 prune；确认期间失去发布权不得重新抢占分支。导出落后或未推进、仍存在父节点的 404、其它 HTTP 失败或持续无法取得一致版本仍须报错。
- 修改本目录后需要运行前端静态检查和 `bun run build`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
