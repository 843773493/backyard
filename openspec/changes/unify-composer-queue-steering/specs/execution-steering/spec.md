## MODIFIED Requirements

### Requirement: Steer 必须绑定精确且允许调整的活动执行

本能力定义持有精确目标的协作／执行控制，不定义 Composer 队列。系统 SHALL 为有权的协作调用提供精确 steer 操作，接收稳定 `operation_id`、用户正文及附件，并绑定精确的 `session_id`、`thread_id` 与 `execution_id`。目标 MUST 同时满足三项资格：它是目标 Thread 中已准入的真实任务 Turn 的当前活动执行，当前阶段允许接收补充输入，提交方具有该 Thread 的控制权限。用户发送、Goal、自动化、委派和其它对话任务适用同一规则。纯派生作业若未关联真实任务 Turn，按第一项资格拒绝；来源、内部提示来源或历史分类标签不能独立决定资格。目标不存在、身份已变化、原执行暂停或结算、阶段阻挡或权限不足时，必须明确返回对应原因。成功接收 SHALL 持久保存输入并返回原 Job、execution 与 Turn 身份，保留原任务根及冻结的模型和运行配置。

正文及附件准备完成后 SHALL 在实际接受边界核对原精确目标；已有操作重试先返回原接收事实，不因目标后来终态而丢失原回执。

目标执行结束或被替换时 SHALL 返回可识别的 `steer_target_expired`（HTTP 409）及 `ended`／`replaced` 原因。同一 Turn 已绑定后继 execution 时使用 `replaced`；原执行已结束而未换绑时使用 `ended`，即使同一 Thread 已经开始下一 Turn。无法在目标 Thread 定位执行时，沿原冲突语义明确返回目标不存在或归属不匹配。提交方对响应不明的操作沿原操作身份对账；权限、输入校验及其它错误沿原规则表达。

#### Scenario: 精确执行接受补充要求
- **WHEN** 有权的协作方对正在生成的普通执行 E 提交带稳定操作身份的精确 steer
- **THEN** 接收回执绑定 E 及其原 Job／Turn，普通发送使用独立执行调度，不把它当作 steer

#### Scenario: 目标已被后继执行替换
- **WHEN** 请求中的 E 已结束，原 Turn 已经绑定后继执行 E2
- **THEN** 返回 `steer_target_expired` 和 `replaced`，保留原输入，不将其注入 E2 或自动改为普通发送

#### Scenario: 相同操作重试
- **WHEN** 同一操作在响应丢失后按原目标和相同正文／附件重试
- **THEN** 返回原接收事实，只保存一条输入；同身份不同载荷明确冲突

#### Scenario: 任务已准入且尚未开始执行
- **WHEN** 目标任务 Turn 已准入，绑定的执行尚未进入运行阶段
- **THEN** 返回当前阶段冲突，保留原草稿，不提供基于目标已结束的「发送为新一轮」动作

#### Scenario: 活动的 Goal 或自动化 Turn 接收 steer
- **WHEN** 用户具有该 Thread 控制权限，Goal 或自动化 Turn 正在进行可调整的对话执行，且没有既有阻挡条件
- **THEN** steer 以真实用户输入加入该 Turn，仍绑定原 execution，保留任务来源及原 Turn

#### Scenario: 同一 Thread 的委派任务和派生作业
- **WHEN** 用户有控制权限，且目标为允许接收补充输入的活动委派 Turn，或为同 Thread 中没有任务 Turn 的派生作业
- **THEN** 委派执行按原身份接收补充输入；派生作业明确返回不具备任务 Turn 资格，保留原草稿且不改投其来源 Turn

### Requirement: 模型生成期间的 steer 必须结束过时请求

以下抢占规则仅适用于绑定精确目标的控制操作，不适用于 Composer 的有序补充。模型正在思考、输出文字或生成工具参数时，已接受且可领取的 steer SHALL 结束当前模型响应接收及其重试等待，结算该 model call 后再发起带补充输入的新请求。截断响应中的工具调用 MUST NOT 被派发；不要求等待参数完整或上游自然结束。原 execution／Job／Turn／turn_stream_id 保持活动，新请求 MUST 使用新 model_call_id 和新封存 assembly；仅闭合旧调用及其 draft，不得发布整轮消息流终态或将 Turn 标为失败。传输错误及封存失败 MUST 保持真实错误归属，不能冒充 steer 成功。

steer 接受与最终业务校验后的执行结束 SHALL 沿同一执行 owner 排序，无工具模型响应结束本身不是受理截止点。已接受且仍 pending 的输入阻止正常 finalization 越过它；原调用尚未结算则按截断规则收尾，已成功结算则保留原 outcome 和中间输出，不追加互斥的 model.failed，也不将该输出提交为 Turn 最终结果。停止、暂停或失败仍按原控制规则收敛，不能先发布整轮完成再重开执行。

