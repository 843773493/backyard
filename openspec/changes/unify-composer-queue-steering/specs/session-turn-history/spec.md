## MODIFIED Requirements

### Requirement: 基础 Web tool-loop E2E 必须验收完整 Session 协作场景

本轮必做范围采用当前非协作 checklist；团队／成员／委派与跨 Session send/read/wait、三 Gateway 协作专项仍是延期设计参考，不要求含这些场景的完整 default 作为发布或归档门。已有协作行为不因本次同步改变。

仓库 SHALL 在已有 `tests/integration/clients/web/conversation_lifecycle/test_conversation_lifecycle.py` 内保留基础两轮聊天/工具循环验收，并在同一 pytest 模块内增加多 Session main thread、Session内durable child、resident runtime回收、跨workspace/server send/read/wait、Session内team状态及右侧侧边栏child对话的分离用例。该模块是这一组跨change业务场景的唯一Web Integration owner；可拆成多个test function并调用共享Python/Node helper，但pytest collection、场景fixture和PASS/FAIL gate必须位于该模块，不得把唯一断言放进未被pytest收集的脚本，也不得在其它E2E中另造一套不同语义的验收流程。进程内`LifetimeScope`的释放合同、共享watch及外部资源lease由`add-context-injection-lifecycle`唯一拥有；本change只验证thread residency owner调用该合同后的可观察结果，不建立第二套dispose/ResourceManager。

验收 MUST 同时使用用户可见DOM、Gateway/workspace网络回执、thread-qualified history/SSE cursor、权威item/time/order投影和只读runtime/trace证据；只检查DOM存在、健康端点或数据库行都不足以通过。基础两轮使用固定golden；每个新增可见Turn也 MUST 从权威history projection取得预期item identity/order、`item_count`与`elapsed_ms`，并与live DOM及刷新后的DOM精确一致：同正文不同identity保留，同identity只出现一次，无可展开item时count为0且标题不得显示首条思考。测试 MUST 使用 `out/tests/integration/clients/web/conversation_lifecycle/test_conversation_lifecycle/workspace/` 作为隔离根，将多个workspace分别放入`hub/`、`spoke-b/`、`spoke-c/`等确定性子目录并分配隔离端口，产物放同级`artifacts/`。A/B/C Gateway必须作为三个独立进程，分别使用同名输出根`runtime/gateways/{hub-a,spoke-b,spoke-c}/backyard-home/`作为`BACKYARD_HOME`，只在这些目录内建立稳定identity、测试peer credential与policy snapshot；A通过真实loopback SSH转发等价fixture建立到B/C的全双工WebSocket channel，跨spoke场景必须经过`B → A → C`及`C → A → B`响应路径，不得读取或写入用户正常`${BACKYARD_HOME}`/`~/.backyard`，也不得以resolver stub、直接请求远端workspace或B/C直连冒充。pytest拥有的外置`E2ETestControlHarness` MUST 分别提供`residency_clock`、`wait_deadline_clock`，以及按operation/phase寻址的`CommunicationAdmissionBarrier`、`SessionLifecyclePhaseBarrier`和`CopyCaptureBarrier`；后两者至少覆盖deletion journal/fence/final rename、source revision freeze、attachment claim、captured marker、owner_reserved、target publication及attachment finalization。测试backend只通过fixture composition的内部port连接；生产composition只绑定真实时钟与立即返回的no-op phase observer/barrier，不得注册test client、HTTP路由、模型工具或热开关。barrier只暂停并上报phase，不修改业务状态/identity/时间/结果；pytest收到ack后从进程外终止/重启进程，backend不得由test hook自杀。harness socket/log只写同名输出根`runtime/test-control/`和`artifacts/`，不得进入业务库/checkpoint/canonical时间戳；fixture teardown必须关闭全部进程/端口。测试可推进虚拟时间但不得sleep真实阈值或改短产品合同。所有模型请求使用本模块拥有且按SessionThread/model-call identity匹配的确定性ModelStream fixture，禁止访问真实Provider或由并发thread共享顺序游标。

动态identity MUST 通过pytest fixture composition注入的确定性`IdentifierFactory`生成，且每个值仍满足 `migrate-identifiers-to-uuidv7` 的 `uuidv7-identifier-profile` 与canonical ID validator；生产composition只绑定随机factory。测试仍必须经正常Gateway/Web API创建Session/child，不得预写数据库；ModelStream manifest使用已知identity生成并精确匹配裸ID/link/tool args，不得忽略动态字段。该模块 MUST 标记为独占serial E2E组，并用同名输出目录内带PID/start-time校验的`E2EProcessLease`租用避开8010–8016的整套loopback端口和owner manifest。有效lease不得被抢占或通过杀进程清理；stale lease只有验证owner已不存在后才可恢复。每个case使用独立fixture子目录/identity seed，teardown只停止owner manifest列出的本次进程并断言端口释放。

