## Why

工具参数已经随模型响应提交，但用户必须等工具结果返回，才能从工具卡创建可继续聊天的分支。用户也需要从当前阅读位置直接分支，无须先找到一条可右击的消息。

同一 Session 内的用户分支可以共享冻结历史。当前每个子 Thread 都写入一份继承前缀，长历史在反复分支时增加写入和磁盘占用。采用共享引用后，用户需要在删除来源前看到会随之删除的分支。

## What Changes

- 在 Thread Transcript 的工具参数和工具结果上分别提供 Fork 动作。使用点击区域对应的已提交 Item。对明确合并显示的一组同类 Item，整组动作取所选视图中该组的最后一个成员。
- 在 Thread Transcript 空白处提供「分支到子线程」和「分支到子会话」。来源 owner 从右击位置所对应的已提交边界向前选最近的合法 Item，复用现有快捷创建。
- 用户触发的工具 Item Fork 可以在源工具运行期间冻结精确前缀。调用和结果分别按上下文顺序进入前缀，源线程继续执行。
- 子分支组装模型请求时，为冻结前缀中确实缺少结果的继承调用补带同一调用身份的请求专用回执，说明分支截点尚无结果。真实工具结果、执行状态和历史仍由原 owner 记录。
- 用户对同 Session 新子 Thread 创建前缀 Fork 时，默认引用冻结的继承段，目标只写自己的新增事实。显式独立副本和跨 Session 目标继续沿现有复制合同。
- 删除有引用后代的子 Thread 时，Workbench 展示以 Thread 名称标注的影响树，经确认后一次提交整个范围。没有引用后代时，删除命令直接提交。Team 根据提交后的回执取消受影响成员的未结任务。

## Capabilities

### New Capabilities

### Modified Capabilities

- `checkpoint-context-branching` 定义工具 Item 与 Transcript 空白处入口、前缀选择、缺失结果的准入及冻结合同，以及同 Session 的共享前缀生命周期。
- `checkpoint-history-loading` 与 `session-turn-history` 定义共享前缀的目标作用域、历史定位，以及被截断 Turn 的只读投影。
- `itemized-rollout-context` 定义请求专用回执、并发调用分组投影、封存校验和引用分支的精确删除作用域。
- `context-injection-lifecycle` 将视图创建与请求闭合的规则对齐，保留原位历史变更的校验。

## Impact

Workbench Transcript、Fork 和 Thread 删除交互，以及 Workspace 的前缀捕获、目录发布、删除收尾、上下文组装和 Provider 投影。复用现有 Fork 与删除入口、回执和传输链路，所需结构化字段随既有协议同步。
