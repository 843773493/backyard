# 目录用途

`app/services/orchestration/` 放流程编排与运行控制相关实现，负责串联业务服务、控制自动继续、调度执行流程。

## 职责树与主流程

```text
orchestration/
├── background_work/                     精确 Thread 后台工具任务、持久邮箱与恢复
├── persistent_tasks/                    工作区持久任务、手动触发及运行对账
├── session_messages.py                  SessionMessageOrchestrator：用户输入与 Thread 引导的准入、回执和唤醒
├── execution_queue.py                    ExecutionQueueService：聚合 rollout 队列、领取与启动持有权、待处理投影；不另存队列
├── job_execution_service.py             Job 状态转换、Agent 执行调用及完成事件；失败归 JobService 结算
├── agent_execution_service.py           Agent/runtime 组装与复用；把单次执行交给 ExecutionRunner
├── execution/                            单次 Agent 执行 的控制循环、重试、终态与端口接线
│   ├── ports.py                          执行所需的显式依赖与 Agent factory
│   ├── runner.py                         单次执行、事件消费及清理顺序
│   ├── retry.py / reminders.py           重试决策与继续执行提示
│   ├── failures.py                       取消和失败收口
│   └── model_call.py / stream_bindings.py ModelCall 与事件发布端口绑定
├── event_stream/                         Agent 事件身份、消费、结果与工具/模型事件解释
│   ├── contracts.py / identity.py        事件源契约与 run/session/job 身份校验
│   ├── reader.py                          事件读取、超时和取消处理
│   ├── processor.py                       按事件驱动运行时状态与现有写入端口
│   └── model_events.py / tool_events.py   模型用量和工具展示数据
├── message_stream/                       消息流运行时；模型 block、工具调用、活动和终态收口
│   ├── runtime.py                        MessageStreamRuntime 状态与端口装配
│   ├── block_assembly.py / tool_calls.py  provider block 组装与工具调用、结果关联
│   ├── activities.py / finalization.py    活动发布与消息流终态（不管理终端进程）
│   └── trace_observer.py                 规范化 block 到 Trace 诊断事件的投影
├── initial_execution_binding_worker.py   持久初始执行 intent 的 claim/bind 消费
├── thread_initial_execution_service.py   child Thread 初始执行绑定与 dispatch
├── delegated_result_delivery.py           消费初始执行终态，向原委派 Thread 幂等回报
├── owner_thread_creation_factory.py      按操作作用域装配 Thread 创建依赖并显式关闭控制连接
├── runtime_source_dispatcher.py           内部 runtime source/wakeup 的准入与恢复派发
├── mcp_wait/                              MCP 连接终态观察、原子通知与原 thread 独立执行投递
├── thread_recovery.py                     工作区未结 Thread 的登记、接管、推进、定点重试及核销
├── thread_residency.py                    Thread runtime admission、generation、blocker 与 idle 回收
├── workspace_residency.py                 聚合工作区真实使用者及 30 分钟空闲判定
├── thread_residency_state.py               驻留内存状态、runtime slot 和 lease
├── session_subagent_service.py            Session subagent 委派
├── session_title_service.py               消费首次有效用户准入与快捷 Fork 发布，生成标题并交原目录提交
├── session_turn_replay_service.py         在精确 Thread 回退上下文并原子接收替换输入，由原队列派发
├── terminal_completion_notification_service.py            Terminal 完成后的执行引导
├── workspace_runtime_lifecycle.py         工作区执行启动恢复、Job 准入排空和强制中断
├── session_stop.py                        interrupt/stop/删除的统一资源排空，数据删除仍归原 owner
├── communication/                         Session 间 Inbox admission 与冷观察
└── resource_activation/                    Execution/ModelCall 资源快照冻结
```

`persistent_tasks/`负责通用任务 worker、手动触发和既有 source 动作对账；定义与运行事实归工作区状态库，不另建执行器。Goal 和生成器的完整迁移仍由对应 OpenSpec 追踪。

主执行链为 `JobExecutionService → AgentExecutionService → execution.runner.ExecutionRunner → event_stream → MessageStreamRuntime/既有写入端口`。`persistent_tasks/` 的同一受管理 worker 消费 Job 生命周期并恢复 Goal：`JOB_STARTED` 在同步发布边界冻结 Goal 归属，`AGENT_END` 结算并派发续跑，`JOB_COMPLETED` 补偿空闲激活；失败与取消分别收敛为 blocked 与 paused。关闭时先停止动作准入，排空在途 Job 终态后再停止 worker。查找执行重试、失败收口或事件身份时进入对应子目录，不要在公共 service 或事件消费处复制同类规则。

## 可修改内容

- 可以新增、修改、删除编排服务实现文件。
- 可以维护 job / session / agent 之间的执行顺序与控制逻辑。
- 团队 fanout、冷投递恢复及 `team_state` 发布由 [`plugins/team/`](../../../plugins/team/) 编排，沿会话原账本及 Thread 队列 owner 提交。

