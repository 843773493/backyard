## 1. Rollout 终态与恢复

- [x] 1.1 在原 Rollout owner 补齐同视图的精确 Turn、最近相关执行和终态查询，迁齐失败重试的热态与冷态入口，删除 Job 列表和 Trace 回退。验证同一 Turn 先失败后成功、Trace 缺失、当前视图变化和冲突时的无副作用拒绝。
- [x] 1.2 核对支持的发布基线、Trace 审计与现有启动预检。用原目录、准入、队列和终态确定恢复集合，把诊断校验放回原 owner，保留当前身份冲突的写前拒绝、claim、暂停、打断和消息流补齐。迁齐启动恢复的端口和测试并删除 Job 归属的历史 Trace 全量读取。
- [x] 1.3 用真实启动恢复及重试入口覆盖有大量已结历史的工作区、未闭合流、已持久终态和明确无法恢复的执行，记录诊断正文及权威记录的实际读取范围和原回执。
  - `startup-and-failed-replay-real-07.log` 20 项通过。`startup-read-scope-08.log` 4 项通过，2,048 条历史 Trace 的失败恢复读取 0 次诊断正文，只取 1 个队列快照（0 条活动记录），沿原提交 ID 补齐终态和失败原因。

## 2. 调度收敛与任务接力

- [x] 2.1 由既有调度 owner 接收 Goal 和持久任务的接力决定，沿原 Thread 流结算收敛。迁齐热态、取消、停机、后继实际准入和断线补读消费者，删除任务模块独立发布 Transcript 收敛的入口。
  - `settlement-cancel-dispatch-28.log` 四项通过，包含启动通知在途时停机、已提交终态之后的后继派发失败与重连补读。工作台双端证据仍按 2.3 验收。
- [x] 2.2 保留 Job 启动时同步冻结任务归属，把终态后的任务枚举、派发和通知交给现有 worker。通用状态唤醒消费公开业务关联，持久任务 owner 解释并核对自身 revision／资格，移除通用唤醒中的持久任务元数据分支。
  - `task-scheduling-11.log` 55 项覆盖调度与接力。`settlement-execution-events-restart-26.log` 验证终态已提交但任务尚未读取时，硬重启按原提交继续结算。
- [x] 2.3 复用真实 Job 与工作台集成验证无接力、暂停门保留排队输入、接力获准入、接力被拒绝或失败、解锁后快速接力、两个 Thread 并行及重连。核对 Job 终态和调度收敛的独立可读性、原提示时机和重复事件。
  - 调度和终态见 `task-scheduling-11.log`、`settlement-cancel-dispatch-28.log`、`settlement-execution-events-restart-26.log`；双端显示见 `two-gateway-transcript-33.log`。`parallel-thread-40.log` 验证同会话两个 Thread 的队列、上下文和附件隔离及重启恢复，待发输入经原队列回执读取。

## 3. 精确 Thread 操作与资源捕获

- [x] 3.1 用 Job owner 的精确活动执行结果替换打断入口的 Job 枚举和状态筛选。迁齐精确与会话入口的调用方，验证目标结束、后继领取竞争以及 sibling 隔离。对触及的目录、选择和生命周期调用使用对应 owner 的公开操作，沿原归档和写入临界区核对。
- [x] 3.2 在组合根接通公共资源装配。保留 MCP 发布与调用绑定的原子性，由 MCP owner 核验其版本和权限，删除通用 Thread runtime 对 MCP 私有装配细节的依赖。与团队变更共用一次注册和激活入口。
  - 组合根持 MCP publication 锁并安装捕获校验，向运行时交付已装配视图。实际编译、目录发布切换及 Skill 原代发布和释放三项通过，见 `resource-publication-29.log`。
- [x] 3.3 验证真实模型请求在 MCP 目录或权限切换时冻结匹配快照，旧调用按原合同结算。验证无 MCP 绑定时 Skill 与团队来源可通过同一装配发布、冻结和释放。
  - `resource-publication-29.log` 和 `resource-sealed-disabling-32.log` 覆盖 MCP 目录、权限切换和旧调用结算；`resource-team-skill-freezing-37.log` 的两项通过覆盖无 MCP 服务成员时 Skill／团队版本发布、真实请求采用、运行代关闭后停止接收更新，以及旧请求保持冻结。

## 4. 交付验证

- [x] 4.1 复用现有真实 Gateway／Workbench 入口验证精确 Thread 控制及状态可见性。按既有预算和采样规则验收本次触及的普通暖读，从发起计到客户端解码完整响应，记录数据规模、原始样本、request_id 和未验证范围。 [交互延迟预算](../../specs/interactive-latency-budgets/spec.md)
  - `two-gateway-control-latency-35.log` 的真实双 Gateway／双 Workbench 浏览器场景通过。重启后精确读取同一暂停 Thread 及原 Execution；20 次暖读均返回 462 字节，p95 123.3 ms，最大 124.1 ms。`thread-control-latency.json` 保留原始读数、目标和 request_id；样本为一个暂停 Thread、0 条待处理 Steer，覆盖 Chromium 和当前 Linux 测试环境。
- [x] 4.2 对照设计表确认团队、调试停止和本地命名分别由关联变更承接。复查每个已迁切片的原 owner、幂等、查询范围和退役消费方，运行相关静态检查及 OpenSpec strict 校验。
  - 团队由 Session 协作事务与公共 CSM 承接；调试注册为资源停止参与者，会话命名接到原提交和 fork 发布回调。已复核 Rollout 精确读取、Job 精确打断、调度结算及资源发布的入口和复验记录。`ownership-review-43.log` 保留定向 Ruff、差异检查及两个 OpenSpec strict 结果。
- [x] 4.3 迁齐 Steer 提交、受理和回执读取的内部命名，以及 Goal 控制版本资格和无工具收尾标志。复用原 Steer 收据与 Goal 旧请求被拒用例核对边界，保持现有请求、状态字段和权限规则。
  - `steer-goal-contract-09.log` 10 项通过，覆盖暂停或重启后的同身份 Steer 回执，以及旧 Goal 请求在暂停、替换和清除后的拒绝。