#### Scenario: 基础两轮 tool loop 仍是前置验收

- **WHEN** 运行 `BACKYARD_E2E_SECTION8_FOCUS=default bun run test:matrix -- --suite=integration-web-conversation-lifecycle`
- **THEN** 基础两轮分别按后端权威坐标精确断言时长、item数量、reasoning→tool→reasoning展开顺序和刷新恢复；不存在按文本去重、重影item或“无消息但计数”。任一新场景不得替代这些断言

#### Scenario: 多 Session 与 child 右侧对话在真实页面中隔离

- **WHEN** E2E创建Git/分析/实施/汇总Session，并由分析或实施main创建child，再从右侧侧边栏打开该child、查看历史，并在已有委派执行期间发送用户消息
- **THEN** 左侧Session导航只列出产品Session，main/child的DOM、历史、SSE/cursor和工具item只更新精确thread；新消息先显示queued，第一条execution继续至少一次tool-loop时其 Provider request 不包含该普通待发输入，历史不为未领取的输入生成 Turn，刷新历史仍按第一Turn完整tool/final→第二Turn排序而不按物理append交错。同一child按FIFO执行而sibling child可并行，child显示Goal disabled，汇报只以一条带source-thread provenance的main item出现

#### Scenario: idle unload 与 cold history 在 Web E2E 中可证明

- **WHEN** fake clock依次推进到29分59秒、30分00秒，并在cold后只打开child历史，最后发送一条新消息
- **THEN** 只读residency与trace证明仅在30分钟且无blocker、该generation的`LifetimeScope`已取消并排空自有task/句柄后转为cold；另以当前child保有`launch_pending`进程claim或正在`starting|running|paused|stopping`的Node调试进程推进同一fake clock，验证仍resident且显示脱敏debug blocker，debug owner核实终态/结清lease后重新起算30分钟。其它consumer仍持有的共享watch不随child关闭；terminal/browser由领域owner按唯一保留合同核实删除`thread`临时资源，保留`workspace`原实例并移除child关联，MCP继续遵循其owner/lease合同。查看历史不唤醒，新消息才reload；reload 产生新的 runtime generation，创建记录仍保持原值，Provider/runtime trace 证明新执行使用当前 Graph。上述过程不改变已提交item、stable prefix、sealed bytes或历史排序

#### Scenario: Session 内 team 与跨 Session 无状态边界可见

- **WHEN** E2E把同一Session的两个child加入team，在一个child排队期间及其active tool-loop两次model call之间修改role/task/coordinator，再尝试把另一个产品Session attach为member或通过跨Session消息携带team/task/Goal状态
- **THEN** 右侧侧边栏及权威ledger只显示本Session child member；默认`turn`边界在child取得active slot时冻结当时最新resource snapshot，当前tool-loop后续call保持不变，显式`team_state=model_call`时才在后续call激活新revision；queue acceptance不冻结过早上界，cold child不被fanout唤醒，请求路径不读取ledger。跨Session状态请求显式失败且不产生部分ledger/context mutation，正常send/read/wait仍只保留消息幂等和来源审计

#### Scenario: 跨 workspace/server 协作支撑通知和周报

- **WHEN**spoke B上的实施Session向spoke C上的Git Session发送消息并以回执`communication_id`立即等待，且用户在汇总Session的真实消息中提供本地/远端Session ID或link，由模型经中心A的全双工channel读取/等待多个Session并生成周报；期间保持channel连接并依次热发布撤销和恢复read/wait的policy revision
- **THEN**Gateway-local与`backyard://gateway/{gateway_id}/workspace/...`目标都解析到main thread，跨spoke请求只走`B → A → C`且响应原路返回，C保留B的真实source thread。默认无规则配置允许全部核心操作；撤权后的下一次使用或披露立即返回`authorization_revoked`，恢复后下一次调用立即成功，channel、ToolSet和stable prefix不变。send→wait在accepted/queued时不返回假idle，fake deadline timer验证默认60秒/最大300秒及timeout可恢复结果，报告使用带source refs的调用方tool-result item；读取/等待不唤醒或改写目标，重试不重复投递，跨Session无team/task/Goal共享状态，歧义、未知gateway、错误audience/path、过期/重放grant、未授权operation/target/principal、credential失效和不可达均在workspace前显式失败且无目标副作用