## 不可修改内容

- 不要把纯业务状态计算放进这里。
- 不要把基础设施实现细节放进这里。
- 不要把映射转换逻辑放进这里。

## 规范

- 以流程控制为中心，不承担数据持久化职责。
- 会话停止在 Job owner 关闭准入期间结算执行，再等待原 holder 并在 Session gate 外排空资源；各 owner 的短写取得原 gate，不能持有等待者结算所需的 gate。每次冻结一份 `runtime.session_stop` 策略。普通停止完成后允许显式新操作，旧队列保留或丢弃；删除前必要排空不可由配置禁用，资源未核实停止时禁止继续数据删除。
- 新来源优先走原输入、回执、后台工作或流入口。跨库首写前由公共入口取得 `ThreadRecovery.writing`，退出时自动合并复核。仅在已有登记的异步义务结清后使用 `changed`。新增持久义务在工作区容器把精确检查和必要的接管、推进操作绑定在一起。启动只读候选，存量覆盖与显式预检另走原 owner。
- 由装配入口显式传入依赖，通过 owner 的公开操作编排流程。
- 组合根为每一代 Thread 准备资源注册表、激活协调器和 Skill 目录，并将各来源接入原生命周期。执行器只在图构建后启动已装配的发布，不读取 MCP 发布内部状态。
- `AgentExecutionService` 只驱动真实执行，不承担工具定义查询或缓存。当前目录由 `business/agent_tool_settings/catalog.py` 独立读取；冻结工具发现继续消费原调用的封存目录，不能用最新管理定义替换。
- 失败必须立即暴露，不能默认继续。
- `workspace_runtime_lifecycle.py` 按精确 Thread 核对持久准入、队列及原提交终态，校验活跃记录身份后再处理恢复。Trace 的格式预检和诊断正文读取由 `session_trace` owner 负责。
- 启动恢复在领取执行队列前装载持久 Thread 暂停门；暂停中的丢失执行只结算，不自动续接工具 checkpoint。显式继续由 `runtime_source_dispatcher.py` 按原 pause_id 幂等准入新执行。已有任务 Turn 保留原根及 Turn，恢复提示和队列一起提交；无 Turn 的原执行沿其既有 source 准入。
- 工具参数流只在累计正文可能以 JSON 对象结束时调用标准 JSON 解析器；不完整、格式无效或非对象的输入仍保留 raw 和未完成标记，不能提前触发工具执行。
- Terminal完成监控的关闭每次最多观察原任务30秒；到期保留句柄和关闭准入，重入不再次取消原扫描或重启监控。正常轮询中的可重试错误在关闭阶段须交回原异常，不能消耗后返回成功。原结果交回Workspace后才继续后续依赖，不能把观察到期当作扫描已停止或整个shutdown已有硬期限。
- Terminal完成监控以插件状态流驱动，保留变化资源ID并只查询所选摘要；初始／重连和每60秒沿原owner核实未结命令及漏通知，连续局部事件不能推迟周期对账。心跳和PTY输出不触发扫描；目录对账冲突只重试对账，插件流断开按5秒重连，不重放管理动作；一个工作区只由原监控持有一条插件状态流。
- Terminal 完成、MCP 连接完成和委派自动回报经 `submit_background_result` 提交给原 Thread。委派按冻结的 `result_delivery` 选择普通排队或引导。只有引导可在当前执行的安全边界采用，已运行的请求保持原样。重复提交与恢复核对原回执。
- 协作和持久任务的普通排队或引导经 `RuntimeSourceDispatcher.submit_source_input` 受理，由该入口在写准入释放后通知 Thread 调度并返回原操作回执。已受理、待继续交接的操作使用 `recover_source_input`；只读回执查询不触发调度。
- Agent驻留服务由唯一关闭任务等待原扫描及tracker排空，每次调用最多观察30秒；观察取消或到期保留原任务和关闭准入，扫描结算前不清句柄或缓存。关闭期原错不按周期重试消耗，迟到失败先交回观察者，再允许显式重试剩余关闭；不能重启扫描或另建资源事实源。
- Agent驻留周期扫描由本服务向 SDK `start_maintenance` 注册，原维护 scope 持有并排空；保留启动等待首次检查、60秒周期及空执行上下文。SDK 返回的原任务仅供故障观察和排空，维护任务退出不得作为 Job 准入条件；owner 关闭和 runtime 自身准入仍须核实。不读取 scope 私有任务集合，不另建定时循环或移入 Workspace 通用任务列表。

- 委派层次由 delegated_result_delivery.read_delegation_tree 从 Session 控制库的有效委派父边投影。准入、原执行终态和结果回传分别核实；自动回报与显式定向回报读取原操作的 Composer 回执。已有队列记录不表示已开轮，读取看板不得触发投递。
