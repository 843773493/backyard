# 目录用途

存放跨 Session 与同 Session 团队通信的目标侧编排。唯一 InboxAdmissionWorker 按持久状态索引恢复未结算的收件。普通发送与引导以原 admission 身份提交给目标 Thread，由原队列在领取和实际采用时提供执行归属。跨 Session 经 Gateway，团队内直接进入所属 Backend。

## 按职责查找

```text
communication/
├── service.py                 发送、Thread 活动、引导／撤回与生命周期入口
├── inbox_admission_worker.py  恢复未结算收件、核对 Thread 输入回执并结清租约
├── reply_obligation.py        按原通信身份生成回复说明及校验成功回执
├── observation_service.py      冷读分页、wait deadline、目标观察与清理恢复编排
├── observation_cursor.py       冷观察游标的认证编码、结构校验与期限检查
└── observation_persistence.py 观察/page identity、lease 状态迁移与 gate 内失败事实提交
```

`observation_service.py` 只编排查询、远端传输和恢复；游标加解密与格式校验集中在 `observation_cursor.py`，持久 identity、lease 转换及同 Session gate 内的失败记录集中在 `observation_persistence.py`，通过 `SessionControlStore` 的 owner 方法读写，不直接实现 SQLite schema。拆分后的模块仍属于同一 observation 链路，不能复制一套 store 或提供旧 helper 转发层。

# 可修改内容

- 通信服务持有消费任务和 Session 锁。InboxAdmissionWorker 按原 claim 恢复，逐条交付收件结算结果，轮末汇总失败。
- `SessionCommunicationService._submit_inbox` 通过 RuntimeSourceDispatcher 将普通发送和引导提交给同一个 Thread 输入 owner。
- 冷读 binding lookup 与 durable observation 的编排；acceptance 与精确 Thread 候选恢复驱动同一 worker。
- observation/page 的冻结、同调用重试、ordinal 冲突、期限清理以及生产删除 drain/隔离原记录恢复接线；持久读写仍委托原 store owner，删除定位仍委托原 catalog journal。

# 不可修改内容

- 不扫目录、不依赖内存 future、不成为第二 ContextStore writer。
- 不直接读写 SQLite schema；持久 owner 是 SessionControlStore。
- 不直接追加 canonical item 或写 ContextStore；目标 execution 的准入只委托已有唯一 owner。
- read/wait 不创建或修补 inbox，不驱动 worker，不物化或唤醒目标 runtime。

# 规范

- 短 claim → 释放 Session gate → 提交 Thread 输入 → 以原回执结算收件 lease。不得锁内重入准入 owner，也不得同时持有 source 与 target 两个 Session gate。
- claim 由 store 单事务闸门保证。跨库阶段按原 admission 和 payload hash 恢复。失败保留 target_accepted 可恢复事实并显式上报。
- 直接提交冻结的 inbox 投影，以 admission_id 和 payload_hash 核对回执。收件受理时可以尚无 Job，实际执行归属从 Thread 队列读取。
- 显式本地回报在可能撤回时保留来源候选。收件结束、队列采用和撤回依据原准入 ID 按项复核，不能依赖收件记录具有 Job ID。
- 观察到期按工作区最早期限取回 Session，只读本轮到期项。在 Session 写入门下登记与复核期限，等待原持有者时释放写入门。
- 首次观察、重试、删除终结和期限清理使用同一冻结身份；过期明确返回原错误闭集，cursor 认证失败的 API/工具结果不披露内部解析细节。恢复不派生新观察或打开目标 runtime。
