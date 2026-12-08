## MODIFIED Requirements

### Requirement: Rollout 是聊天历史的唯一权威来源

系统 SHALL 直接从会话 rollout 的 `index.sqlite` 和 `rollout.jsonl` 读取聊天历史。正常读取只接受 canonical 格式3语义 Item 与原 storage owner 登记的当前 SQLite 结构；本变更的 rollout 目标为 schema35，历史读取不得另行冻结 schema34 或把未发布的旧开发结构当作兼容来源。元数据和 JSONL envelope 必须一致，旧版、未知版本或未完整发布的来源明确拒绝并保留原件，不运行已退出支持的 v1→v2 importer。上下文边界由 SQLite context view 表达，不创建物理 segment。Trace、日志和旧 turn projection MUST NOT 作为 `/bootstrap` 或 `/history` 的数据源，也不得在 rollout 缺失时静默回退。

#### Scenario: 旧 Trace 不能伪造历史

- **WHEN** 会话只有旧 Trace 文件而没有有效 rollout
- **THEN** 历史 API 返回可诊断的 rollout 缺失或损坏错误，不返回旧投影中的 Turn

### Requirement: Turn 是默认分页边界

系统 SHALL 将用户 root、显式 steer 的独立非 root 输入、工具活动和模型最终状态组织为完整 Turn；内部消息和工具记录不得把 Turn 拆成独立的主时间线分页项。

默认分页完整性 SHALL 指真实 Turn envelope 与成员归属不被拆散，不代表一页必须交付该 Turn 的所有正文。过程内部的 activity_outline 和选中 Item 正文可以有界续读，响应明确所覆盖成员与未加载范围；不产生伪 Turn、不以详情片段替换整个 Turn，不影响主时间线分页坐标。

#### Scenario: 工具活动保持完整

- **WHEN** 一个 Turn 包含 assistant tool_call、多个 tool_result 和最终 assistant 响应
- **THEN** 任意历史方向的结果都不会拆分这个 Turn

#### Scenario: 大型 Turn 的内部详情分页
- **WHEN** 一个 Turn 的工具活动或中间文本超过详情单页预算
- **THEN** 主时间线仍展示同一个 Turn，内部轮廓与正文分片补读且保留既有成员，未加载内容不被当作已删除或完整交付

#### Scenario: 多条补充输入属于原 Turn

- **WHEN** 原 Turn 先后接受多条 steer，部分已应用、部分未应用
- **THEN** 历史沿原成员身份保留各输入及其应用结果，不合并正文、不新增 Job／Turn、不覆盖 root；正文继续沿原有界窗口按需加载


### Requirement: 当前 Session 的 child thread 必须作为右侧侧边栏会话资源可见

主窗口的标准会话区 SHALL 默认展示当前 Session 的 main thread。当前 Session 的 durable child thread SHALL 作为 Session 级资源出现在主窗口右侧侧边栏，并提供独立的状态、历史、未读和直接消息入口；child thread 不得作为新的产品 Session混入左侧 Gateway/Session导航，也不得把自己的原始Turn投影进main-thread时间线。

打开child thread列表、状态或历史 MUST 使用持久metadata/history projection，不得唤醒cold Agent runtime。用户从右侧侧边栏向child发送消息时，客户端 MUST 携带精确`session_id + thread_id`，响应和SSE/history cursor也必须返回并校验同一thread；不得退回裸Session默认main-thread路由。

公开 HTTP 合同 SHALL 提供 `POST /api/v1/sessions/{session_id}/threads/{thread_id}/messages` 与同一路径下的 `POST .../history`，复用既有消息请求/准入响应和历史请求/分页响应。child 列表 SHALL 返回只读 `runtime` 及 `report_execution_id/report_status`；`completed` 是执行展示状态，不替代 residency 或删除状态。每个 child 的草稿与异步响应 MUST 按精确 thread 隔离；打开报告 MUST 从其来源 thread 的既有 history owner 读取，不能创建新的 Turn 或将来源历史合并到 main。