#### Scenario: 周报分页固定远端历史快照

- **WHEN** 汇总Session通过真实Web流程分页读取至少一个远端Session，在第一页后给目标追加Turn并执行独立rewind/view变化，再复用cursor读取后续页和生成周报
- **THEN** 第二页使用新的source call/tool invocation，但opaque cursor恢复首个AEAD `ReadContextSnapshot`绑定的同一`observation_id/read_series_id`；所有tool-result/source refs与最终报告只包含其冻结revision和item/Turn上界。每页重新授权，撤权、expiry、参数冲突或token篡改分别显式失败且不泄露内部字段、不切换到新view、不唤醒或改写目标

#### Scenario: 刷新和后端重启不丢失协作身份

- **WHEN** 测试harness在target进程外持有`CommunicationAdmissionBarrier`协调状态，target经内部test port在一条communication已经target-accepted但尚未execution-bound时暂停；测试重启target workspace backend，新进程重连同一barrier，随后由harness释放，在source尚未调用read/wait时先观察只读communication/trace证据，再调用wait并刷新页面
- **THEN** InboxAdmissionWorker已主动恢复同一job/turn binding，wait只观察该binding并只产生一次目标ambient item；main/child locator、独立历史、communication/wait 终态、cold residency、item 数量和时序及侧边栏选择均从权威持久事实恢复。需要续跑原执行时，依据该执行检查点校验 Graph 与调度结构

#### Scenario: source 丢失 receipt 后仍只投递一次

- **WHEN**target已经durable acceptance，而source在持久化receipt前由harness终止；测试重启source并恢复同一tool/API invocation
- **THEN**source按原send operation找回同一outbox/communication，target以新grant返回原acceptance receipt；DOM、双端communication/trace和target history证明没有第二个ambient item、Job、Turn或可见消息。AgentLoop 自动续接仅适用于 itemized identity requirement 定义的可证明非终态 pending `send/read/wait` checkpoint；丢失 receipt 本身不授权重放 Provider 或其它外部副作用

#### Scenario: source 丢失 read 或 wait response 后恢复同一 observation

- **WHEN** target已冻结远端read page或无selector wait baseline，而source在保存response/tool result前重启；期间目标新增Turn或Job
- **THEN** source以同一source call/operation invocation和新grant恢复原RemoteObservationRecord/PageRecord，page、selector集合、baseline及terminal envelope不变，该调用方DOM/history只出现一个tool result；read下一页使用新source call但仍属cursor绑定的同一observation/read series，record过期明确失败，不把目标新状态静默混入。原 AgentLoop checkpoint 的自动续接沿 itemized identity requirement 的全部证明条件；已终态/lost 执行只能按显式 resume 合同处理

#### Scenario: 远端裸 ID discovery 不泄露或递归

- **WHEN**用户消息只包含远端裸Session ID，或该ID有多个已授权候选、只存在未授权候选，并在wait期间撤销权限
- **THEN**真实Gateway trace证明source只查询local workspace并经唯一hub对其它spoke做一次有界fan-out，`max_transit_gateways=1`且`max_gateway_hops=2`；workspace未知时hub transit discovery grant只能执行target spoke本地exact lookup，唯一授权目标确定后才另发绑定完整target、origin和path的operation grant。歧义只返回候选数并要求qualified link，未授权与不存在不可区分；nonce在hub/target重启后重放仍被持久registry拒绝。重连轮换channel epoch/route revision时，已提交outbox仍绑定原GlobalThreadAddress和communication/preimage且不重新裸ID选路。默认无规则时核心能力可用；registry故障、wait grant寿命不足或中途撤权均明确失败，恢复权限后下一次实际调用立即生效；cursor/selector不能绕过最新授权，所有拒绝均无目标context副作用

#### Scenario: 物理交错与真实压缩都按逻辑 Item 投影

- **WHEN**E2E 用 admission barrier 让同一 child 的已绑定独立任务根先于第一轮后续 reasoning/tool/final 物理提交，并为专用Session在创建另一Turn前通过正常workspace配置/ToolSet API启用`compact_conversation`，再由确定性模型调用该真实产品工具触发context compaction
- **THEN**history API、live DOM和刷新DOM都按各Turn的`logical_item_ordinal`逐项匹配identity、`item_count`和`elapsed_ms`；另一个Turn的root不进入首Turn，canonical `compaction_summary`除该压缩操作自身可能存在并分别计数的tool_call/tool_result外只额外建立一个ordinal，且不伪装成thinking/final或重复carrier
- **AND**测试不得用生产不可达的test-only压缩开关、绕过正常ToolSet启用流程、直接预写projection或按DOM节点反推预期值

