## Why

> 后续的[编排摘要与分层计数](../summarize-tool-activity-in-transcript/specs/programmatic-tool-calling/spec.md)沿用本提案的父结果与子调用身份，扩展折叠展示，不改变模型可见结果和子调用执行方式。

设置预览后才能取得提交引用，批量查询还要读到首批结果才知道后续目标。即便判断只是比较结构化字段，目前也常要多次请求模型。让模型在适合的任务中一次提交小段 Python 编排，可以减少这些往返和中间正文，同时保留每个业务操作原有的授权、执行记录与恢复依据。

首版白名单解释器拒绝了模型常用的 `len`、`sorted`、`dict.get` 等纯数据操作。改用本地 Pydantic Monty 执行 Python，工具权限、操作身份和并发顺序继续由宿主决定。

## What Changes

- 第一阶段在普通工具旁新增 `run_code`，由模型自行选择。沿用 `search_tools` 和原扩展信封，不生成工具 SDK，不全量注入工具定义，不切换 Agent 模式。前端沿现有工具摘要和详情展示。
- **BREAKING** 保留 `run_code(code)`。程序使用 `await call(name, arguments)`、`asyncio.gather` 和末尾表达式。移除自研 AST 解释器、同步调用约定、专用 `parallel` 和顶层 `return`，已封存的历史仍按原数据读取。
- **BREAKING** 普通工具、扩展、MCP、编排父子调用共用模型可见的 `status`、`result`、`error`。状态仅用 `success`、`error`、`partial`，父程序的 `return_value` 改为 `result`。按原开始登记、提交证据和回执区分未开始与结果未知，不新增执行前的未知状态写入。
- **BREAKING** 新的父结果不再自动向模型发送逐项 `calls`。每次编排只提交一个工具结果，在该结果下保留允许留存的实际子调用参数和返回值，合计超限时明细整体外置一次。现有工具行可展开进度与明细，模型可用父结果 Item URI 和子序号主动回查。父正文、历史搜索和原有输出文件的含义保持不变。
- 后端按需共享有界 Monty 进程池，每次程序独享新沙箱。业务操作仅通过原工具入口。宿主同步分配子操作身份，首次派发共用写入屏障，逐项核验、记录、取消与结算。同一执行内仅可信且允许并发的独立读取默认至多并发 10 个，冲突写入有序。
- 中断后只核查原操作，不自动重放程序。复用 [Thread 未结工作登记](../recover-pending-thread-work/design.md) 和原回执，无额外审批或后台脚本服务。
- 以[现有设置提案第 11 组](../add-agent-assisted-backyard-settings/tasks.md)的同源草稿和结构化预览为首个真实场景。手工 SSE 驱动一次查询、分批起草、核对、预览并提交，检查下一次模型实收与实际写入次数。

## Capabilities

### New Capabilities

- `programmatic-tool-calling`：可选 Python 编排、逐子调用准入与调度、结果和历史配对、中断与原身份对账。
- `model-tool-results`：统一模型与编排读取的工具结果、失败原因及中断后的配对规则，普通调用独立于编排运行时。

### Modified Capabilities

无。复用原工具派发、扩展入口、Provider 原生消息配对、消息流生命周期、历史可见性与业务回执。新明细和模型投影只用于新结果，现有历史读取工具增加显式选读能力。

## Impact

涉及 Agent 工具说明及按需示例、工具执行与输出中间件、作用域和取消、工具操作与历史记录、设置工具、模型流回放、实时工具行、历史按需读取、Fork 制品和工作区维护。Linux、Windows 运行时需随包交付配套的 Monty 客户端和 Worker，覆盖组件复用和更新。首阶段不新增全局提示词段、专用页面、插件页面能力或运行数据采集点。
