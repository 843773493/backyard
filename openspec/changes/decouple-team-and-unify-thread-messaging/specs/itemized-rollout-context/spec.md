## ADDED Requirements

### Requirement: 主 Thread 和子 Thread 共用创建能力并由 Session 索引归属

每个 Session SHALL 在创建时登记唯一主 Thread 作为 Session 默认入口。主 Thread 与任何已发布的子 Thread SHALL 依据同一创建能力在所属 Session 内创建新的 durable 子 Thread。子 Thread 只进入原 Session 的权威 Thread 目录，Workspace 会话导航不为其建立节点。直接打开、授权搜索及会话内列表使用原 Thread 身份。委派和 fork 的来源关系不改变目录归属、队列或删除范围。消息、任务执行、历史、CSM 及归档删除沿共同运行合同，保留已有 Session 默认入口与 Goal 的产品边界。

#### Scenario: 普通子 Thread 再委派

- **WHEN** 未启用团队贡献的 Workspace 中，主 Thread 创建子 Thread，子 Thread 再创建一个执行独立任务的 Thread
- **THEN** 两次创建都使用同一发布和初始执行合同，Session 导航仍只有原 Session，两个子 Thread 可从所属 Thread 列表或精确地址访问，目录归属不随委派链加深

## MODIFIED Requirements

### Requirement: Thread 后台任务与邮箱按稳定身份持久恢复

后台任务和邮箱 MUST 归属于精确的 `(session_id, thread_id)`，不得只用 Session、可复用的 Agent 名称或内存对象作为 owner。可由 Agent 工具启动的后台任务 MUST 具有版本化 typed 恢复描述和 checkpoint handler；缺少该恢复能力时，任务 MUST 在接受前明确失败。任务创建 MUST 先持久化稳定 `task_id`、handler 及版本、输入身份、状态和初始 checkpoint，再向调用方确认；checkpoint MUST 记录可恢复的 typed 进度与外部操作幂等身份，不得序列化 Python 协程、进程句柄或 compiled graph。backend 重启后 MUST 按最近已提交 checkpoint 恢复同一任务。活动任务的 Thread lease 在任务进入已核实终态或安全挂起状态前 MUST 阻止 Thread idle unload。恢复时若无法确认外部副作用是否已经发生，owner MUST 暴露 `reconcile_required` 并停止自动重放；已有数据缺少可用 handler 或 checkpoint 时 MUST 明确报告中断/待恢复状态，不得伪报成功或静默丢弃。

后台任务和邮箱的权威读写 MUST 复用现有 SessionControlStore 与同一 Session 的 `session-control.sqlite`，按精确 Thread identity 分区并由权威 catalog/resolver 定位。运行时注册表 MUST 只持执行句柄和已提交事实镜像。后台任务可保留原发起 Agent 身份，用于原任务的执行资格及权限核验。任务 descriptor、初始 checkpoint 和既有 operation owner 的任务 lease MUST 在同一写事务中创建或恢复；提交前崩溃 MUST 不留下孤立 lease 或部分任务，不能用另一套恢复记录补偿分离提交。旧 `background_tasks.json` 与无持久 owner 注入的内存 emit 旁路 MUST 物理下线，不保双读、双写或旧数据迁移。现有时间任务 MUST 使用版本化 typed step handler，在同一 SQLite 写事务中提交输出 mailbox 消息及任务 checkpoint；失败 MUST 不留下部分已提交事实，外部执行 MUST NOT 持有数据库事务或 lifecycle gate。

所有信箱消息 MUST 统一按 `(session_id, thread_id)` 收件、读取和消费，写入、读取游标和消费范围均不按 `agent_id` 分区。目标 Thread 更换 Agent 后，当前获授权的执行仍可读取该 Thread 的未消费消息。MCP 连接结果按这个规则收件，自动续跑仍经原执行入口核验原 Agent、继续意图及当前权限。

每个 Thread 的 mailbox MUST 保存在该 Thread 的 durable storage owner 中，并由稳定 `message_id`、精确 Thread owner、来源身份、顺序、内容和消费状态组成；存储位置 MUST 通过权威 Session/Thread catalog 与统一 resolver 定位。发送只有在消息已持久接收后才可确认；相同 identity/相同内容的重试 MUST 返回同一消息，不同内容 MUST 明确冲突。目标 Thread 只有在其 checkpoint 或等价的原子消费记录已提交该 `message_id` 后才可确认消费；checkpoint 未提交时允许以同一 identity 重投，已提交时不得再次应用该消息。任务输出和 mailbox 写入之间的崩溃恢复 MUST 复用同一 message identity，不能产生重复逻辑消息。冷 Thread 的任务和 mailbox 读取 MUST 不加载 Agent graph；实际执行或消费消息 MUST 经该 Thread 的 execution admission 创建/恢复唯一 runtime generation，不得回退到 main thread 或向旧 generation 写入。

