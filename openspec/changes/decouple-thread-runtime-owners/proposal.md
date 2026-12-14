## Why

Thread 的重试、恢复、调度收尾和资源准备有几条跨模块专用路径。它们让日志、任务应用或资源提供者的实现细节影响普通 Thread 操作，也使热态与冷态的业务判定可能不同。

## What Changes

- 从原 Thread 的持久执行结果判断失败重试和启动恢复，分开执行恢复与 Trace 诊断校验。
- 由现有执行调度 owner 发布 Thread 调度收敛结果，Goal 和持久任务提交各自的接力决定。保留 Job 启动时必须同步冻结的归属。
- 从精确 Thread 活动执行的公共入口取得打断目标。Thread 目录、生命周期准入与执行设置继续使用各自权威事实。
- 由公共资源装配接入 MCP 和 Skill 的发布与捕获；保留 MCP 目录与实际可执行版本的一致性。
- 团队、资源停止和会话命名分别由现有 OpenSpec 承接。设计汇总各 owner 的使用边界与当前耦合情况。

## Capabilities

### New Capabilities

### Modified Capabilities

- `session-turn-history` 统一前台与重启后失败重试的目标及终态判定。
- `turn-message-stream` 明确恢复依赖的原执行事实和调度收敛的发布边界。

## Impact

涉及 Workspace Backend 的执行、恢复、持久任务、资源装配和 Thread 观察路径。沿用现有 API、实时事件、队列、归档准入及上下文封存合同。关联变更为 `decouple-team-from-thread-runtime`、`archive-sessions-and-threads`、`add-model-assisted-session-naming` 和 `align-goal-context-and-execution`。
