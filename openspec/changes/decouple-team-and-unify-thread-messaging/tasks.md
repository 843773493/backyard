## 1. 通用 Thread 创建与寻址

- [x] 1.1 核对前置 OpenSpec 的实际生效条款、已验收发布及旧工具／API／队列／数据的生产消费者。确定各项归属、退役范围、受支持的升级输入和目标提交。
  - 审计基于 `4fc81fc4b` 及现有工作区。会话目录和创建 intent 由 Thread 创建 owner 管理，入站账本和回执由原通信 owner 管理，实际队列和 Steer 仍归执行 owner，团队工单、资格与状态留在团队 owner。旧发送的消费者包括工具目录与策略、checkpoint 恢复、委派和反向回复义务、Gateway 主 Thread 寻址及 outbox；上下文读取仍有独立的 Session 资源入口。信箱的 Agent 过滤分布在存储索引、消费和 MCP 恢复，须一并迁齐。未查到已验收发布引用，当前边界是根源码候选，未登记可自动迁移的旧发布输入；目标发布提交随最终交付冻结。
- [x] 1.2 迁齐主 Thread、子 Thread 的创建权限、Session 内目录、精确 URI 和普通委派记录。创建事务保留 fork、seed、初始 intent 与原发起地址，拆除成员登记参数和团队前置修订。保证普通 fork 的空闲语义及 `task` 自动回报。
  - 委派 Fork 正式矩阵通过 7 个用例（`run-1e798f973132`），覆盖子 Thread 再委派、原发起者历史与回报归属。工作区真实联调核对普通 `task` 首轮受理后、标记 bound 前硬退出，恢复继续原 Job，并以原委派身份自动回报（`team-split-real-r5.log`，3 通过）。普通 Thread 发布独立于团队登记，成员启动由团队原派发回执恢复。真实 Gateway、Workspace 和 Provider 验证成员启动不唤醒协调者，退队再加入后旧通知不会改投（`team-split-real-r10.log`，2 通过）。控制库、Thread 创建、派发和旧协议入口定向复验 326 项单测与 70 项集成通过（`team-split-unit-r8.log`、`team-fanout-r8.log`）。
- [x] 1.3 用统一目标解析迁移发送、查看、等待、撤回和回执读取，更新 Gateway 路由、连接准入和 Thread 归属校验。发送目标二选一使用 `target_thread_id` 或 `target_thread_uri`；创建／委派回执返回真实 Thread 地址，同 Session 裸 ID 走权威目录。
  - 真实 Gateway／Workspace 测试使用子 Thread 发出消息，随后仅凭通信 ID 等待、读取回执及尝试撤回，核对收件和持久观察仍属于原目标。该场景及等待工具合同共 9 通过（`thread-wait-original-target.log`）。跨 Gateway 的授权和原目标对账见 4.2，创建精确 URI 及其恢复见 `thread-delegation-uri-recovery-matrix-r2.log`（6 通过）。

## 2. 通信与实际采用

- [x] 2.1 在已有通信和执行准入中完成默认 `steer`、`queue` 和 `mailbox`。保留队列默认策略、合法显式策略、用户优先、暂停、取消及闭合工具批次规则。以同一权威收件和消费事实迁齐通信回执、等待、撤回及幂等。
  - 真实 Gateway 与受控 Provider 验证闭合工具批次后采用、封存前后撤回、普通用户队首优先、硬重启接管、信箱重放及实际消费。暂停时默认补充按原队列受理，指定已暂停执行的补充返回冲突。恢复后原执行与排队通信分别完成，按原身份重试返回相同回执。证据见 `communication-modes-real-gateway.log`、`communication-inbox-gateway-r2.log`、`communication-inbox-restart-queue.log` 和 `communication-default-steer-paused.log`。工具策略与定点收件领取的 21 个单测通过（`communication-delivery-policy.log`）。