持久提交后 SHALL 直接唤醒原执行；提交时尚无运行 scope 的输入由原执行首次发送前的持久检查接续。模型在原执行控制锁内读取持久 owner 的待应用输入。唤醒不依赖其他控制命令的消费进度。

#### Scenario: 思考中流保持打开
- **WHEN** 旧响应持续停留在 reasoning 且不会自然完成，精确控制提交方提交 steer，即使控制命令消费者此时繁忙
- **THEN** 本地结束该响应接收，旧 model call 按 steer 原因结算，并实际发出包含该输入的新请求，无需释放旧流使它完成

#### Scenario: 工具参数尚未完整
- **WHEN** 模型已输出工具 A 的参数片段，整个响应尚未成功结算且批次尚未准入，steer 被接受
- **THEN** 工具 A 不执行，未完成参数不形成可执行调用，不把悬空 tool call 放入新请求

#### Scenario: 最终文字响应与补充输入竞争
- **WHEN** 无工具响应完成后，执行即将通过最终业务校验结束，同时有 steer 请求到达
- **THEN** steer 先接受则按原调用是否已结算继续原执行，不完成原 Turn；执行最终结束先取得控制权则拒绝新操作，不出现已接受输入被普通成功完成跳过或整轮终态后重开

#### Scenario: 模型已完成但执行仍在校验
- **WHEN** 原模型响应已经成功结算，执行仍在最终校验或重试间隙，此时接受 steer
- **THEN** 原调用及输出保持已提交事实，不补发 model.failed 或回写 interrupted；补充输入参与后续新请求，只有后续合法 finalization 才确定 Turn 最终结果

### Requirement: 已准入工具批次必须整体收尾

系统 SHALL 保留完整模型响应后批内并发的结构。精确 steer 接受与整批工具准入 MUST 有可判定先后关系：steer 先取得边界则不准入该旧批次；批次先准入则沿原审批、锁、并发、超时和错误规则完成本批，提交全部正常结果或原规则要求的失败／取消收尾后，才在下一次请求前应用 steer。等待中的批次成员也属于该批次；不能仅因 steer 跳过它们，不能在任意单个结果后提前注入。Composer 队首补充同样必须等整批收尾；它不参与抢占批次准入的竞争。

#### Scenario: 两个工具完成时间不同
- **WHEN** A、B 同属已准入批次，A 已完成、B 尚未完成，此时收到 steer
- **THEN** 保持输入等待，B 收尾且本批结果提交后才发出携带输入的新请求，A 不重复执行

#### Scenario: 批次与 steer 同时竞争边界
- **WHEN** 模型完整响应到达与 steer 接受并发发生
- **THEN** 按权威先后顺序选择不执行旧批次或等待整批，不能部分派发后当作无工具阶段抢占

### Requirement: 接收应用与终态必须可区分

对精确控制输入，系统 SHALL 提供可查询的 `pending | applied | not_applied` 权威状态；applied 必须与首次采用输入的成功封存 assembly／model call 一并提交，不表示 Provider 已接收或模型已成功回答。每个新封存 assembly 至多首次采用一条精确 steer；该上限不限制按 session-fifo-message-delivery 准备的 Composer 队首补充前缀。两类输入共用原选集及封存 owner，输入不得聚合或重复插入；后续请求可以继续携带已应用历史。仅 checkpoint／请求准备完成或封存失败不得产生 applied。目标执行在应用前被暂停、停止、失败或进程退出时，未应用输入 SHALL 保留可查询的 not_applied 结果及原因，不自动改绑或重发。重启保留原合法执行恢复能力，旧 pending steer 不触发续跑；已 applied 输入保留原首次采用关系。会话删除须先阻止应用，再沿原删除合同清理数据，不承诺删除完成后仍可查询回执。

首次采用 MUST 对应实际 Provider 选集中 included 的原输入引用，不能仅有历史成员、backing reference 或 omission 就标为 applied。原预算处理后仍无法包含该输入时，沿原准备失败规则明确报错，不封存一个丢失补充要求的成功请求；输入的最终状态沿原目标执行收敛，不伪报已应用。

每轮准备 SHALL 选择最早 pending 输入；已选候选及准备前已知的后续 pending 不得使这轮准备反复自取消，成功封存后才继续按序推进剩余输入。新接受操作可以截止过时准备，但不能跳过最早候选；重复或迟到通知不能再次抢占已采用该操作的调用。不得为通知另建消费账本。

