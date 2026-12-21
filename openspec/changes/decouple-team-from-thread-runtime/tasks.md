## 1. 团队来源接入 CSM

- [x] 1.1 核对团队来源的发布、观察、封存、回放和历史摘要消费者，以及支持的发布基线和持久数据依赖。记录现有 `turn` 和 `model_call` 行为。
  - 协作账本提交后先发布不可用投影，目标投递完成后才开放 Registry 的成员和任务两个 facet。默认在 Execution 首次领取冻结，`model_call` 只在下一次安全请求准备重新捕获；旧请求仍读取自身 activation 与封存正文。
  - 当前专用投递在 rollout SQLite 写入 `team_source_observations` 并在保存 activation 时校验；请求准备临时生成 `team-source:*`，历史摘要与回放已读取原封存引用、正文及应用顺序。发布登记 `refs/backyard/releases/` 为空；既有观察表仍是 v27→v28 有序迁移的输入，不依据开发样本删改旧迁移。
- [x] 1.2 将团队成员、任务和目标撤回接入公共的来源登记、版本交付和激活装配，保留原目标、权限范围、来源身份、就绪条件和激活配置。
- [x] 1.3 迁齐请求准备、Seal 和冻结历史读取，移除 `team_resource_subscriber`、团队专用观察写入与检查、临时来源组批。若支持的发布基线需要持久数据迁移，沿相应 owner 验证转换及历史可读性。
- [x] 1.4 复用真实执行与 CSM 集成装具验证排队后首次领取、同一 Turn 多次模型调用、`model_call` 更新、退出撤回、重复版本和提交后中断恢复。检查实际模型请求和历史回读保持冻结版本与正文，单纯状态更新不唤醒 Thread。
  - `team-context-09.log` 的 35 项通过保留原注册、冻结与恢复证据，另两项测试分别迁齐继续执行的身份计算和当前 Workspace 配置结构后，`team-context-10.log` 2 项通过。并行 Skill 工具场景核对真实模型请求、冻结的团队任务来源和历史回读。

## 2. 委派创建和协作控制

- [x] 2.1 由 Session 协作用例在原事务中编排 Thread 与成员记录的 prepare、publish、abort。通用 Thread 创建代码只写入自身事实，由协作 owner 写入成员与交付记录。普通 fork 走原 Thread 创建入口。
  - `creation-owner-31.log` 的 315 项通过。故障注入覆盖 Thread、成员和账本 revision 已写入、投递尚未提交时的整体回滚。普通 fork 仍走同一 Thread 准入、目录和发布流程。
- [x] 2.2 迁齐团队发送、Steer、打断及任务控制的调用方。协作 owner 复核权限与原登记身份，Thread 执行 owner 通过现有准入和回执结算。移除已迁链路的团队特判及多余入口。
  - `collaboration-real-32.log` 覆盖暂停期排队和复用原 Steer 回执、退队后拒绝执行原排队输入；`collaboration-controls-and-retry-33.log` 的控制场景通过，覆盖打断提交时的登记复核。
- [x] 2.3 复用真实发布及协作集成场景验证成功创建、事务回滚、原身份重试、成员退队再加入时拒绝旧操作，以及普通对话、排队、插话和归档保持原行为。
  - `team-admission-15.log` 中 H1 发布与双向通信用例通过，覆盖成员退出再加入时拒绝旧登记。原身份恢复见 `team-cold-recovery-29.log`，事务回滚见 `creation-owner-31.log`，暂停排队、插话、归档和并行输入见 `collaboration-real-32.log`、`collaboration-retry-and-archive-36.log` 和 `parallel-thread-40.log`。

- [x] 2.4 由原工具能力装配解析团队工具及冻结资格，迁齐 Runner、执行代、Agent 工厂和管理目录，移除通用执行入口的团队工具开关透传。核对原权限及冻结目录仍一致。
  - 历史验收 `team-tool-catalog-real-06.log` 覆盖了移除 Runner 开关时的冻结与重放。
- [x] 2.6 移除 Workspace 运行模式，将团队工具接入默认可发现的独立扩展组。验证默认发现、信封调用、工具策略关闭与恢复，以及 R03 和原请求冻结。
  - 真实运行时集成覆盖默认配置下按任务搜索、创建团队、成员委派与回报、关闭后拒绝执行，以及策略关闭与恢复后的 R03 和旧请求逐字节重放。
  - 以用户确认的 0.0.76（`4123da12d`）生成 v6 active、pending 和显式父来源，经真实 `configs.backyard initialize` 验证只读预检、原件备份和 v7 恢复。两个快照各自保留 `max_steps` 31／37，第二次初始化不重复迁移。定向测试验证显式回退保留原件和恢复方向。
- [x] 2.5 由委派和通信 owner 提供已解析的回报与回复义务，接管终态投递及恢复。复用真实委派与跨会话入口核对原义务触发条件、目标、失败原因及唤醒策略。模拟投递中断后按原操作身份重试，验证接收方只接受一次，并确认普通 Thread 无额外义务。
  - `obligation-port-unit-24.log` 验证义务解析和普通执行；`communication-reply-real-17.log` 验证跨会话回信；`team-cold-recovery-29.log` 验证硬重启后沿原委派回报身份结算及唯一模型请求。收据和任务绑定分别在投递中断后按原身份恢复，见 `collaboration-retry-and-archive-36.log`。

## 3. 交付验证

- [x] 3.1 复用既有团队完整 Workbench 场景验证创建或加入成员、团队消息、退出及上下文历史读取。抽样记录普通团队摘要从请求开始到完整响应、会话打开到正确 Composer 可操作的耗时，沿用现有预算，保存数据规模、原始样本、p95、最大值、request_id 和未验证范围。
  - `team-workbench-matrix-38.log` 的真实 Linux Chromium 场景通过。团队摘要含一个团队和一个成员，20 次均返回 1101 字节，p95 284.8 ms，最大 589.8 ms。实际打开到正确 Composer 可输入为 1028.3 ms。`basic-chat-tool-loop-result.json` 保留原始样本及 request_id。
- [x] 3.2 检索生产入口、消费者和测试，确认新增团队来源只需修改团队侧，通用 Thread 与 CSM 无团队专用分支。复审重复状态、校验和持久化，更新受影响的目录指引，运行相关静态检查和 OpenSpec strict 校验。
  - 通用 Runner 收已解析义务，CSM 收公开来源；新 Rollout 库不再创建团队观察表，当前启动不依赖它。已存在的表保留给历史，v27→v28 步骤保留原合同。`legacy-and-creation-final-42.log` 293 项通过，含新库及旧团队观察回执迁移、协作事务与 Thread 创建。`ownership-review-43.log` 定向静态检查通过。
