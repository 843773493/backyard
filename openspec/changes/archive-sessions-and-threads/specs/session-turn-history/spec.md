## ADDED Requirements

### Requirement: 右侧 Thread 资源可显式浏览归档和恢复

当前 Session 右侧 Thread 区 SHALL 提供普通与「已归档 Thread」范围，以及对子 Thread 的归档和恢复操作。未归档 Session 的普通列表对尚未归档的 durable child 保留既有最近任务排序与适用的团队筛选，先排除归档项再补充任务与汇报摘要。归档模式按自身状态分页列出已归档 child，可按名称或稳定 ID 筛选。Session 整体归档时，保留固定的 main 只读入口，右侧可按相同目录规则分页浏览其余 child，区别显示独立归档项。恢复独立 child 前先恢复 Session。主 Thread 无独立归档操作。

已打开的归档 Session／Thread 标签 SHALL 保留滚动、展开状态和草稿，历史与附件继续按原坐标读取，Composer 提示只读且提供适用的恢复入口。归档操作入口在权威提交前显示进行中。停止超时且收尾仍在途时显示「停止未完成」及环节，继续跟踪原操作。终局失败时保留原条目并提供重新归档入口。首次打开或重连先确认精确状态和适用的操作进度，归档处理中关闭 Composer 写入。恢复后在原标签恢复操作权，保留的排队输入继续显示为暂停。发送遇归档竞争时沿原回执处理失败并保留草稿。仅浏览归档 Thread 不唤醒 Agent runtime。

#### Scenario: 归档已打开的 cold child
- **WHEN** 用户归档已打开的子 Thread，再从右侧的归档范围或原链接进入
- **THEN** 两个入口定位同一 Thread，历史和附件可读，草稿及阅读位置保留，无法接收新工作，目标 runtime 保持 cold

### Requirement: 归档过滤普通历史发现并保留精确历史定位

普通工作区级消息和工具结果查询 SHALL 在后端发现目标时排除已归档 Session 及已归档 child，再沿原历史 owner 搜索。续点保留原正文预算及历史版本检查，并校验适用目录版本。普通工作区的 Trace 和模型请求日志查询 SHALL 排除已归档 Session。在其余 Session 内沿用 Session 聚合诊断，包含归档 child 的历史记录。

给定已授权的精确 Session／Thread、旧命中或历史来源引用，历史、around 定位、诊断与附件 MUST 继续通过原 owner 验证身份和权限。目录归档不得清空历史索引、改变历史坐标、改写血缘或丢弃被引用的附件。显式 Session 聚合诊断继续覆盖 Session 原范围。历史数据读取、引用保留及物理删除需要的完整枚举仍能取得归档对象。

#### Scenario: 旧消息命中仍可打开原文
- **WHEN** 用户复制了一个消息命中链接，另一个客户端随后归档命中的 child
- **THEN** 新的普通工作区消息搜索不再命中该 child，旧链接仍按原坐标定位并展示有权限查看的原文与附件
- **AND** Session 诊断仍能查看该 child 的原有记录；进一步归档整个 Session 后，工作区诊断发现不再枚举该 Session，显式诊断读取保持可用
## MODIFIED Requirements

### Requirement: 当前 Session 的 child thread 必须作为右侧侧边栏会话资源可见

主窗口的标准会话区 SHALL 默认展示当前 Session 的 main thread。当前 Session 的 durable child thread SHALL 作为 Session 级资源出现在主窗口右侧侧边栏，按有效归档状态在普通范围或归档范围中可见，并提供独立状态、历史和未读。直接消息入口仅对原执行准入允许的 child 开放。child thread 不得作为新的产品 Session 混入左侧 Gateway／Session 导航，也不得把自己的原始 Turn 投影进 main-thread 时间线。

打开 child thread 列表、状态或历史 MUST 使用持久 metadata/history projection，不得唤醒 cold Agent runtime。用户从右侧侧边栏向 child 发送消息时，客户端 MUST 携带精确 `session_id + thread_id`，响应和 SSE/history cursor 也必须返回并校验同一 thread；不得退回裸 Session 默认 main-thread 路由。