收集工具返回冻结 batch MUST NOT 提前确认消费。消费 ack MUST 由真实 canonical ToolResult 提交触发；提交后、ack 前崩溃的恢复 MUST 通过既有 canonical SQL locator 与冻结的精确 Thread/model-call/tool-call identity证明提交，随后补齐同一消费 identity 的 ack。未提交结果 MUST 保留原 batch 和可重试状态；不得根据工具返回正文、内存返回值或当前最新 ToolResult 猜测已提交。未知外部效果的资源 `reconcile` 动作 MUST 只调用原注册 handler 的 typed 核实入口；未确认时保留原恢复证据和 lease 阻断，确认后沿原 identity/checkpoint 收敛，不得盲重放普通 step 或删除待核实记录。

#### Scenario: 任务创建在确认前已进入持久记录

- **WHEN** Agent 工具请求在 Thread 中启动可恢复后台任务
- **THEN** 系统先提交该 Thread 的 `task_id`、handler 版本、输入身份和初始 checkpoint，再返回任务 identity；同一创建请求重试返回同一任务，不同输入不得复用原 identity

#### Scenario: 创建 lease 后、descriptor 写入前进程退出

- **WHEN** 独立进程在同一创建事务内写入任务 lease 后、写入 descriptor 前退出，随后重开持久存储
- **THEN** 未提交的 lease 和任务均不存在；重试沿原稳定 identity 原子创建完整任务，不保孤立 lease 或新增补偿恢复权威

#### Scenario: 进程重启后从已提交 checkpoint 恢复任务

- **WHEN** backend 在可恢复任务运行期间退出，随后使用同一工作区重新启动
- **THEN** owner 按原 `(session_id, thread_id, task_id)` 和最后已提交 checkpoint 恢复任务，不重复创建任务，也不需要恢复旧协程或 compiled graph

#### Scenario: 外部副作用结果未知时停止重放

- **WHEN** backend 在外部操作已发出但结果尚未核实的窗口崩溃
- **THEN** 任务进入可见的 `reconcile_required` 状态并保留原 operation identity；owner 在核实之前不得重发可能造成重复副作用的操作

#### Scenario: mailbox 消息在 Thread runtime cold 时仍可读取

- **WHEN** 用户或后台任务查询一个 cold Thread 的邮箱
- **THEN** 系统按持久 Thread owner 返回已提交消息和消费状态，不创建模型 client、工具实例、compiled graph 或可写 runtime

#### Scenario: 换 Agent 后继续读取同一 Thread 的信箱

- **WHEN** 同一 Thread 收到协作消息、定时后台任务输出及 MCP 连接结果，随后更换 Agent 并重启，另一个 Thread 使用相同的新 Agent
- **THEN** 目标 Thread 中当前获授权的执行能消费这三类尚未消费的消息。另一个 Thread 的信箱不会返回这些消息。既有消费回执仍有效，MCP 自动续跑不会因消息可读而改由新 Agent 执行

#### Scenario: 消息消费与 checkpoint 提交之间崩溃

- **WHEN** Thread 收到一条消息后，在 checkpoint/消费记录提交前崩溃，并在恢复后重试同一消息
- **THEN** 邮箱以同一 `message_id` 重新投递；checkpoint 提交后该消息被标记已消费，后续恢复不会将它作为新消息再次应用

#### Scenario: canonical ToolResult 已提交、消费 ack 前进程退出

- **WHEN** 真实 CanonicalItemSink 提交收集工具的 ToolResult 后、通知邮箱 ack 前独立进程退出，随后重启
- **THEN** owner 只读既有 canonical 索引核实精确 Thread 和原 tool-result identity，补齐原 batch 的 ack；重试仍返回同一冻结 batch，不重新收集或应用消息，未提交的其它 batch 不受影响

#### Scenario: 任务输出写入邮箱后、checkpoint 推进前崩溃

- **WHEN** 时间任务在同一写事务中执行了 mailbox 插入、尚未完成输出序号 checkpoint 提交时独立进程退出
- **THEN** 重开后消息与 checkpoint 的未提交变化均不存在；恢复从原已提交 checkpoint 继续，复用原 `message_id`，目标邮箱只保留一条逻辑消息

#### Scenario: 旧 runtime callback 不得写入替代 Thread

- **WHEN** Thread unload 或 backend 重启后收到旧 runtime generation 的任务完成回调
- **THEN** owner 通过任务和 Thread generation fence 拒绝旧实例写入，并把完成结果提交给精确 Thread 的当前 owner 或保留为待核实事实；不得投递到 Session main thread
