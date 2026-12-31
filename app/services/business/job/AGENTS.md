# 目录用途

本目录维护 Job 状态规则、精确 Session/thread 调度队列和待处理请求业务状态。

## 职责树与调用链

```text
Job业务
├── 执行与状态
│   ├── service.py                    Job准入、执行调度与生命周期协调
│   ├── input_admission.py            acceptance/Job登记与上下文修改的Thread临界区
│   ├── runtime_state.py              单个Job的运行时状态与执行句柄
│   └── lifecycle.py                  状态转换规则与允许状态集合
├── 用户控制
│   └── control_service.py            pause/resume/cancel与活动槽收尾
└── 待处理消息
    ├── pending_request_service.py     待处理查询、修改与持久执行队列协调
    ├── pending_request_controller.py  DTO投影及队列状态操作
    └── pending_queue.py               持久调度顺序的内存镜像
```

执行链从 `service.py` 开始，队列状态转换统一经过 `lifecycle.py`；用户控制由
`control_service.py` 协调执行任务和活动槽。待处理消息由
`pending_request_service.py` 串联 `pending_request_controller.py`、内存 `pending_queue` 与注入的
`execution_queue` 编排端口。`ExecutionQueueProtocol` 负责持久执行记录的读取、领取和状态更新，实际写入仍归 rollout owner。队列按 `(session_id, thread_id)` 保持各 Thread 的权威调度顺序，Session
级查询、删除与清空再聚合全部 thread。

# 可修改内容

- Job 状态模型与调度规则。
- 普通用户消息重排与取消的业务语义。
- 待处理请求的持久化协调逻辑。

# 不可修改内容

- 不在此处实现 HTTP API、页面状态或 Gateway 路由。
- 不直接依赖 infrastructure 层的具体实现。

# 规范

- 同一 `(session_id, thread_id)` 最多只能有一个 active Job；同 Session 的不同 thread 可以并行，parent 等待 child 不得占用 child 的执行槽。
- 来源优先级决定新项默认插入位置；领取和展示使用 rollout 保存的普通顺序。显式重排只移动当前版本具备调序资格的项，不抢占活动执行。显式继续丢失的原执行仍先于保留输入。后台请求启动前经注入的任务 owner 核对控制状态；失效时复用取消收尾，不能绕过队列另起执行。
- 终端完成通知是独立的已接受执行；前序 Job 失败或超时只交还执行槽，不按消息类型批量丢弃通知。显式停止、删除和来源 owner 的控制仍沿各自入口执行。
- 队列、active 槽、幂等准入和恢复保持精确 thread 归属；会话查询、删除和排空仍聚合该 Session 的全部 thread。
- `active_thread_execution_admission` 定位精确 Thread 当前仍可接收控制的驻留执行。停止由原 owner 绑定这次操作的执行身份；引导只借该身份唤醒模型，后续采用资格仍由 Thread 输入 owner 裁决。
- 队列版本由 rollout SQLite owner 发布；Session 聚合版本只用于既有聚合查询，重排必须使用精确 Thread 的 revision CAS。`JobPendingQueue` 只维护镜像；`QueueEntry` 只承载单条消息状态，位置理由只在对应 thread 队首变动时更新。
- 单次恢复沿用持久队列同次读取的不可变记录与版本；只有未知 Job 经原 canonical reader 读取正文，已有 Job 核对完整身份并复用输入。领取及启动仍由原 owner 校验并提交，提交后才刷新发布版本，不跨请求缓存快照。
- 持久化能力通过 abstractions 协议注入。
- 调度状态只保留查询、控制和准入所需字段，不缓存最终回复正文；完整回复沿原消息历史和Session Trace读取，JobExecutionService的完成事件仍携带原结果。
- 所有队列状态变更必须在调度锁内完成。
- 独立开轮的用户队首在领取前用原操作身份准备模型方案、凭据和 Agent，冷却查询与装配共用启动预算，等待期间不持调度锁、Thread 输入锁或 Session 写锁。撤回、调序及时返回，旧准备不得消费新队首。准备失败由持久队列在事务中核对原队首和前序执行边界后暂停，继续时重新准备。领取后交给原执行和终态流程，不能依据 Checkpoint 是否存在退回输入。
- 原队列确认未直接派发后继时，Job owner 等待任务 worker 给出接力决定，并核对同一结束 Job 和活动槽后沿原 Thread 实时流发布调度收敛。Job 终态无需等待接力决定。
- 用户暂停沿 `control_service.py` 的精确 Thread 门关闭后续推进，活动执行共享同一个 `ExecutionPause`；进程内继续原任务。暂停意图由 rollout execution queue owner 持久化，重启先恢复门；原执行丢失时，显式继续经原 runtime source 准入创建 internal execution，并先于保留的排队输入推进，不盲重放旧工具。控制快照的 execution_id 取原 durable queue admission，不能从用户 Turn identity 推造。继续时同时核对观察到的 execution_id（可为空）与 pause_id；空闲时再次暂停也要拒绝上一次的继续。停止须先结算执行；keep 策略仅保留用户排队输入并保持暂停，内部待执行任务一并取消；continue 策略保留队列并释放暂停门，discard 或删除也释放门。运行时关闭保留暂停 Thread 的排队输入，将被迫结束的活动执行结算为 execution_lost。
- bootstrap 的精确 Thread Job 摘要由外层 Session 读准入保护，rollout 在同一只读快照查询版本、数量和有限引用；已准入历史允许在 catalog deleting 后、原 guard 释放前完成。
- 恢复始终刷新 SQLite 权威队列的内存投影，不能用已装载标志忽略新 acceptance；刷新不得替换原 active Job、claim 或 task。取队首、落盘及创建任务按精确 thread 串行；硬错误重试沿用原活动槽和 Job，不能重放已启动 sibling。
- 没有运行任务体的取消共用收尾：canonical 取消成功后才发布内存终态、事件并唤醒原 thread 的 FIFO；落盘硬错误保留 cancelling 和原活动槽，允许原 Job 重试。
- 关闭在撤销新准入后，通过原准备计数排空消息上传、线程提交和Job登记，再取得取消快照；Session删除共用同一等待主体。等待不持调度锁、不取消原调用，尚未排空时保留原存储及生命周期owner。
- 准备计数的登记与排空检查在原调度锁内，归还计数及唤醒则在同一事件循环同步完成，不等待锁或创建清理任务，避免重复取消留下无人持有的计数；归还不修改队列或Job状态。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

- 活任务取消终态写入失败保留 cancelling、原 task 错误与活动槽；控制/排空透传错误，重试沿原 Job 收尾。批量排空先结算其它项及快照，再报告错误；未提交终态不唤醒 FIFO。