- [x] 2.2 发布 `send_message_to_thread` 与 `wait_for_thread`，同步活动／撤回工具、Agent 说明、显式回报和精确反向回复义务、Workbench 入口、公开协议与 SDK。委派 owner 互斥结算显式最终结果和自动回报。沿后台交付规范迁齐团队结果及实际采用展示。核对已封存或尚有待结算回执的旧操作，迁移所有消费者后移除旧专用发送和等待入口。
  - 团队模型发送沿 `send_message_to_thread` 的显式 `team_id` 作用域复用原 outbox、inbox 和准入。工具目录、注册及 checkpoint 恢复已移除旧模型发送工具。成员可排队或直接投信箱，协调者才可团队 Steer。定向单测 67 通过（`unified-team-tool-unit.log`），真实 Gateway 复验已受理旧打断仍在原截止点结算（`unified-team-control-r3.log`，1 通过）。
  - 同一委派的显式最终报告和自动回报共用通信准入锁，重放读取原回执。真实模型与 Workspace 批次 3 通过（`team-delegated-report-arbitration-r2.log`，171.82 秒），覆盖两种先后顺序和硬重启恢复。真实 Gateway 复现显式 Steer 接收后、绑定前原目标执行已结束，收件结算为 `steer-target-expired`，原委派终态仅经一次自动回报进入 Provider 请求（`delegated-result-adoption-r2.log`，1 通过，45.60 秒）。已绑定后未采用与撤回继续消费各自的原持久回执。
  - 团队通信按 `communication_id` 冷读原回执或撤回时，可省略重复的成员 Thread ID。真实 Workspace 与受控 Provider 用例验证精确子 Thread 寻址、撤回开始后成员资格变化时拒绝原操作、重新授权的撤回与已封存 Steer 的结算。修复前在回执读取报缺少成员，修复后 1 通过（`team-receipt/artifacts/after.log`，60.89 秒，Workspace HTTP 经 ASGI）。
  - 真实 Workbench 成员消息场景验证指定既有 Thread、按实际采用展示补充、执行结论只进入协调者实际 Provider 请求一次，以及通过任务菜单取消原执行。产物为 `run-e10d999995cd` 下的 `basic-chat-tool-loop-result.json.scenario-team_member_message.json`。同一批的后续团队激活场景失败，独立跟踪于 4.3。复核产品文案、运行时工具、公开协议及生成 SDK，旧专用工具名称均已退出。
- [x] 2.3 将协作、后台时间消息、MCP 结果和扩展写入统一接入 `(session_id, thread_id)` 信箱。迁齐写入、索引、游标、收集工具、消费回执和恢复，移除 Agent 分区及查询分支。MCP 自动续跑沿原执行准入核对 Agent 与权限。
  - 后台信箱、时间任务、MCP 及崩溃恢复定向集成 19 通过（`thread-mailbox.log`）。真实 Gateway 与 Workspace 重启矩阵 7 通过（`run-b63105614ac0`），同一 Session 的两个 Thread 都切到 `coder` 后，仅原收件 Thread 的实际模型请求含时间任务与 MCP 邮箱结果，旧 MCP 继续意图返回 `agent_changed`。协作信箱真实联调 `run-852d528c9579` 通过，覆盖空闲收件、入站回执重放、撤回、重启及首次实际收集提交后发送端结束等待。

## 3. Workspace 内置异步贡献

- [x] 3.1 在 Workspace Backend 启动装配入口按启用状态显式创建内置团队贡献，直接注入原业务 owner 的公开能力并接入现有异步生命周期。由团队模块持有成员、计划关联、工作项、工具和资源区视图，经各业务 owner 的公开操作创建、派发和控制 Thread，并消费状态、终态事件。普通 Thread、任务和 CSM 保持通用入口，Gateway 复用既有代理路由。
  - Workspace 启动读取 `settings.workspace.runtime.team.enabled`，沿原重启候选配置策略生效。真实 Gateway 批次核对停用时团队目录为空、写入明确拒绝、普通工具仍可发现且普通 Thread 可发送、等待和读取。已保存 `team_state` 激活边界也可继续发真实模型请求（`team-disabled-workspace-r3.log`，1 通过，前一批 `team-disabled-workspace-r2.log` 另含子 Thread 精确发送和回报，共 2 通过）。配置与策略批次 5 通过（`team-disabled-config-r3.log`）。
