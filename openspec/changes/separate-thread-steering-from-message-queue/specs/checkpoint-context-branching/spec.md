## MODIFIED Requirements

### Requirement: Continue 和 resume 从当前 view 追加

系统 SHALL 从精确 SessionThread 的当前 execution active view 继续执行。继续同一未完成任务的 continue/resume 仅在 Turn 状态合同允许时复用原 Turn/root 并创建新的 execution/model-call identity；普通发送的新用户输入必须创建新的 acceptance 和 Turn；引导按 execution-steering 合同由 Thread owner 决定轮次，实际同轮采用时保留原 Turn/root/acceptance/execution。没有 rewind、compaction 或其它上下文切换时，不创建新的 branch。

#### Scenario: 当前 view 继续对话

- **WHEN** 用户从当前 active view 发送新用户输入或恢复允许继续的未完成执行
- **THEN** 系统追加相应 canonical item 并更新当前 thread 的 active view/checkpoint；新输入与 resume 分别遵守其 Turn identity 合同，已提交旧 item 和其它 thread 的 view 保持不变

#### Scenario: 同轮采用引导保留当前任务身份

- **WHEN** 活动任务执行 E 在合法准备点封存已接收的 Thread 引导
- **THEN** 沿 E 的原 active view 和原 Turn 追加并按首次封存关系采用输入，不调用 continue/resume，也不另建 acceptance。没有活动执行可采用时按 Thread 准入决定是否开轮。未恢复的暂停与不可运行的历史执行维持原状态

### Requirement: task 上下文初始化复用统一 fork 创建流程

`task` SHALL 在当前 owner Session 内创建 durable delegated child，并通过可选 `context` 对象选择历史初始化方式。省略 `context` 或 `context.mode=empty` MUST 保持空历史，仅使用本次冻结的任务 seed/reference；不得为实现空历史而捕获、复制或初始化父 Thread 的 rollout。

`context.mode=last_completed_turn_fork` SHALL 沿实际调用 `task` 的精确 parent Thread 选择最近完成的安全上下文，保留 requirement「Fork 支持三种独立模式」的 active-lineage、已完成 internal 来源及空来源行为。`context.mode=view_prefix_fork` SHALL 支持仅提交 `item_id`，并支持可选 `view_id` 与 `anchor_mode=inclusive|before`（默认 inclusive）；其定位、冻结和错误语义消费 requirement「Fork item 定位与前缀捕获保持一致」。来源固定为当前 execution admission 的 Thread，不接受模型覆盖为 main/sibling、其它 Session 或任意 URI。工具 schema MUST 按 mode 约束字段：empty/last_completed_turn_fork 不接受前缀 selector；view_prefix_fork 必须提供 item_id，且不要求模型查询或提交整体 history revision。未知 mode/字段、来源覆盖、无锚点或非法方向在委派前明确拒绝。本工具不暴露 `full_rollout_copy` 或额外资源继承选项。

task 的自动 item 定位 SHALL 在包含本次 task tool-call 的 canonical 调用记录已提交后进行。定位得到的最新 view 可以包含截止点之后的 task 调用或其它新增消息，但这些后缀 MUST NOT 进入所选可见前缀、目标当前执行或首个模型请求；若用户选定的锚点本身导致协议不闭合则明确拒绝。不得要求模型预知 task 调用落盘后的 revision，也不得将活跃 task 移入副本以满足边界。

是否为委派与是否继承上下文 SHALL 为两个独立维度。继承模式 MUST 复用既有 fork source preflight/capture、有效前缀选择、正文依赖闭包、物化、完成证明及清理内核，不新增 task 专用消息复制器、第二 journal 或恢复 writer。创建 owner MUST 在同一 `ThreadCreationRecord` 冻结任务、来源选择、实际 view/revision/anchor、委派身份和精确发起 Thread；先完成上下文物化及证明，再在同一 Session control 事务发布 child catalog 和普通委派并创建初始 execution intent。此事务只依赖普通 Thread/委派事实，不登记团队成员。`task` 不得先公开空闲 fork 再补普通委派或发送 seed。

子 Thread 首个模型请求 SHALL 在继承的有效上下文之后消费本次冻结的任务 seed/reference，新的初始 execution 属于 child。来源已封存历史保持原 ID、时间、hash 与原字节；来源 Job、准入、未完成 task/tool-call、队列和自动续跑不得成为目标的活跃执行。父 Thread 正在执行时不得取消父执行、复制未闭合工具组或扩充冻结前缀来伪造安全点。默认额外资源不继承、必需正文依赖按既有资源合同处理；Goal 不进入 child 上下文初始化。

同一 parent Session/Job/tool-call/subagent-type 派生的 delegation key SHALL 收敛到同一 child、普通委派记录、初始 intent 和 Job。请求 preimage MUST 包含调用方原始上下文选择，区分自动定位与显式 view；改变模式、item、方向、显式 view 或任务输入须报冲突。后端解析出的实际 view、revision、锚点、前缀与 capture SHALL 冻结在既有创建/捕获记录中，不能反向补成调用方重试时必须重新计算的输入。首次冻结后，重试和启动恢复只能消费原冻结选择或已有 capture，MUST NOT 重新选择 latest；原 capture 无法完成或完整性不符时沿原记录明确失败或中止。物化前后、发布及绑定的中断和故障沿同一原 owner 恢复或定点中止；发布前不可见，发布后不得倒删或创建第二个 Job。整个 Session 删除仍按原创建 holder、gate 和清理流程排空该操作。

