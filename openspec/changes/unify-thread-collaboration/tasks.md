## 1. 共用目标与活动读取

- [x] 1.1 盘点通信、团队、执行控制和恢复消费者。用现有精确 Thread 地址接通目标侧公共操作。会话入口保持 Gateway 路由与主 Thread 绑定，团队入口保持同 Session Backend 和成员／任务绑定。保留实际调用 Thread 和原请求 ID。
- [x] 1.2 从现有执行、队列、Goal、持久任务和后台 owner 组装有界、只读的精确 Thread 摘要。可操作性按实际调用者与任务绑定表达，区分上下文更新、未来创建新 Session 与唤醒当前 Thread。复用定点索引及原回执查询，核验冷读无派发和历史物化。

## 2. 发送与撤回

- [x] 2.1 接通两个入口的普通协作消息和 Steer。工作台和团队工具按成员 Thread 发送。暂停时普通消息仍可入队，立即插话由后端固定首次受理的执行，并按原身份结算重试。保留团队任务派发和回报归属、现有通信因果引用和等待语义。
- [x] 2.2 在目标侧组合现有消息准入和精确 interrupt。尝试提交前冻结待发项、原执行及可重放的打断命令 ID，恢复先查同一控制事实。以该次打断的收敛事实释放原队列项，目标冲突或确定拒绝结清原项。
- [x] 2.3 实现按通信 ID、最新待处理及全部待处理撤回。核对 inbox 回写前的原队列准入，围绕队列领取及 Steer 封存裁决，撤回旧 Steer 候选时让原执行重新准备。固定按目标接受顺序的上界，记录已选批次与逐项结果，沿原操作有界查询，已有等待识别撤回终态。
- [x] 2.4 接通 Agent 工具、Gateway relay 和原有能力协商。按认证主体和实际动作判权，区分转发前拒绝与转发后结果未确认，保留原 send／reply 授权。迁齐提示、协议和策略消费者，检查已验收发布基线并按需在原 owner 补充升级，删除迁齐后重复的编排分支。

## 3. 验收

- [x] 3.1 复用通信和团队集成装具，经真实入口验证本地经 Gateway、远端经现有中继、团队在 Backend 投递。覆盖远端已有普通发送但无控制、准入后撤权、旧目标能力不足、send 和 reply 授权不同、团队退出再入及同 Session 成员互发。保留原主 Thread 寻址和获权子 Thread 的真实发送身份。
- [x] 3.2 复用可控模型流与原故障注入装具，验证 Steer 与撤回后的请求重准备、打断后按原顺序派发及无 Job 撤回终态能结束原等待。覆盖打断已提交但回执未写、队列已接受但 inbox 未回写、普通发送跨升级对账，以及批量撤回期间的新消息。按原回执和队列核验无重复副作用、无误撤回、原历史可读。
- [x] 3.3 用一个带长历史但活动有界、含排队消息和待唤醒任务的目标，在本机真实 Gateway 路径验证至少 20 次暖读完整响应及单独的首次读取。保留规模、请求 ID、原始耗时及 p95/max，核对目标未被激活、空闲无新增轮询。写操作与远端按既有适用预算记录，不以局部计时代表链路。
- [x] 3.4 按受影响范围运行静态检查和定向集成验证，复审是否重复保存业务状态、存在绕过授权的备选路径或不必要的查询分支。只勾选有真实入口证据的项目，并记录未验收范围。

### 验收证据

- 真实产品进程（独立隔离环境）：[团队双向直投和迟到登记](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/team-reauthorization.HzWaNs/output)、[Steer 封存前后和请求重准备](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/steer-reprepare.TF3Ubi/output)、[团队控制、后端重启、v25→v26 和实际子 Thread 身份](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/product-acceptance.FwSVh3/output)。
- [历史活动读原件](../../../out/tests/integration/backend/sessions/test_session_communication_pipeline/runs/run-b073d0c60066/nodes/node-da6c1fc4eea7/artifacts/test_thread_activity_budget_with_history_queue_and_scheduled_wakeup/historical-thread-activity-budget.json)：12 轮、38 个规范 Item、398,271 字节历史且有队列和定时任务；首次 45.13 ms，20 暖读 p95 64.29 ms，max 68.33 ms，业务响应 1,340 B。[冷 Thread 原件](../../../out/tests/integration/backend/sessions/test_session_communication_pipeline/runs/run-b073d0c60066/nodes/node-c541502099b1/artifacts/test_thread_activity_relay_reads_cold_target_without_materializing/cold-thread-activity.json)证明未创建 rollout。不增加常驻连接或轮询。
- [跨 Gateway 权限和完整链路计时原件](../../../out/tests/integration/backend/sessions/test_session_communication_pipeline/runs/run-b073d0c60066/nodes/node-58a3e08b458b/artifacts/run-b073d0c60066/test_remote_collaboration_rechecks_native_policy_after_acceptance/remote-collaboration-policy.json)：真实 Gateway／SSH 中继、目标动态撤权、恢复后原操作对账；故障屏障等待单列。进程位于同一 Linux 主机，模型用可控协议回放；不等同于跨物理主机测时、旧发行安装包验收或修改现有 dev 用户数据。
- [版本混用](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/old-handshake-product.WHC7Ss/output)：在真实目标 Gateway 仅替换握手声明，普通 Agent 发送和等待跑通真实 Backend；新打断操作按稳定能力码拒绝且未写入目标 inbox。
- [最终队列与团队竞态回归](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/final-team-and-shard.s66j39/output)：覆盖批次／消息撞同一原锁分片、批量选择后新增消息、最新撤回重试、跨 Thread 不披露，以及团队成员重登时旧撤回／打断不能提交。撤回只存操作范围和结果，领取、封存与终态仍由既有 owner 裁决。
- [定向单测](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/delivery-unit.8MHeyB/output) 332 通过；[严格 OpenSpec 校验](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/delivery-static.gx4ZrR/validate.output)和 `git diff --check` 通过。Ruff 的 6 条既有诊断与 [HEAD 对照](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/delivery-static.gx4ZrR/ruff-raw-line-diff.output)仅行号偏移；较广测试的既有失败见[未修改源码的基线复现](../../../out/tests/temp/2026/12/06/unify-thread-collaboration/artifacts/baseline-diagnostics.3jhjE8/output)。