- [x] 3.2 团队贡献按明确登记的团队和资格发布或撤回 CSM 来源，来源按贡献、模式、团队、目标 Thread 和 facet 隔离。结论通知只带原任务和版本引用；撤回在下一次合法封存生效。工具沿现有稳定目录身份注册和授权，移除工具名集合、可发现性触发的团队指引、默认团队订阅、检查点中的团队字段专用分支及重复状态查询。
  - 普通 Thread 的系统前缀不再随团队工具可发现性改变。实际 Runner 在允许、禁用和恢复团队工具权限后重放旧请求，核对封存原字节及 CSM 的 MCP 指引变更（`run-561c2303c0e2`）。团队工作流指引由成员资格来源进入模型请求，Turn 与 ModelCall 两个激活边界均已验证。
  - Workspace 停用后，已采用的团队来源仍通过同一 CSM 链路撤回，未采用过的 Thread 不登记新的团队来源。实际资源冻结、SQLite 与请求封存集成 3 通过，验证原封存前缀保持字节相同、下一次合法请求带两项空来源修订（`team-disabled-frozen-source-r2.log`）。资源登记和激活单测 99 通过（`team-disabled-registry.log`）。
  - 团队工具由 Workspace 装配显式注册，运行时和管理目录共用该贡献的工具 ID 与组声明。配置校验继续识别停用贡献的稳定身份。启用后的实际工具执行、撤权、配置切换和封存重放共 3 通过（`team-contribution-real-r1.log`）；停用贡献时的真实 Gateway 普通通信和目录验证 1 通过（`team-contribution-disabled-r1.log`）。团队结论的真实模型请求保留权威正文，通用 checkpoint 不再保存团队专用 annotation（`team-checkpoint-annotation-r2.log`，1 通过）。
  - CSM 按团队、目标 Thread 和 facet 分别登记，同名团队的独立修改只产生该团队的任务修订。Workspace 团队 owner 直接发布已登记来源，普通 Thread 启动无需订阅。已采用来源按当前资格及冻结账本版本撤回。真实模型请求覆盖已有普通 Thread 加入、两项来源采用、工具批次内退队以及退队后立即重新加入，验证旧资格正文被撤回、新资格按下一 Turn 采用，原封存字节保持一致。另复验并发工具批次、贡献停用、分队隔离及冷恢复，共 44 通过（`run-54f10ea7566a`，`team-qualification-real-provider.log`）。
- [x] 3.3 迁齐团队贡献的异步初始化、退队、停用、故障恢复和 Workspace 停止。团队工作就绪后才准入，领取时条件不可用按原回执结算并继续处理普通输入。Thread owner 结算目标准入及已受理资源；团队模块异步消费公开的归档及删除事实并结算原工作项。移除普通 Thread 启动、停止和删除对团队就绪或确认的依赖。
  - Workspace 就绪与团队初始化解耦。真实 Workspace lifespan 在团队恢复被阻塞时完成普通 Thread 的模型派发，团队操作明确拒绝。注入恢复失败后再完成普通派发，并核对关闭顺序及 worker 释放。团队扇出、恢复和上述 lifespan 批次 42 通过（`team-startup-r2.log`）。
  - 子 Thread 删除沿目录提交和原资源收尾推进。团队持锁、worker 停止或内存通知丢失时，删除仍完成；贡献恢复后按原回执撤回成员、结清原任务，保留兄弟 Thread 和任务。实际 Workspace HTTP、团队扇出及控制库批次 263 通过（`team-delete-async-r2.log`）。
  - 子 Thread 与整 Session 的归档均可在团队持锁时提交。立即恢复或等待团队结算后再恢复，原派发均按冻结的归档边界结算，成员和其它收件人仍可用，普通消息进入真实模型请求。真实 Workspace HTTP、队列控制与冷恢复批次 17 通过（`team-session-archive-r2.log`）。整 Session 持续阻塞团队投递时也可完成删除，原投递租约随目录提交的删除事实结清，批次 39 通过（`team-session-delete-r2.log`）。完整 Gateway／Workbench 联调仍待完成。
  - 冻结的结论通知在协调者领取时重新核对原任务和成员资格。真实模型联调覆盖成员退队再加入，原通知明确取消，后续普通任务继续，已提交结论仍从看板来源读取（`team-result-claim-r4.log`）。