启动结算 SHALL 只处理当前可运行 owner 的 pending 输入；fork 导入的回执属于捕获时只读历史，按 rollout-checkpoint-storage 的 namespace binding 读取，不进入目标当前候选、操作重试或启动结算。

回执查询 SHALL 按原操作身份定点读取，只观察已提交事实，不得触发恢复、普通队列派发或 steer 应用；公开内容遵守同一后端展示规则。

#### Scenario: 已接受但工具尚未结束
- **WHEN** HTTP 接收成功而当前工具批次仍在运行
- **THEN** 状态是 pending，客户端显示等待本批收尾，不能显示已加入模型请求

#### Scenario: 先停止后应用
- **WHEN** 输入已接收，但 interrupt 在其应用前取得执行控制权
- **THEN** 原停止行为成立，输入收敛为 not_applied，后继执行不会自动消费它

#### Scenario: 已应用后 Provider 失败
- **WHEN** 输入已进入封存请求，而 Provider 请求失败
- **THEN** 保留 applied 与实际失败事实，不把输入回滚为 pending 或再次插入上下文

#### Scenario: 预算处理遗漏待应用输入
- **WHEN** 请求准备的最终选集未实际包含本次待采用的补充输入
- **THEN** 拒绝将该请求封存为首次采用成功，不产生 applied；按原准备错误及执行终态报告结果，不静默丢弃输入后继续回答

#### Scenario: 多条 pending 不反复取消自身准备
- **WHEN** S1、S2 已按顺序接收，准备选择 S1，随后重复收到 S1 或 S2 的旧唤醒
- **THEN** 允许本轮首次封存 S1，再在后续 assembly 首次采用 S2；不因同一批 pending 始终存在而循环取消准备，不产生第二份接收或应用事实

#### Scenario: 查询等待中的回执
- **WHEN** 客户端查询尚为 pending 的 steer 操作
- **THEN** 返回原接收状态，不因查询启动后继 Job 或应用该输入

#### Scenario: 准备完成但封存失败
- **WHEN** 输入已接收且参与请求准备，首次封存事务失败并导致目标执行结束
- **THEN** 不返回 applied 或半条首次引用，保留接收事实并收敛为 not_applied，不让准备状态使后续请求提前消费输入

#### Scenario: 成功封存后重启
- **WHEN** 首次采用输入的 assembly 已成功提交，进程在 dispatch 前退出
- **THEN** 保留 applied 和原 assembly 引用，沿原 ready assembly 恢复规则处理，不因本变更重发已派发请求或重复首次采用输入

#### Scenario: 封存后发送前又收到补充输入
- **WHEN** assembly A 已封存并首次采用 S1，但尚未发送时 S2 取得抢占边界
- **THEN** 沿原路径明确终止 A 对应调用，保留 A 的原字节及 S1 的 applied 关系；新 assembly 才首次采用 S2，不将 A 标成已发送，也不覆盖 A 或重新首次采用 S1

### Requirement: 客户端必须通过原控制入口显式提交 steer

只有获授权且传入精确 execution 的协作／控制调用 SHALL 使用原精确控制入口。Composer 的补充动作 SHALL 经原用户消息提交进入同一队列，不传精确目标、不调用控制写入口；不再由前端提供基于旧精确目标失效的「发送为新一轮」二次投递分支。提交者 MUST 冻结待确认输入，按权威回执显示等待或确定结果；普通发送、空输入继续及停止保持原义。业务通知 SHALL 复用 Gateway realtime，断线有界对账，不新增常驻连接或业务轮询；双客户端同步业务状态，不同步阅读游标。

普通发送包括平台通道转交的用户消息，MUST NOT 被隐式升级为 steer。原 Thread 活动快照 SHALL 只携带尚待应用的补充引用及等待原因；原实时事件交付变化操作的完整权威回执，接受与结算复用同一 Thread 输入 owner 的单调 revision，低水位回执不得回退已确认状态，不与 event_seq 或 Session 聚合水位混比。断线或已知 pending 从完整快照缺失时 SHALL 沿原有界对账定点读取该操作，不以缺项推断 applied；冷历史只按当前窗口读取，不扫描全部结算记录。已结算回执不随每次活动快照累计重送，不建立永久客户端回执缓存。精确 steer 不计为新 Job、不交给普通队列重排；队列补充只按权威消费结果判定是否开新轮。历史与 live 交接保持原 Turn／item identity，不以补充输入覆盖 root。

单条回执 SHALL 仅按同一操作的 revision 更新其镜像，不因另一操作具有更高 revision 而丢弃该操作事实，也不推进完整 pending 快照的水位。只有完整快照可以整体替换其覆盖范围；早于已接受完整快照的 pending 回执若在该快照缺失，SHALL 定点对账，不将它重新加入活动等待列表。合并复用原操作镜像与快照水位，不新增序号或永久 tombstone。