公开 HTTP 合同 SHALL 提供 `POST /api/v1/sessions/{session_id}/threads/{thread_id}/messages` 与同一路径下的 `POST .../history`，复用既有消息请求／准入响应和历史请求／分页响应。普通 child 列表 SHALL 返回只读 `runtime` 及 `report_execution_id/report_status`；`completed` 是执行展示状态，不替代 residency 或删除状态。每个 child 的草稿与异步响应 MUST 按精确 thread 隔离；打开报告 MUST 从其来源 thread 的既有 history owner 读取，不能创建新的 Turn 或将来源历史合并到 main。

main-thread history bootstrap、pending 队列和 active Job 展示 SHALL 消费同一 canonical main thread 范围。`GET /api/v1/sessions/{session_id}/main-thread/pending-requests` SHALL 在 Session 读准入内由后端权威 resolver 取得 main thread，并复用现有 pending owner 的精确 thread 读取；返回快照及摘要的 `thread_id` 表示读取范围，Session 聚合快照该值为空。全部主线程展示写入 MUST 校验快照范围及每个请求的 thread 归属；不得从 Session 的首个 active slot 或全 thread 队列推断 main。既有 Session pending 查询、撤回、清空和 policy 操作保留原寻址范围，写入遵守归档准入。客户端 mutation 后 SHALL 重新读取 main 完整快照更新主展示，不将聚合 mutation 响应写成主线程镜像。热、冷摘要 SHALL 在同一 pending owner 按 thread 计算 count/limit；cold 只读既有控制引用，不唤醒 runtime、不读取 canonical 正文或另建队列事实。

#### Scenario: main 与 child 同时排队时展示归属准确

- **WHEN** 同一 Session 的 main 与 child 各自存在 active Job 或 pending 请求，用户启动主线程历史、刷新页面或完成一次 Session pending mutation
- **THEN** 主展示只接收 canonical main thread 的 active Job 和 pending 请求；child 原始 Turn 不进入主历史，同一持久队列版本的热与冷 pending 计数及分页上限一致，Session 聚合查询及 mutation 保持原寻址范围并遵守归档准入

#### Scenario: 队列恢复硬错误后重试原 thread 派发

- **WHEN** 产品准入已生成 main 与 child 的持久 pending 请求，恢复在装载后保存、取队首后保存或任务创建阶段发生硬错误，调用方在同进程重试
- **THEN** 原错误明确返回；重试沿用原 Job、execution binding、活动槽和 FIFO，不重装覆盖已加载队列，也不重复启动已经运行的 sibling。恢复完成标记只在落盘及各 thread 派发结算后发布；同一 thread 的并发重试只创建一个任务，原取消收敛和删除 preparation 边界保持有效

#### Scenario: 取消派发失败且没有执行任务的活动 Job

- **WHEN** 恢复取出队首后在保存或创建任务阶段发生硬错误，用户直接取消这个尚无执行任务的活动 Job、运行时排空这些请求，或重试此前落盘失败的取消
- **THEN** 取消必须先由 canonical owner 提交终态，再发布内存终态和一次取消事件、释放原 thread 的活动槽并沿原准入唤醒 FIFO 后继；cold owner 读取仍为 cancelled，残留队列引用不得复活该请求
- **AND** 终态落盘失败时明确返回原错误，保留 cancelling、原 Job 和原活动槽，后继不得提前执行；重试使用同一条收尾链路，不需要重新准入或重新装载队列
- **AND** 排空按原请求逐项提交取消与事件，后续项失败不得丢失先前成功项的事件；排空不启动后继，重试不重复取消已终结项

#### Scenario: 在右侧侧边栏查看 cold child 历史

- **WHEN** 用户在当前 Session 右侧侧边栏选择一个已经卸载运行资源的 child thread
- **THEN** 界面展示该 child 独立历史、状态和来源关系，目标 runtime 保持 cold，main-thread 聊天内容和选择保持不变

#### Scenario: 从右侧侧边栏向 child 发送消息

- **WHEN** 用户在可执行的 child-thread 对话入口提交一条消息
- **THEN** 请求精确定位该 child 并在其历史中创建真实用户 Turn；实时事件、工具项和最终响应只更新对应 child-thread 视图，不进入 main-thread 消息流

#### Scenario: child 汇报与原始历史分离

- **WHEN** child thread 完成任务并向 parent main thread 汇报
- **THEN** main 历史只显示带 child 来源引用的汇报 item，用户可从该引用进入对应 child 的历史；系统不得把 child 的全部 Turn 或工具结果展开复制到 main 时间线