- [x] 3.4 依据 1.1 的发布证据迁移实际受支持的团队记录、工具权限、已接受通信和信箱数据；核验稳定身份、消息顺序、已冻结消费范围、回执、历史、已封存正文及备份恢复。更新受影响的既有架构说明，移除被替换的生产路径。
  - 发布登记仍为空。本次控制库使用 v32，未增加 v30／v31 的自动转换。运行时拒绝这两个版本且保持原数据库及旁文件字节；已有固定来源的显式维护仍按原合同执行（`team-control-version-r3.log`，3 通过）。旧团队事件、看板字段及不匹配的归属由真实团队工具明确拒绝，读取未改写原记录；既有显式转换保留冻结团队来源，真实模型请求验证工具策略更新、普通会话及旧封存正文（`team-store-format-acceptance-r4.log`，5 通过）。统一信箱的原顺序、消费和硬重启回执见 2.3。
- [x] 3.5 核对通用通信、任务准入、派发恢复及历史投影的团队字段消费者。团队资格及其原提交条件归团队 owner，工作项通过原派发回执关联精确 Thread 与执行。通用调用方改用权威结果和通用引用，移除按团队名称、ID 前缀、消息类型或私有账本作业务判定的支路。会话上下文标记按来源投影显示，验证独立 Thread 通信保持通用标签。
  - 普通子 Thread 列表只从目录、初始 intent 和执行报告投影，移除了团队角色与团队成员状态字段，团队面板继续消费团队目录。后端读模型、HTTP 和协议一致性 23 通过，其中读模型用例显式拒绝读取团队账本。前端 API 与组件 29 通过。
  - Thread 名称搜索和分支标题补全统一消费目录标题。控制库用例拒绝读取团队成员表，仍可按真实标题查找，整批 205 通过（`team-catalog-name-unit.log`）。修复工作区正文读取使用错误期限字段导致的 500，并统一两个搜索入口的游标错误详情。真实 Gateway 重启联调与传输单测共 47 通过（`team-catalog-search-deadline-r3.log`，`run-a8e4a489a5fe`），覆盖名称续页、消息与工具结果正文、拒绝失效游标及按分支重查。
  - 普通 Thread 活动查询按原通信作用域读收件，不查询团队待交付项。显式团队活动与回执按精确团队和已授权成员过滤。真实 Gateway／Workspace 集成 2 通过（`team-scoped-thread-activity.log`）。
  - 团队活动由团队规则在同一读快照给出成员资格、任务绑定及有界待派发摘要。普通活动仍不读团队账本，按通信 ID 查原回执时也不读取派发列表。定向集成 3 通过（`team-authorized-activity-snapshot.log`），包括受控 Provider 调用团队活动工具、原登记变更后的撤回裁决及普通活动响应。
  - 原队列只持通用派发条件引用，由团队 owner 校验原工作项和资格。贡献已停止时，队首工作沿原回执明确取消，首个任务根只保留在历史，后续用户输入的实际模型请求不含旧派发正文。真实 Workspace 批次 4 通过（`team-claim-eligibility-r4.log`）。
  - 成员退队并重新加入后，已领取的旧登记通信按原资格明确结算为 `team-membership-changed`，新登记的通信才进入目标实际模型请求（`team-member-admission-current.log`）。
  - 会话上下文标记直接消费来源 `team_state`。独立 Thread 的 `session_message` 仍显示通用标题。组件测试 6 通过，真实工作台类型检查与 Web 构建通过。Chromium 经原 Gateway 打开来源面板并检查明暗主题（`run-e537e0c494dd`）。
  - 纯加入和退出保留既有任务 facet 版本。Thread 删除使团队 owner 结清原工作项时，任务正文与版本一同更新，保留兄弟 Thread 的原任务。Workspace HTTP 删除和团队来源投影在实时通知与通知丢失后重启两种路径通过，整批共 40 通过（`team-delete-task-version.log`）。

