## Context

`WorkspaceLifespan` 已用维护 scope 持有多数维护任务。fork 导出恢复循环仍经 `_periodic_tasks` 单独取消、等待及报告失败。Workspace 的主关闭链以 `_steps` 记录依赖顺序及失败后继续的位置。Gateway 已用异步上下文持有日志流、普通 HTTP 客户端、Skill 来源和插件 runtime，另外在 `finally` 手动处理托管运行时恢复、日志回收、目录同步、联邦及流式 HTTP 客户端。通用释放合同见 [进程内资源所有权规范](../../specs/context-injection-lifecycle/spec.md#requirement-进程内资源释放必须只有一个无业务决策的所有权机制)。

## Goals / Non-Goals

把重复的进程内资源所有权和排空交给现有 `LifetimeScope`，保留 Workspace 与 Gateway 各自的启动、关闭阶段和故障恢复。已有异步上下文继续管理其资源。Session 级停止、外部进程停止与接管策略由各自业务 owner 决定。

## Decisions

### Workspace 维护任务共用一个作用域

把 `_retry_pending_fork_exports_periodically` 登记到已有维护 scope。保留原执行间隔、退出条件和失败的原始异常报告，保持 `retry_pending_remote_exports()` 原有持久任务语义。停止维护时由 scope 取消并等待任务。移除 `_periodic_tasks`、额外取消列表及重复回调，关闭阶段状态以同一 scope 的关闭结果为准。`WorkspaceLifespan` 保留原阶段推进规则，维护者退出后再关闭其依赖。遇到某阶段仍未完成时，保留后续依赖和原重试起点。

### Gateway 按实际依赖组织关闭

- Gateway `lifespan` 在获取资源前建立关闭保护，覆盖当前 `yield` 和内部 `try/finally` 之前取得的 Gateway／联邦状态库、registry、外部与流式 HTTP。每个资源一经获取即由一个 owner 接管，已有异步上下文继续承担其所有权。服务可能在 `start()` 中途已取得子资源时，由原服务 owner 保证失败回收，或在启动前就接入该服务已支持的关闭入口。早期和后期启动失败沿同一关闭链，并向调用方保留启动错误与实际清理错误。
- 托管运行时恢复与日志回收任务一经创建就由本代 scope 持有。按 workspace 查找恢复结果的映射只用于路由，映射为空时也要排空真实任务。保留代理等待、启动结果及恢复失败的现有消费入口，观察方取消不改变恢复任务的归属。两条关闭路径对同一批任务共用停止和等待。正常关闭发出的取消按预期退出处理，实际恢复故障仍由原诊断入口报告。
- 保留 `before_http_shutdown` 和 ASGI lifespan 的两个阶段。正常停止时，先关闭适用的后台生产入口，在 listener、代理和插件仍可服务 Backend 收尾时等待受管 Backend 原 owner 退出，避免先拆掉它的清理入口。监听关闭后的阶段排空余下本地资源。目录同步必须先退出消费者和在途读，才能关闭它所使用的客户端、registry 和存储。配置 reload 及其他可能继续访问这些依赖的工作也须在其依赖释放前退出。阶段依赖由原负责人显式等待。不能用父子 scope 的排列推导依赖顺序，scope 会并发排空其子 scope。
- 停止信号也可能在 listener 已就绪、`after_http_startup` 尚未完成时到达。Gateway 原启动与关闭回调先关闭新增工作的准入，再等待或按原合同撤销已在途的启动步骤。旧启动回调不得在相应 owner 关闭后再次启动后台工作，未提交的配置候选沿原 apply owner 结算。
- 任一独立释放失败后，仍尝试同阶段其他独立资源。区分「工作已退出但关闭报告失败」和「工作仍可能使用依赖」，依赖释放按真实结果判定，外层上下文也适用该边界。若受管 HTTP 关闭合同进入强制收尾，由原进程 owner 记录未完成阶段及可核实的进程退出结果，清理失败继续可见。不得提早把 Gateway 或 Backend 的代际记录写成已结清。已完成的关闭动作不重复执行。
- 目录同步 owner 的主循环结果和在途读取各自结算。即使主循环已异常退出，仍须等待它拥有的全部在途读取退出，再由 Gateway 释放下游依赖。主循环和在途读取失败均沿原诊断出口报告，Gateway 只消费该 owner 的关闭结果。
- Gateway 原 owner 继续按既有换代阶段判断何时保留 Backend、插件和账号连接。旧代可能在新代正式接管前先让出 listener，此阶段依原保留合同只释放旧代本地任务和句柄。候选启动失败也只回收候选新建资源，并解绑其借用的旧代句柄，活跃代的资源仍由旧 owner 持有。原 stop／handoff／状态核对继续由 `registry`、插件和通道 owner 执行。

## Risks / Trade-offs

- `LifetimeScope` 会尝试释放同一 scope 的独立句柄。把有先后依赖的资源放进同一组可能提前切断连接。关闭阶段由原 owner 显式划分，范围内继续使用原异常和状态报告。
- 关闭可能发生在启动中途或 Gateway 换代时。按实际获取登记，由旧代只释放自己的句柄，并以真实的失败与接管路径验收。