main-thread history bootstrap、pending 队列和 active Job 展示 SHALL 消费同一 canonical main thread 范围。`GET /api/v1/sessions/{session_id}/main-thread/pending-requests` SHALL 在 Session 读准入内由后端权威 resolver 取得 main thread，并复用现有 pending owner 的精确 thread 读取；返回快照及摘要的 `thread_id` 表示读取范围，Session 聚合快照该值为空。全部主线程展示写入 MUST 校验快照范围及每个请求的 thread 归属；不得从 Session 的首个 active slot 或全 thread 队列推断 main。Session pending 查询及真正 Session 清空保留聚合范围；策略修改必填目标 Thread 及其 revision，单条撤回从原消息引用解析目标，Thread 清空显式指定 Thread。目标 Thread 修改成功后 SHALL 直接采用匹配范围的完整权威回执，不额外 GET；仅真正 Session 聚合清空后，主展示按原有界刷新取得 main 快照，不将聚合回执写成主线程镜像。失败沿原规则对账并保留错误。热、冷摘要 SHALL 在同一 pending owner 按 thread 计算 count/limit；cold 只读既有控制引用，不唤醒 runtime、不读取 canonical 正文或另建队列事实。

#### Scenario: main 与 child 同时排队时展示归属准确

- **WHEN** 同一 Session 的 main 与 child 各自存在 active Job 或 pending 请求，用户启动主线程历史、刷新页面或完成一次 Session pending mutation
- **THEN** 主展示只接收 canonical main thread 的 active Job 和 pending 请求；child 原始 Turn 不进入主历史，同一持久队列版本的热与冷 pending 计数及分页上限一致，Session 聚合查询及真正 Session 清空的范围保持不变，目标 Thread 修改直接消费匹配范围的回执

#### Scenario: 队列恢复硬错误后重试原 thread 派发

- **WHEN** 产品准入已生成 main 与 child 的持久 pending 请求，恢复在装载后保存、取队首后保存或任务创建阶段发生硬错误，调用方在同进程重试
- **THEN** 原错误明确返回；重试沿用原 Job、execution binding、活动槽和 FIFO，不重装覆盖已加载队列，也不重复启动已经运行的 sibling。恢复完成标记只在落盘及各 thread 派发结算后发布；同一 thread 的并发重试只创建一个任务，原取消收敛和删除 preparation 边界保持有效

#### Scenario: 取消派发失败且没有执行任务的活动 Job

- **WHEN** 恢复取出队首后在保存或创建任务阶段发生硬错误，用户直接取消这个尚无执行任务的活动 Job、运行时排空这些请求，或重试此前落盘失败的取消
- **THEN** 取消必须先由 canonical owner 提交终态，再发布内存终态和一次取消事件、释放原 thread 的活动槽并唤醒原 FIFO 后继；冷 owner 读取仍为 cancelled，残留队列引用不得复活该请求
- **AND** 终态落盘失败时明确返回原错误，保留 cancelling、原 Job 和原活动槽，后继不得提前执行；重试使用同一条收尾链路，不需要重新准入或重新装载队列
- **AND** 排空按原请求逐项提交取消与事件，后续项失败不得丢失先前成功项的事件；排空不启动后继，重试不重复取消已终结项

#### Scenario: 在右侧侧边栏查看 cold child 历史

- **WHEN** 用户在当前Session右侧侧边栏选择一个已经卸载运行资源的child thread
- **THEN** 界面展示该child独立历史、状态和来源关系，目标runtime保持cold，main-thread聊天内容和选择保持不变

#### Scenario: 从右侧侧边栏向 child 发送消息

- **WHEN** 用户在child-thread对话入口提交一条消息
- **THEN** 请求精确定位该child并在其历史中创建真实用户Turn；实时事件、工具项和最终响应只更新对应child-thread视图，不进入main-thread消息流

#### Scenario: child 汇报与原始历史分离

- **WHEN** child thread完成任务并向parent main thread汇报
- **THEN** main历史只显示带child来源引用的汇报item，用户可从该引用进入右侧侧边栏查看child原始历史；系统不得把child的全部Turn或工具结果展开复制到main时间线
