## Why

团队已经复用 Thread 的执行队列，但团队状态仍由执行器显式订阅，由 CSM 的专用分支校验和封存。创建团队成员时，通用 Thread 发布代码也直接处理协作记录，导致调整团队行为需要跨多个模块修改。

## What Changes

- 团队按目标 Thread 发布有版本的成员与任务来源。统一的资源激活与 CSM 路径负责选择、跟踪、撤回和封存，删除团队专用上下文路径。
- Session 协作编排负责创建并加入团队的组合操作。在原事务中调用 Thread 创建与成员发布各自的写入操作，保留同时可见和原操作重试。
- 团队保留成员、任务和协作权限。队列、Steer、打断和实际执行状态沿用 Thread 的公共操作与回执。
- 团队工具由既有能力装配入口注册为默认可用的独立扩展组，Workspace 无需配置运行模式。委派结果与跨会话回复义务由协作 owner 绑定后交给通用执行，回报由原委派或通信 owner 结算。
- 保留同一 Session 内的现有团队和成员规则，包括子 Thread 同时最多加入一个团队、原有公开接口和上下文生效时机。

## Capabilities

### New Capabilities

### Modified Capabilities

- `context-injection-lifecycle` 的团队状态通过公共来源登记与采用，具备明确的冻结、撤回和历史可复查合同。

## Impact

涉及 Workspace Backend 的团队 fanout、资源激活、CSM、Thread 创建发布和协作准入。与 `control-session-team-tasks`、`unify-thread-collaboration` 及 `converge-thread-runtime-inputs` 共用现有业务和执行合同。

Thread 与其它 owner 的职责及当前依赖见 [Thread 运行时解耦设计](../decouple-thread-runtime-owners/design.md)。
