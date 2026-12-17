## Why

Thread 列表需要在一行内保留足以定位和判断状态的信息。用户也需要从这里删除单个子 Thread，并在同一操作中处理它的运行资源和团队资格。

## What Changes

- Thread 编辑器右侧资源区使用紧凑单行。标题优先，行尾按当前状态提供报告和状态摘要，运行时及准入细节放入悬停提示。Fork 和复制 ID 通过右键及键盘菜单提供。
- 有报告时在行尾提供跳转，未读报告高亮。当前执行的打断入口继续由对应 Thread 的 Composer 提供。
- 子 Thread 和主 Thread 所属 Session 共用删除动作和反馈。普通和归档视图中的子 Thread 都可通过目录管理动作发起删除，归档对话继续只读。存在共享前缀引用时，按 [Fork 引用删除合同](../allow-fork-at-tool-items/specs/itemized-rollout-context/spec.md) 确认影响范围。主 Thread 走既有「删除会话」，包含原会话删除的导航后代范围。
- 删除子 Thread 由 Workspace 先提交目录状态，再结清目标的持久队列、已受理的工作和读取，回收资源及历史引用。持久任务先结清依赖目标历史的投递与计账。Team 独立消费已提交的删除回执，取消该成员的未结任务并撤销资格。其它 Thread 的工作继续调度。
- 删除回执沿原 Gateway 和实时通道查询。响应丢失后，发起端按原操作身份补查，关闭发起操作的编辑器后仍能对账。提交后通知失败时，Workspace 仍按原持久操作收尾。父 Session 接续收尾时，客户端继续取得父删除的实际结算状态。

## Capabilities

### New Capabilities

### Modified Capabilities

- `session-turn-history` 提供紧凑 Thread 行、实时报告入口和精确删除动作。
- `itemized-rollout-context` 在现有会话删除机制上补齐对子 Thread 的精确产品删除及业务绑定结算，团队成员资格沿该入口处理。

## Impact

- Workbench 的 Thread 编辑器右侧资源区、Thread 行菜单和 Session 删除确认。
- Workspace 的会话与 Thread 目录、Job 与执行队列、持久任务、运行资源、历史引用和 Team owner。操作回执与目录事件沿工作区的现有路由及 Gateway 实时通道交付。
- 归档仍提供可逆整理，单独退出团队仍提供只撤销成员资格的操作。
