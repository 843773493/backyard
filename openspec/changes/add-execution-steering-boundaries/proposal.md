> 本前置变更保留已落地合同的演进记录。绑定 execution 的旧引导及模型抢占由后继变更退役；独立执行控制继续使用原合同。 [后继规范](../separate-thread-steering-from-message-queue/specs/execution-steering/spec.md)

## Why

当前模型响应完整收集后才进入批量工具执行，但用户补充要求仍按独立 Job 排队，无法及时影响正在生成的回答。需要独立的 steer 语义：模型生成中截断并重新请求，工具批次已准入则等整批收尾，保持现有工具执行结构。

## What Changes

- 增加绑定精确 Session／Thread／execution 的显式 steer 操作；它由用户补充当前任务执行，不等同于普通消息、暂停、interrupt 或恢复执行。
- 模型生成中先停止并结算当前 model call，再将一条 steer 输入纳入下一次封存请求；不执行被截断响应中的工具调用。
- 工具批次已准入后不因 steer 取消其中工具；等待全部结果提交，再消费一条 steer。批次准入与 steer 接受必须有明确先后关系。
- 复用既有 Thread 队列的持久 owner、操作幂等和实时通知；新增补充输入类型，不另建消息正文副本或第二套投递队列。
- 修正该队列链路的正确性问题：查询不触发恢复派发，原队列记录保留接收时的空闲资格，公开快照统一使用展示投影；目标 Thread 修改成功只传递并采用一次对应范围的权威快照，删除重复读取。
- **BREAKING** 策略修改显式指定 Thread，使用必填的 `expected_thread_revision` 做事务内冲突检查，删除策略请求中的 `expected_snapshot_version`；Session 聚合水位仍用于原聚合通知，不作为单个 Thread 的写入前提。
- **BREAKING** 清理旧投递命名及无效选项：`after_turn` 改为 `after_execution`，`after_interrupt` 改为 `after_execution_interrupt`；删除未接通、实际回退到执行结束的 `after_tool_result`，不将它换名为另一个普通队列工具边界。类型、字段、函数、API、持久记录、浏览器展示设置、UI 和测试全量平移，不保留旧别名。
- `steer` 仅指用户补充当前执行；将终端完成通知链路中误用的 steering 服务、方法、字段和路由改为 completion notification 命名，通知行为不变。
- 保持原 Job／execution／Turn／TurnStream，下一次请求使用新 model_call_id；仅闭合旧模型调用及其 draft，不结束整轮消息流。补充输入独立留存，不合并正文、不修改 Turn root。资格依据真实任务 Turn、活动执行阶段及 Thread 控制权限。没有任务 Turn 的纯派生执行不具备资格。
- 主窗口通过 Composer 现有控制菜单显式提交 steer，普通发送和空输入继续按钮保持原行为；展示已接收与已应用的区别。提交端交接原操作回执，观察端复用有界 Turn 历史同步，不能因从未观察到 pending 而漏掉已接收输入，不新增回执缓存或连接。

## Capabilities

### New Capabilities

- `execution-steering`: 用户补充任务执行时的输入接受、抢占、工具批次边界、身份、错误和客户端交付。

### Modified Capabilities

- `session-fifo-message-delivery`: 区分普通执行调度和真正 steer，统一 execution 队列命名并删除无效工具结果策略；同一 Thread 调度 owner 保持逐条处理和不绕过既有普通队首的约束，同时明确只读查询、展示边界、Thread 版本与修改回执。
- `rollout-checkpoint-storage`: 保存非 root 的用户补充输入及其应用关系，沿原附件 pin 接收／恢复结算；截断输出在后续上下文、恢复和 fork 中继续排除；保持已封存请求和既有 root／execution 身份不变。
- `itemized-rollout-context`: 明确普通 acceptance 与非 root steer 的区别；在原 execution fence 内只纳入已应用补充输入，下一独立执行仍须满足队首策略。
- `turn-message-stream`: 持久接收 steer 后直接唤醒原执行；明确模型局部闭合的事件／快照映射与迟到 delta 隔离，不取消整个 Turn。
- `session-turn-history`: 在原 Turn 内逐条保留补充输入和应用结果，移除合并 steering 合同，保持有界加载。
- `checkpoint-context-branching`: 将新 Turn 准入限定于普通发送；显式 steer 保持原活动 execution，不走 continue/resume 或分支创建。
- `checkpoint-history-loading`: 移除合并 steering Job 的分页合同，复用原 Turn envelope 和正文窗口。
- `extension-connection-management`: 对齐独立执行策略名称，原授权续跑行为不变。
- `background-maintenance`: 对齐终端完成通知名称，原维护周期与清理资格不变。

## Impact

- 后端：用户消息准入与执行队列、Job／Runner、模型调用结算、Graph 的 model→tools 转移、rollout checkpoint／assembly owner。
- API／展示设置：增加 Thread-qualified 的 execution steer 命令及回执；普通提交、任务／runtime source、队列快照、浏览器本地 UI 设置的调度字段／枚举同步改名。默认队列策略仍由原浏览器展示态保存，不迁入 Gateway 配置或提升无关 JSONC 版本。策略修改补全目标 Thread，修改回执与目标范围一致；撤回沿原消息引用解析目标，不增加必填输入。停止业务行为不变。
- 前端：共享 API 类型与生成产物、Composer 控制菜单、调度策略选项及文案、同一 Thread 的队列／执行镜像与流式 draft 收尾。
- 终端完成通知：原 Python／JS 服务、辅助 HTTP 路由、SQLite 状态、装配及测试调用方按原业务链路统一命名；不改变完成通知的投递或触发行为。
- 验证：复用既有受控 HTTP transport 模型流和真实工具入口；不新增本地 SSE 服务，不运行参考仓库测试。
- 适用边界：FIFO 与 revision 按 Thread 隔离；applied 以首次成功封存为准，恢复沿原执行合同。延迟验收引用现有适用预算，不把暖读阈值扩展到写操作或 UI，不另设一套性能门槛。
- 范围限制：活动队列通常在5条以内、一般不超过10条，保持简单读取和遍历；本变更不做队列专项索引、底层摘要查询、锁拆分或容量防御，不改变其完整校验时机。该规模是实际工作负载说明，不是新增硬限制。
- 已完成 Job 的运行对象释放不属于本变更验收，后续另作小切片；本变更不顺带重构历史查询或引入回收框架。
- 实施进度以 tasks.md 的已验证勾选为准；规划完成不表示实现完成。本变更不授权处理正在运行的 dev／release 数据。