#### Scenario: Session 删除与新副作用在 Web E2E 中线性化

- **WHEN**E2E用外置barrier分别让child发布、team fanout、target inbox/execution binding及独立`skill_load`/ToolSet control与同一Session删除竞争，并在workspace catalog已deleting但部分local fence仍active的故障点重启backend
- **THEN**操作先行时只存在捕获旧generation的可恢复lease且删除等待terminal；删除先行时没有新thread/context/inbox/ambient/wakeup/Job/attachment副作用。cold history在topology shared内取得shared `SessionReadGuard`后立即释放topology，原reader尚未完成时删除即可提交catalog deleting并拒绝新reader；已开始的reader可完成，删除等待其guard及全部handle关闭后才关闭local fence并隔离目录；catalog已deleting但部分local fence仍active的崩溃恢复窗口只允许catalog metadata观察，新的thread history/detail和mutation明确`session_deletion_pending`。删除排空期间不持gate，受许可旧lease可短时重取gate完成settlement，随后继续同一删除且不重新active或接受late callback
- **AND**target read/wait在建立`RemoteObservationRecord`前同样竞争gate；删除先行时无snapshot/baseline/subscription，observation先行时删除返回明确target-deleted或完成原冻结结果并等待lease terminal。catalog tombstone后普通resolver不可打开隔离节点，但source丢失response后可在恢复窗口内以同一source call和新授权定点取得相同terminal envelope；窗口结束才物理清理并明确`operation-retry-expired`，不因最长300秒wait遗失恢复事实或静默重开

#### Scenario: Web E2E 验证 copy 的 source snapshot 与删除竞态

- **WHEN**同一pytest模块用barrier分别让本地`full_rollout_copy`停在source capture前/中间，在冻结revision后追加source Turn/view变化，并与source Session删除跑双顺序
- **THEN**target history只包含`SourceCopySnapshot`冻结的SQLite revision、JSONL committed offsets和detail manifest；删除先行时无可见target，shared guard先行时删除只等capture durable，释放后source可删除而copy不回读隔离节点。partial capture定点abort，captured marker到operation CAS崩溃继续同一snapshot，trace证明没有双gate、扫盘补齐或换revision

#### Scenario: Web E2E 验证 pinned retention 与跨端 fork 授权

- **WHEN** 同一产品E2E创建独立detached/pinned target并验证删除双顺序，再以URI选择远端新Session main和现有Session的新child
- **THEN** 本地claim先于capture且恢复/释放唯一；跨端有fork导出/创建授权时成功并在目标端发布，只有send/read/wait grant时明确拒绝且零目标副作用，既有通信行为保持

#### Scenario: Web E2E 验证 copy attachment claim 与工作副本释放

- **WHEN** 来源 Turn 引用可用附件，copy 已建立保留但尚未发布，测试删除来源或触发最后关联释放，并在 claim preparing、owner_reserved 和 publication 后重启
- **THEN** 沿 managed-attachment-directories 的唯一目录 owner 保护原 pin／ingest／holder／claim 与发布边界；同工作区复用原目录身份，跨工作区建立独立目标目录及可靠冻结版本，不按 digest 合并目录。原件可用的正常工作副本释放须按原 URI 重建，有修改或实际占用时保留；required 版本真丢失则不发布，optional unavailable 保留原原因
- **AND** 恢复只收敛原 operation 的预留与关联，不重建旧 blob writer、owner-ref 或 digest claim 回退；来源历史身份与已封存 request_hash 保持

#### Scenario: Web E2E 验证 target 删除与 attachment finalization

- **WHEN** target 已发布但原 claim 尚待 finalization，copy finalizer 与 target Session 删除竞争原 gate，并在两个顺序的 settlement 中途重启
- **THEN** finalizer 先行则结清原 claim 后正常解除目标关联；删除先行则沿原结算链释放本次预留或已提交关联，恢复不复活 target、不隔离含非终态 record 的节点
- **AND** 附件目录按最后关联、实际占用、初始基线与可靠原件决定保留／释放／重建，不连带删除已修改结果或仍被历史和 fork 依赖的冻结版本
