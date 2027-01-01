## Why

普通正文、思考和工具参数片段即使分批同步，仍需反复编码、写过程日志和快照。快速模型连续调用工具时，用户更需要及时看到输出并继续对话，可以接受后端退出时丢失尚未进入业务历史的流式内容。

长 Turn 即使已经移交正文，逐项保留模型、工具和活动记录仍会挤占快照预算。刷新时用户需要恢复进度、计时和准确的分组数量，展开详情才需要读取早先的内容。

## What Changes

- **BREAKING** 新流的普通增量只在内存接纳、合并和推送。取消逐帧磁盘事件日志与展示快照，进程退出也可能丢失已显示的临时尾部。已采用的完整内容和必要控制、工具、计量及终态事实沿原业务 owner 保存。
- 限制每个活动 Turn 的展示内存、重播窗口、在途交付和客户端缓存。无订阅仍维护有界活动投影，慢端独立重建。已确认历史接管、离开视图及后端换代时回收临时内容。
- Thread 观察先登记再取基线，通过 `stream_epoch` 验证展示代，选择短重播或受限快照。对账已提交历史和控制结果，展示缺口不触发模型或工具重放。
- 确认对话执行丢失时，在原终态事务内直接向 Rollout 追加一条 `runtime_notice`。同一 Thread 下一次合法推理采用提醒，保留精确工具回执。提醒本身不唤醒 Thread，不改变打断、暂停、Goal 或持久任务的触发条件。
- Turn 维持整轮进度和计时，同一执行内沿用原流及其序号。按 ModelCall 组织生成内容，ToolExecution 独立跟踪工具。请求收尾与 Rollout 提交确认都触发交接检查，活动快照只保留未交接内容和必要运行状态。重连仍使用同一 Thread 观察。
- 引入 `AgentLoopStep`（推理步骤），在一次 Execution 内关联本步输入、可能重试的模型请求及逐项采用的工具。保持 Thread 控制、原执行恢复和逐次派发约束。步骤仅组织运行时逻辑，不新增步骤存储、控制入口或订阅。
- **BREAKING** 消息流按原执行回执区分参数生成、正式采用、实际启动和结算。模型仍在生成时，显式引导只截断未采用的尾部，保留已采用的调用及结果。[任务 9.6](tasks.md#逐项工具执行实施)负责逐项调度符合条件的工具（含 Shell 和写操作）及移除 `read_file` 专用预读。依赖生成与执行重叠的场景在[任务 9.5](tasks.md#逐项执行联合验收)统一验收。
- Thread 暂停阻止新启动，允许在途模型与工具收尾。工作台分别展示生成参数、等待执行与实际运行，暂停中即可继续或打断。
- 按[命名与职责](design.md#命名与职责)统一整次执行的目录、入口、端口和辅助函数。内部用 `previous_model_call_id` 表示前驱请求，实际重试沿原业务证据判断。保留公开字段和存储格式。
- 实时统计在内存增量维护，冷读在原历史投影中一并统计。区分历史可见与模型采用，补齐交接通知丢失、统计覆盖重叠及撤权时的核对。优化当前视图成员定位，沿用现有索引，不新增持久统计、检查点或逐项查询。
- 工具可在模型响应结束前完成。历史读取按原调用关系确定声明与结果的位置，区分并发成员的创建时间交错和单次执行的非法时间。已有历史无需重写即可读取。
- 工作台重连时按可见范围交接快照、历史窗口和分组详情。保留已显示的有效内容，处理历史版本冲突，确认执行丢失后只撤销缺少持久证据的临时内容。逐帧验收计数、分组和阅读位置。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `turn-message-stream` 约束推理步骤内的请求与工具归属、易失展示、业务提交、精确读取和故障恢复。
- `cross-end-state-sync` 约束共享观察、换代重连、历史接管、暂停状态、工具计时和客户端释放。

## Impact

涉及 Workspace 消息流及活动索引、Rollout 历史查询、原业务提交与恢复、Gateway 正文观察、共享协议、客户端和测试。本提案按[逐项调度合同](../optimize-agent-tool-continuation/specs/itemized-rollout-context/spec.md#requirement-逐项采用工具声明并沿原入口执行)实施，按[重叠实测](../optimize-agent-tool-continuation/specs/interactive-latency-budgets/spec.md#scenario-实测工具执行与后续生成重叠)验收，引导由[Thread 输入](../separate-thread-steering-from-message-queue/specs/execution-steering/spec.md)定义。与[快速模型派发](../optimize-agent-tool-continuation/design.md)、[过程回收](../retire-settled-message-streams/design.md)、[活动计时](../add-activity-group-live-item-summary/specs/session-turn-history/spec.md)和[工具摘要](../summarize-tool-activity-in-transcript/specs/session-turn-history/spec.md)联验。保留原业务身份与授权，不新增持久化展示副本或传输通道。
