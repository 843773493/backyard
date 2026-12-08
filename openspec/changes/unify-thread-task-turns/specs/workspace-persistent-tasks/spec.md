## MODIFIED Requirements

### Requirement: 上下文发布与执行请求必须可分别选择

动作 SHALL 支持仅发布上下文与发布上下文后请求目标 thread 执行，并明确事件内容或可更新状态的语义。上下文 MUST 经现有唯一 owner 持久化，执行 MUST 经现有准入与队列投递。仅上下文选项保留通知来源；请求目标 Thread 执行独立工作时，按同一任务 acceptance 创建非用户根的 Turn；已发送的模型请求不得被追改。投递时机 MUST 显式记录，默认当前执行结束后投递。

#### Scenario: 只更新服务状态
- **WHEN** 空闲 thread 关联任务配置为仅更新上下文，服务状态发生变化
- **THEN** 状态被持久化但不产生模型执行请求，界面区分已保存与已被模型消费

#### Scenario: 工作 thread 正忙
- **WHEN** 满足条件的通知要求在当前执行结束后继续，而目标 thread 正在执行
- **THEN** 系统持久接受并按既有串行队列投递，记录等待原因，不并行启动同一 thread

#### Scenario: 更新同一状态来源
- **WHEN** 多次检查产生同一服务的新状态
- **THEN** 系统按同一来源的 revision 更新当前状态，不将无变化的轮询结果重复注入模型，也不覆盖已提交历史事实

#### Scenario: 状态发布后冷恢复与fork
- **WHEN** 状态已经发布但任务尚未登记回执时进程中断，或用户从已有历史创建fork
- **THEN** 恢复复用原canonical发布和wakeup引用；fork保留冻结checkpoint所需状态正文及来源身份，下次prepare/rebuild从目标本地canonical恢复，不读取当前任务定义或来源后继版本

### Requirement: Goal 必须作为统一任务运行时的内置应用

Goal SHALL 通过统一组件构建，并保留主线程限定、目标内容、既有状态、预算记账、模型完成声明、激活和目标更新、执行事件续跑及启动恢复行为。Goal 工具、API 与专用视图 MUST 操作同一权威任务，不再维护独立可变 Goal 状态或专用调度链路。

#### Scenario: Goal 与普通条件任务共存
- **WHEN** 用户分别创建主线程 Goal 与脚本条件任务
- **THEN** 两者通过同一持久任务运行时管理，脚本任务不需要伪建 Goal，child thread 也不因此获得 Goal 能力

#### Scenario: 多事件指向同一 Goal 执行结束
- **WHEN** Agent 结束与 Job 完成等事件先后到达
- **THEN** 系统按既有 Goal 业务语义记账并幂等续跑，不因统一抽象重复投递或漏掉激活恢复入口

#### Scenario: Goal 续跑接受前中断
- **WHEN** active Goal 已保存，但后端在续跑准入接受前中断
- **THEN** 该次尝试不得登记为已续跑；重启通过统一 worker 接受原 Goal 的执行，保留 Goal 身份并由目标 Thread 接受一个非用户输入的真实 Turn，完成后再次重启不重复执行

#### Scenario: Goal 执行完成但续跑结果尚未消费
- **WHEN** 当前 Goal revision 的执行已在原 canonical owner 完成，而后端在续跑标记保存前或保存后中断，尚未消费执行终态
- **THEN** 统一 worker 从当前目标的原准入身份及后继引用找到原执行，核对归属并读取原 canonical 用量，复用实时终态的记账与续跑规则；不得因标记存在而漏掉下一轮，也不得创建重复 execution 或 Turn
- **AND** 未结束执行恢复原内存归属并等待原执行 owner 收敛；旧 Goal revision 的准入不被当作当前目标的续跑来源

#### Scenario: Goal 不再拥有独立恢复调度
- **WHEN** 工作区启动或关闭，且其中存在 Goal 和其他类型持久任务
- **THEN** 只有统一任务运行时负责恢复、事件调度与停止准入，Goal 仅提供应用规则，不通过独立服务或转发包装层保留另一套生命周期入口

#### Scenario: fork 创建独立 Goal
- **WHEN** 用户沿现有公开fork入口请求为新Session main创建独立Goal
- **THEN** 新任务沿同一创建journal幂等安装，保留冻结目标与指定预算，使用新Goal身份和目标冻结创建时刻，用量及逐Job续跑标记从零开始；发布前不得被任务worker调度，取消与重启沿原创建状态收敛
- **AND** 同Session child创建不取得Goal，旧goal.json物化检查随任务owner迁移，不要求新旧两份Goal事实并存

实际推进 SHALL 以每次独立派发创建 Turn。原执行的可恢复继续沿用原 Turn。仅报告预算、暂停或状态变更时，由原任务 owner 发布通知。既有预算耗尽收尾会要求模型总结，按一次独立 Goal 任务准入，沿用原有次数、预算和执行限制。停止或改写 Goal 后，旧 revision 不得开始下一轮。

### Requirement: 模型判断必须有明确结果与因果关联

模型判断 SHALL 支持自然语言条件，使用与工作 thread 职责分离的判断 thread，并返回等待、执行、完成或需要人工处理的明确决定及理由。系统 MUST 将本次判断绑定到触发、任务 revision、冻结输入和判断执行身份；无效输出、执行失败或超时不得伪装成等待或通过。同一任务 MUST 避免判断重入，判断 thread 的执行结束不得自行触发该任务的工作执行结束条件。

#### Scenario: 用自然语言判断上线条件
- **WHEN** 条件是“服务稳定且日志无数据库连接错误再继续”，判断 thread 收到本次服务信息与日志
- **THEN** 运行记录保存该次判断、理由和判断 thread 引用，仅执行决定才能触发目标工作动作

#### Scenario: 判断执行结束事件
- **WHEN** 判断 thread 返回等待并产生执行结束事件
- **THEN** 任务按原触发策略等待，不因自己的判断结束立即再次判断

#### Scenario: 判断期间任务已修改
- **WHEN** 判断开始后用户修改任务定义，旧 revision 的判断随后返回执行决定
- **THEN** 系统保留旧判断记录但不得按过期配置投递新动作

模型判断的生命周期与结果 SHALL 由原自动化 Run 持有；判断请求本身不创建目标对话 Turn。只有得到有效执行决定后，按配置向目标 Thread 派发的实际工作进入任务 acceptance。
