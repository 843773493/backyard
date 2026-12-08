## MODIFIED Requirements

### Requirement: 长授权等待必须持久化并精确恢复

长等待 MUST 使用持久操作、deadline、精确 session_id/thread_id 和恢复去重身份，复用既有后台通知与内部执行准入，不长期占用普通工具调用。登记与终态观察 MUST 避免丢唤醒；终态提交后通知原 thread，并只恢复仍有效、通过最新权限与删除 fence 的 continuation。短查询超时 MUST 不取消共享连接操作，取消 thread 等待 MUST 不默认断开共享连接。

`connect`／`status` MUST 仅在显式提供非空且最多4096字符的 `continuation` 时登记长等待；省略时保留原操作及短查询行为。continuation MUST 只表达待继续意图，不作为可执行代码或待重放业务参数。同一 thread／operation 的已登记意图 MUST 不被后续不同意图覆盖。原调用的成功等待回执 MUST 已由 canonical owner 提交并与 task 身份匹配，失败或取消的工具结果 MUST 不产生自动继续资格。

#### Scenario: 只查询状态不登记自动继续

- **WHEN** 模型调用 `connect` 或短 `status`，未提供 continuation
- **THEN** 系统返回真实操作状态，不隐式新增后台等待或独立 Agent 执行

#### Scenario: 等待登记后原工具调用失败

- **WHEN** 后台等待已登记，但原精确工具调用最终只提交失败或取消结果
- **THEN** 系统不把该结果当作成功等待回执，也不提交 continuation 执行

等待 MUST 复用 BackgroundTask 的 typed/versioned handler、checkpoint 和原子 mailbox effect；观察 handler MUST 不重新执行授权交换或业务副作用。现有控制存储事务 MUST 原子保存 checkpoint、稳定 ID 邮箱消息和 checkpoint 内待投递 continuation 引用；可恢复投递步骤 MUST 用稳定幂等 key 提交 RuntimeSourceDispatcher，并在成功后结算，崩溃后可安全重放。邮箱 emit／collect MUST 不被视为 Agent 已准入；邮箱 ack 与内部 wakeup ack MUST 分别遵守既有 canonical ToolResult 和执行提交合同。

原调用 MUST 先提交配对等待结果，原执行按既有终态结束，等待事实由 BackgroundTask 承载，不新增 Job 状态；授权完成、目录发布且 continuation 有效后 SHALL 通过 queue_dispatch_policy=after_execution 调度独立 internal execution。该执行 MUST 使用 turn_id=None，按既有 activation 合同针对自身真实 execution 冻结目录，不修改旧 Turn、不伪装成旧执行 retry/resume。等待展示、取消及对账 SHALL 复用 BackgroundTaskResourceProvider，活动任务 MUST 遵守现有 idle unload blocker；进程重启后的恢复不代表活动等待可以无条件卸载。

#### Scenario: 授权在等待登记之前完成

- **WHEN** owner 已提交成功终态，随后同一操作的等待登记生效
- **THEN** 等待通过读取权威终态获得完成事实，不无限等待下一条通知

#### Scenario: 重复 callback 与进程重启

- **WHEN** 同一授权完成重复通知，且工作区进程在投递或恢复阶段重启
- **THEN** 原 thread 获得可恢复的逻辑完成通知，continuation 至多产生一次逻辑恢复效果，不发往主 thread 或其他工作区

#### Scenario: 邮箱已提交但内部执行尚未提交

- **WHEN** checkpoint 与完成消息已经提交，而进程在 RuntimeSourceDispatcher.submit 前崩溃
- **THEN** 重启从未结算的投递阶段继续提交相同幂等身份，不能因为邮箱中已有消息而跳过内部执行

#### Scenario: 内部执行已提交但投递阶段尚未结算

- **WHEN** dispatcher 已接受唤醒，进程在记录投递成功前崩溃
- **THEN** 恢复重投得到同一逻辑内部执行，不重复创建执行；邮箱消息仍按其自身消费合同确认

#### Scenario: turn 策略下授权后自动继续

- **WHEN** 原用户 Turn 使用 turn 激活策略并已提交等待结果，随后授权及目录验证完成
- **THEN** 有效 continuation 在原 Turn 结束后通过无用户 Turn 的独立执行取得新目录并继续，原冻结不变，不需要改默认策略或用户再次发言

#### Scenario: 活动等待的展示与冷恢复

- **WHEN** 授权等待仍活动，随后用户查看后台资源或进程重启
- **THEN** 通过已有后台任务资源入口展示和管理；运行中遵守卸载阻挡，重启后按 checkpoint 对账恢复，不重发 connect 或授权交换

#### Scenario: 等待取消或会话已删除

- **WHEN** 授权完成时等待已取消、过期或原会话不再接受执行
- **THEN** 系统不重建会话或恢复该任务，工作区连接按其自身 owner 状态保留或关闭

#### Scenario: 外部写入结果未知

- **WHEN** 原业务调用可能已经产生副作用且结果未确认，随后用户完成重新授权
- **THEN** 系统不自动重发原写入，要求核实实际状态或建立新的明确执行意图