提交端 SHALL 消费 POST 或原 outbox 对账返回的完整回执，不仅依赖实时通知。初始化、重连及原输入变化交接 SHALL 通过既有有界 Turn 历史同步发现从未进入本端 pending 镜像的已接收输入；不能把空 pending 快照当作历史完整证明。同步保持原正文窗口、字节预算及阅读位置，不扫描全部结算记录、不为发现输入新增永久缓存或游标。从未进入历史的撤回或失败输入沿原操作身份与队列回执读取，不靠全表扫描。等待工具的文案 SHALL 以原已准入批次的生命周期事实为依据，证据不足时只显示等待应用，不额外请求状态。

#### Scenario: 两个客户端观察并重连
- **WHEN** X 提交队列补充或观察到精确 steer，Y 同时观察，随后任一端断线重连
- **THEN** 两端最终显示同一输入身份及应用结果，不重复提交、不复活旧 draft，各自滚动位置不变

#### Scenario: 已应用事件先于接收响应
- **WHEN** 客户端已确认 S 的 applied 回执，较早 pending POST 响应随后到达
- **THEN** 保持较新权威状态，不将 S 复活为等待；断线丢失结算事件时，沿原有界对账定点取得原结果，不自动重发

#### Scenario: 不同操作的回执交错到达
- **WHEN** S2 的较高 revision 回执先到，而 S1 的较低 revision 回执随后到达，客户端尚无覆盖 S1 的更新事实
- **THEN** 保留两条操作各自的已确认事实，不将 S2 的单条回执当成全量快照而遗漏 S1；若已有较新完整快照且 S1 缺失，定点查询 S1，不复活其旧 pending 状态

#### Scenario: 从未观察到 pending 的输入仍可发现
- **WHEN** S 在两次控制快照之间接受并应用，或在观察端离线期间接受并结算，后续 pending 快照中已没有 S
- **THEN** 提交端从原回执交接 S，观察端在原输入变化或重连交接中通过有界 Turn 历史取得其身份及权威状态；不要求曾见过 pending，不以缺项推断结果，也不加载全部历史正文

#### Scenario: 提交时页面显示的执行已经结束
- **WHEN** Composer 仍显示旧状态，用户通过补充动作提交当前草稿
- **THEN** 它进入原目标 Thread 队尾，不绑定旧 execution；成为队首时按实际边界消费，不需要重发为新一轮

### Requirement: Steer 名称必须只表达用户补充当前执行

受维护的当前接口、类型、字段、函数与 UI SHALL 区分等待的 Composer 补充意图、实际补进某轮的输入、精确 execution Steer、独立执行排队、终端完成通知和执行打断；不得用旧工具结果策略或内部完成通知冒充 steer。旧 `after_tool_result` 及其回退参数 MUST 删除，不能换成普通队列的工具批次策略或保留别名。终端内部通知 SHALL 使用 completion notification 名称并保留原行为；旧请求名称不得与新接口双轨接受。只有精确控制可以抢占模型响应；其导致的模型请求中断 MUST NOT 被发布为整个 execution 的打断边界。

#### Scenario: 模型请求被 steer 抢占
- **WHEN** 原 model call 因 steer 结束，而 execution 继续运行
- **THEN** 等待 execution 打断的独立排队消息仍等待，不因 model call interrupted 而启动

#### Scenario: 终端后台命令完成
- **WHEN** 后台终端完成并经原内部通知链上报
- **THEN** 使用 completion notification 身份和方法，不触发用户 steer，不改变其原调度语义

### Requirement: 验收必须证明真实抢占及完整交互延迟

精确控制的验收 SHALL 通过实际协作入口和既有受控模型 transport 验证关闭旧流、下一次请求内容、工具真实副作用及历史／实时一致性。Composer 验收 SHALL 反向验证补充入队不会关闭旧流、跳过队首或打断当前 execution。延迟验收 SHALL 沿用 `interactive-latency-budgets` 对相应操作适用的完整链路预算与采样规则；回执暖读按原暖读预算执行，不把该阈值扩展到 steer 写操作或 UI。保留完整响应与真实 UI 交接时序，模型／工具外部等待单列，不以响应占位或进程超时代替业务验收，不新增一套写操作／UI 性能门槛。

#### Scenario: 受控流不自然结束
- **WHEN** 测试保持旧模型流打开并由获授权的协作方提交精确 steer
- **THEN** 无需自然完成旧流即可观察其接收终止和包含 steer 的新请求，记录接收回执及实际请求时序；仅 helper 返回或 UI 提示不构成通过