普通公开 fork SHALL 继续创建 idle child，不登记普通委派、不自动执行或回报。`task` 的初始执行及后续结果回报沿既有 binder 与精确 parent Thread 路由。Goal 的实现迁移由 `add-workspace-persistent-tasks` 负责；本 requirement 仅消费其主线程归属、目标、预算、状态与续跑业务机制，不绑定现有 `GoalRuntimeService` 或另建 Goal 执行链。

普通委派 owner SHALL 根据实际子执行终态自动向原发起 Thread 提交结果。若 Agent 配置显式要求主动报告，该子执行须用 `send_message_to_thread` 向发起 Thread 以 `start_or_steer_turn` 或 `queue` 提交获权威受理的 `question` 或 `result`，并以真实回执结清报告义务。仅存信箱的消息仍是普通通信，不结清报告义务及自动回报。属于同一委派的显式最终 `result` 与自动结果 MUST 共享一次逻辑交付，从可信子执行取得原委派身份，再核对精确父 Thread 和权威回执。问题和进度可分别交付，不能占用最终结果。显式最终结果已受理时，保留子执行真实终态，回报 owner 按原回执结算这次交付；回执仍未结算时不得并行创建自动结果。明确未采用且原继续意图仍有效时，才沿原委派提交自动回报；结果未知时继续原身份对账，不自动重投。

#### Scenario: 默认 task 不读取父历史

- **WHEN** 模型省略 `context` 创建委派，父 Thread 已有历史或尚未物化 rollout
- **THEN** child 首个请求只有其自身初始来源与任务 seed/reference，父历史不进入；不建立 fork capture，也不为父初始化 rollout

#### Scenario: last_completed_turn_fork 使用调用者的安全前缀

- **WHEN** 一个 child Thread 正在调用 task，main 和 sibling 均有更晚历史
- **THEN** 新 child 仅继承调用者最近完成的安全上下文及本次任务，不继承 main/sibling、正在执行的 task 调用或父执行权

#### Scenario: task 调用落盘后仅凭 item 创建前缀分支

- **WHEN** 模型提交 `context={mode:view_prefix_fork,item_id:I}`，本次 task 调用已追加到来源历史并推进整体 revision
- **THEN** 后端在实际 caller Thread 定位并冻结 I 的最新有效 view 前缀，child 首个请求包含该前缀及自己的 seed/reference，I 之后的 task 调用和新增消息不进入；不因模型未提供新 revision 而失败

#### Scenario: task 显式 view 与方向不被自动替换

- **WHEN** task 提交 view_prefix_fork、item_id、view_id 和 before，另一个分支中存在更新的同 ID item
- **THEN** 仅从指定 view 截取不含锚点的有效前缀；指定 view 不可用、item 不在有效上下文或前缀不闭合时明确拒绝，不改选更新或更旧的 view

#### Scenario: 非法 task 选择在委派前拒绝

- **WHEN** task 提供未知 mode、无 item 的 view_prefix_fork、empty/last_completed_turn_fork 携带 selector，或覆盖来源 Thread/Session/URI
- **THEN** 工具 schema 在调用委派服务前明确拒绝，不产生 child／普通委派／初始 intent

#### Scenario: 重试不追随父上下文变化

- **WHEN** 同一 delegation key 已冻结创建意图，此后父 Thread 追加历史或切换 active view
- **THEN** 重试及恢复使用原 frozen point/capture；相同输入返回同一 child，改变上下文选择报冲突，不重新捕获 latest

#### Scenario: 上下文与委派一起发布

- **WHEN** 创建在 staging、物化、catalog 和委派发布或初始执行绑定边界中断
- **THEN** 原记录恢复或定点中止，未物化的 child 不可见；发布时 child、普通委派记录与初始 intent 同事务可见，恢复不产生无归属 child、第二个 intent 或 Job

#### Scenario: 公开 fork 保持空闲分支语义

- **WHEN** 用户通过既有 fork API 创建同 Session child
- **THEN** 目标保持 idle，无普通委派、初始执行和自动回报，不因 task 复用创建内核而改变行为

#### Scenario: 停用团队贡献后委派与回报仍可用

- **WHEN** 非主 Thread B 在团队贡献停用或尚未就绪时使用 `task` 另建子 Thread
- **THEN** B 独立完成上下文选择、创建与派发；子任务终态沿原后台结果规则自动回到 B 的发起关系，主 Thread 不接收该回报，普通委派不创建团队记录

#### Scenario: 显式委派报告与自动回报只交付一次

- **WHEN** 子 Thread 向精确发起 Thread 显式交付同一委派的唯一最终 `result`，随后子执行结束且结果投递器重启
- **THEN** 原发起 Thread 只收到并采用一个最终结果，仍可查子执行真实终态；只有问题或进度，或最终结果已明确未采用且原继续意图有效时，原委派仍能自动交付终态结果

#### Scenario: 留下信箱消息后自动回报

- **WHEN** 委派子 Thread 仅在父 Thread 的信箱留消息，随后结束执行
- **THEN** 若配置要求显式报告，该消息不会结清义务；进入终态时委派 owner 仍按原规则自动回报，不等待父 Thread 读取信箱
