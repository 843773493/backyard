## Why

Thread 编辑器的 Composer 状态栏把工作区共享的失败提示和当前视图反馈混在一起。用户关闭「子 Agent 执行 · 处理失败」后，刷新会话又看到同一条，其他客户端也不会收到关闭结果。

## What Changes

- 统一 Composer 上方的状态栏容器和交互。提示、待发、留言、任务、团队、工具审批、MCP 授权、提交恢复及只读或连接状态沿同一套摘要、展开、菜单和焦点规则接入，动作仍由对应业务 owner 提交。缓存启动与正式编辑器共用同一状态栏入口。
- 单条关闭和清空提示共用 Thread 级操作。发起端即时隐藏，Workspace 后端保存确认结果，经现有 Gateway WebSocket 通知同一 Thread 的订阅端。刷新和断线恢复读取同一权威状态。
- 将查看历史详情和确认提醒拆开。同步错误等客户端反馈继续在发生故障的位置处理，提交恢复的提示关闭与放弃输入是两个动作。
- 留言删除和待发撤回沿现有接口补齐即时反馈与跨端收敛。实时变化优先传小批增量及版本，详情按需读取，删除一项无需重拉历史或已加载的列表页。
- 明确候选提示取自当前运行或最新执行，翻阅较早历史只改变阅读位置。跨路由确认、通知发布故障和部分增量均按各自权威范围恢复。

## Capabilities

### New Capabilities

- `composer-status-bar` 统一 Thread 状态栏的组件行为、提示确认、业务动作边界和跨端验收。

### Modified Capabilities

无。沿用 `responsive-session-composer`、`cross-end-state-sync` 及各业务域的公开合同。

## Impact

- Web 与 Electron 共用的 Thread 编辑器、Composer 状态栏及其详情入口。
- Workspace 的 Thread 提示确认操作、公开结构和实时逻辑订阅。Gateway 复用现有路由、鉴权和转发。
- 留言和待发队列的确认结果、前端投影及真实 Workbench 双客户端验收。
