## MODIFIED Requirements

### Requirement: 跨存储中断沿已有启动恢复补齐终态镜像

现有 Job 启动恢复入口 SHALL 在决定恢复、标记丢失、收口工具和记录 Trace 前，以原精确 admission／execution 读取已提交终态。已提交成功、失败或取消／中断的执行 SHALL 沿原 owner 收尾队列／claim，按该结果补齐缺失的消息流终态，不重新恢复为活动 Job、不重放工具、不追加固定 execution_lost Trace。终态写入端口表示已处理的布尔结果 MUST NOT 被当成“本次确实写入了 execution_lost”。仅无已提交终态且原 checkpoint 恢复不成立时才走原丢失分支。Job 与消息流恢复 SHALL 复用同一原终态读取端口，不新增恢复缓存、协调服务或历史全扫描。

启动恢复 SHALL 从权威目录发现目标，并以各 Thread 的原准入、队列及持久终态确定恢复集合和 Job 归属。活跃记录身份冲突 MUST 在写入恢复结果前明确报告。正常恢复 MUST NOT 通过全量解析历史 Trace 建立 Job 归属或判断终态。Trace 诊断及审计仍由原 owner 提供，发布版本的必要格式校验沿已支持的升级或启动预检边界执行。

已有启动恢复 SHALL 对其原集合内未闭合流，按精确 SessionThread／Turn／execution 查询原 convergence 终态，优先用已提交结果补齐镜像，不把已知业务失败改成固定 execution_lost。恢复 SHALL 复用原 writer 及 execution／terminal commit 派生的稳定事件身份，同一提交重复恢复不得增加终态事件或重放业务执行；原 resumed job 跳过规则保持。没有已提交终态时 SHALL 沿原执行恢复／execution_lost 判定，不从 attempt、日志或当前配置补造原因。普通 snapshot／历史查询 SHALL 保持只读，不负责补写。

同一 terminal commit 的镜像内容冲突 SHALL 明确报告一致性错误。原 owner 合法产生 execution_lost 到 cancelled／interrupted 的后续修正时 SHALL 保留原提交和仍保留的旧快照，经原 writer／控制事件路径交付当前结果，MUST NOT 当作同一提交损坏或用旧 event_id 写入不同内容。修正不得重复业务执行、首次完成通知或改变 first-end 分页／订阅顺序；启动恢复原集合内待交付的修正 SHALL 复用同一读取及幂等路径，不另扫全历史。系统 MUST NOT 为此新增 outbox、恢复队列、常驻协调服务或轮询。

#### Scenario: 已结束 Job 在消息流闭合前重启
- **WHEN** execution 的成功、失败或取消／中断终态已提交，Job 收尾或消息流尚未完成时进程重启
- **THEN** 真实启动恢复入口先消费该结果，队列／claim 正常收尾，Job 不恢复执行，Trace 不新增相矛盾的 execution_lost，消息流和历史保留该终态；成功结果不带 failure

#### Scenario: rollout 已提交但消息流尚未闭合
- **WHEN** rollout 失败终态提交后、消息流终态写入前进程中断，随后执行已有启动恢复
- **THEN** 未闭合流按原提交补齐同一失败原因及归属，恢复快照与历史一致，不用 execution_lost 替换已知原因

#### Scenario: rollout 提交前进程中断
- **WHEN** 异常已发生但 rollout 终态事务未提交，进程中断且原恢复无法恢复执行
- **THEN** 沿原规则判定 execution_lost，不把未持久异常或较早 attempt 失败伪造成已确认的业务失败

#### Scenario: 重复执行启动恢复
- **WHEN** 同一 execution 已按终态提交补齐镜像，再次运行已有启动恢复
- **THEN** 不新增终态事件，不重复业务执行，已闭合流保持原事件身份及原因
- **AND** 已完整交接且无需检查修正时，仅按登记格式核对该流应保留的文件，读取时再校验过程正文。内存展示不要求过程文件。后续回收仍核对原执行终态，不触发 Rollout 升级

#### Scenario: 原 owner 确认后续控制修正
- **WHEN** 原 execution_lost 提交后，owner 按原规则提交 cancelled／interrupted 修正
- **THEN** 仍保留的旧快照维持原结果，当前投影显示已确认修正，不报同一提交内容冲突、不重写旧事件，不重复执行或首次完成通知，原 first-end 游标顺序不变

#### Scenario: 历史 Trace 与当前恢复范围分离

- **WHEN** 工作区同时有大量已结束的诊断历史和一个有待恢复的活动 Thread
- **THEN** 恢复沿当前权威记录裁决该 Thread 的原执行和消息流，无需全量读取历史 Trace 正文

#### Scenario: 活跃队列与原准入身份冲突

- **WHEN** 启动恢复发现活跃队列记录与原准入的执行归属冲突
- **THEN** 明确报告冲突，并在写入该恢复结果前拒绝处理

## ADDED Requirements

### Requirement: Thread 调度收敛由原调度结果决定

执行终态和 Thread 调度收敛 SHALL 分别按原执行及原 Thread 的身份公开。调度 owner MUST 仅在原调度结果确认未直接派发后继、同一调度边界内的既有接力均已结算且没有后继实际获准入时，沿原 Thread 实时流发布 `transcript.settled`。因原暂停门未派发的输入 SHALL 保留在原队列，收敛事件不改变其状态。Goal 与持久任务 SHALL 通过现有调度边界提交各自的接力决定。业务终态已提交时 MUST 可独立读取，后续任务的处理失败或停机不得修改原终态或冒充已经接力。沿原停机和故障合同结算未完成接力。

已获准入的后继执行继续沿原队列和流交付。调度信号保持精确 Thread 范围和原断线补读、去重及工作台阅读状态规则。普通控制快照读取以完整业务响应为计时终点，按既有交互预算验收。

#### Scenario: 已结束但下一项接力尚未决

- **WHEN** Job 已提交成功终态，目标 Thread 有任务在同一边界上判断是否接力
- **THEN** 原终态及时可读。接力实际获准入时继续后继活动；无接力、接力经原 owner 明确拒绝或已按原合同失败结算且没有后继时，才交付本 Thread 的调度收敛事实

#### Scenario: 任务旁路缓慢且其它 Thread 仍可运行

- **WHEN** 某 Thread 的任务后续对账缓慢，另一个 Thread 同时结束且没有接力
- **THEN** 两个原执行终态都可读取，后者按其实际调度结果独立收敛，任务后续对账不会持有原 Job 事件发布锁阻挡其终态