## 4. 验收

- [x] 4.1 复用真实 Gateway 和 Workspace 联调，在团队贡献停用时跑完主 Thread 创建子 Thread、子 Thread 再委派、精确双向发送、回复实际发送的子 Thread、显式与自动回报去重和归档／删除。核对会话导航、Thread 历史和已派发模型请求。覆盖默认 Steer 在工具批次后采用、前序执行终态和被动打断策略、用户优先、暂停、显式执行失效及自发拒绝。验证更换 Agent 并重启后，目标 Thread 仍可读取协作消息、后台时间消息和获授权的 MCP 结果，同 Session 的其他 Thread 保持隔离，MCP 的旧续跑不会交给新 Agent。覆盖撤回竞争、终态等待、纯收件不唤醒及重试不重复。
  - 以 rollout v44 新建的隔离工作区复跑普通委派重启矩阵。来源捕获后、初始准入后及绑定后硬退出三种情况均复用原创建记录与 Job，保持团队成员关系为空（`run-b6bc2166fdae`，3 通过，267.31 秒）。
  - 团队停用时，通过真实 Gateway 创建子 Thread，由该 Thread 发起并等待实际采用，硬重启后用原通信 ID 反向回复到准确子 Thread。界面公开入口归档、删除原 Session，独立收件目标仍可读取（`team-disabled-child.K4V3mO.log`，1 通过，199.11 秒）。
  - 团队停用时二级委派真实联调 1 通过（`run-49e95b45e719`，117.62 秒）。保留硬重启后精确回复、归档与删除回执和实际 Provider 输入。
  - 工具批次后采用、封存前后撤回、被动等待／打断、用户输入优先、暂停、失效执行、原回执重放、只收件不唤醒及来源执行自发拒绝，同一真实 Gateway 批次 4 通过（`team-steer-and-mailbox.1soIaN.log`，222.41 秒）。自发 Steer 通过实际模型工具调用触发，返回明确错误，原通信账本没有新增该操作。更换 Agent 后的时间任务、协作及 MCP 来源沿 2.3 的冷恢复矩阵复验。
- [x] 4.2 验证跨 Gateway 的精确 child 寻址、权限不足和响应丢失后的原操作对账。以已授权目标、无权限子 Thread 和仅支持旧协议的目标验证没有默默改投和重复副作用。
  - 两个真实联邦集成用例通过。精确子 Thread 的发送、活动、撤回和已接受操作的回执对账保持原目标，撤权后恢复仍使用原 admission，旧协议显式拒绝且未写入目标收件箱。运行 `run-843265f63c76` 保留原请求 ID 和收件回执，退出码为 0。
