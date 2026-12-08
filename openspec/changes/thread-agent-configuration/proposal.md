## Why

用户应当能直接新建会话，并在需要时切换 Agent。目前 Agent 和模型方案都绑在会话上，同一会话里的代码编写、审查等 Thread 无法独立设置。Agent 设置页又把默认方案、指令和工具入口平铺在同一个表单里，难以看出新建时会用什么、改动会影响哪里。

## What Changes

- 中英文统一使用 **Agent**。重写原生 Settings 内的 Agent 配置页，使名称、用途、工作区生效默认方案和工具概览优先可见，指令与来源可按需编辑和查看。
- 新建会话和空白 Composer 首次发送由后端解析目标工作区的默认 Agent 及其有效默认模型方案。创建后可在 Composer 改选。
- 每个 Thread 独立保存 Agent 和模型方案。Composer 可分别切换两者，也可明确采用当前 Agent 的有效默认方案。改选影响后续受理，已排队、运行中和历史执行继续使用各自的冻结事实。
- 复用现有 `task` 工具，允许通过可选的 `agent_id` 指定子 Thread 的 Agent。未指定时沿父执行的冻结选择，指定时使用该 Agent 在目标工作区的有效默认方案。
- 收敛 Session 级可变选择的读写、投影和更新事件。保留原工作区配置、Thread 发布、模型方案准入、委派、执行和实时订阅 owner。

## Capabilities

### New Capabilities

- `thread-agent-selection`：Thread 选择的权威状态、创建与切换、受理冻结、fork 及委派规则。

### Modified Capabilities

- `harness-agent-configuration-ui`：原生 Agent 设置页、新会话默认值、Composer 选择器及范围语义。
- `model-plans`：当前方案归 Thread，业务生成从明确的 Thread 或发起执行取得方案。
- `configuration-domains`：区分 Agent 定义、工作区默认及 Thread 可变选择。
- `provider-model-configuration`：对齐当前 Agent／方案的 Thread 归属与失效恢复。
- `derived-execution`、`context-budget-preparation`：派生和手动压缩从发起执行或实际来源 Thread 取得选择。

## Impact

- 工作区后端的会话／Thread 控制库与 DTO、创建和执行准入、委派工具 schema、精确 Thread 更新及配置依赖。
- Workbench Settings、共享会话 UI、新建会话入口、Composer、跨端业务状态同步及已有生成协议消费者。
- 基线为 `add-model-plans` 的模型方案链路及其规范。排期和合并规范时先应用该变更的 delta，再应用本变更的对应 delta。