- [x] 4.3 用实际 Workspace Backend 和 Workbench 完成团队创建、加入已有 Thread、任务派发、结论交付、取消、退队和停用。核对启用时团队由启动入口同进程装配，未启用时没有团队后台任务、订阅、工具和来源。贡献初始化受阻或恢复故障时普通 Thread 仍可打开、运行及删除。验证停用或恢复失败后的队首团队工作可明确结算，后续普通输入可领取，关闭等待已受理资源释放。核对同名团队或任务按原回执独立结算，显示名称变化后工具授权、来源身份及原执行关联稳定，新增内置模式沿同一通用接口接入。覆盖同模式多团队来源隔离、同 Turn 撤回、已封存字节和重启后的原工作项结算。
  - 真实 Chromium 经 Workbench、Gateway 和 Workspace 创建团队、将已有子 Thread 加入团队、从工具批次后采用补充消息、派发任务、交付结论、取消另一个任务并退出团队。退出后仍可从 Thread 目录打开原对话，历史和已封存输入保持一致。明暗主题及窄侧栏同批通过（`run-5a1a16671f73`，1 通过，199.14 秒）。
  - 团队后台协程结束后，原发布来源与准入状态同步撤回。停止、协程取消、冷恢复失败及恢复开始前取消四种情况下，真实 Gateway 拒绝新团队操作、结清原队首任务，原 Thread 的普通输入继续进入实际模型请求（`team-start-cancel.ITf42N.log`，4 通过，120.70 秒）。
  - 按产品决定，第二种调度模式仅由测试贡献实现。真实 Gateway、Workspace 和 Provider HTTP 验证协调者派发与测试成员主动领取共用现有任务入口，测试结论单独交付，停用后拒绝继续领取，并在下一次封存以空修订替换原评审来源。协调者继续派发，普通 Thread 不采用团队来源。同批验证已有 Thread 退队及同工具批次内退队后再加入，原封存字节保持不变（`team-mode-withdrawal.PDi1Mw.log`，3 通过，109.41 秒）。
- [x] 4.4 复用现有装具记录本地暖发送及活动读取从请求开始到完整响应、普通会话打开到对应 Composer 可用的样本。沿用原预算，记录数据规模、样本、p95／max、request ID 与未验证范围，确认无额外团队 RPC、重复准备或全量读。完成最小充分实现复审及 OpenSpec 严格校验。
  - 团队状态栏摘要按调用 Thread 的成员资格在 SQLite 先筛选团队，再投影对应任务。隔离回归核对成员仍能读取自己的团队，协调者读取两个团队时仍会暴露其授权范围内的损坏数据（`team-summary-membership-scope.log`，2 通过）。
  - 真实 Gateway 活动摘要包含当前执行、待发输入及已登记定时任务。在 12 个历史 Turn、37 个 canonical Item、401767 字节历史下，复测 20 次暖读 p95 54.17 ms、最大 54.67 ms。14 Turn 后 20 次暖收件箱发送 p95 39.35 ms、最大 39.39 ms，首次 73.60 ms。原始样本及请求 ID 见 `run-4e36ab525052` 的 `historical-thread-activity-budget.json` 和 `historical-thread-mailbox-send-budget.json`。
  - 真实 Chromium 反复打开普通会话，20 次到目标 Composer 可输入的 p95 400.36 ms、最大 401.20 ms。该批已有客户端缓存，目标 Thread 未发出补读请求，逐项请求 ID 列表为空。原始样本见 `run-e537e0c494dd` 的 `browser-result.json`。
  - `run-5c010e81627e` 中同一真实 Gateway 活动和发送用例通过。20 次暖活动读取 p95 45.08 ms、最大 46.72 ms。20 次暖发送 p95 41.71 ms、最大 48.71 ms。活动沿原队列、持久任务和后台唤醒的有界摘要读取，团队工作仅在显式指定团队时查询。两个 `historical-thread-*-budget.json` 均保存原始样本和请求 ID。
  - 复审普通活动沿单次目标操作读取精确 Thread 的有界摘要，显式团队查询沿原作用域读取团队事实。普通发送与冷读复用同一精确目标及收件账本，未增加团队请求和独立任务准备。采样为本机暖场景，未测远端延迟及前端冷启动。变更通过严格校验。
