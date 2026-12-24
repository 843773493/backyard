> 成员对话的引导采用统一 Thread 输入合同。工作项取消继续引用原任务身份。 [现行团队交互](../separate-thread-steering-from-message-queue/specs/session-team-control/spec.md)

## Why

用户可以 fork 并打开子 Thread 继续对话，但已有 Thread 无法加入或退出团队。Thread 按创建时间排列，难以找到最近处理任务的成员。团队面板还需要用实际运行状态支持执行控制，并给工作区计划留出清楚的边界。

## What Changes

- 在 Thread 编辑器右侧资源区的独立「团队」标签中，将已有子 Thread 加入本会话指定团队，或从团队移除。协调者和有未结团队任务的成员有明确的操作约束。
- 团队任务走统一 Thread 任务准入。团队页定位任务回合并提供精确取消，输入和执行控制统一使用成员对话。协调者 Agent 的补充输入保留真实协作来源。
- 主 Thread 固定在列表顶部。子 Thread 默认按最近任务排列。会话状态栏的团队摘要直接打开「团队」标签并定位选定团队，Thread 索引独立展示。
- 成员加入、退出和任务状态沿现有实时通道更新。模型侧复用现有团队来源冻结，加入时得到当前团队状态，退出时撤回旧资格。
- 团队账本记录成员、派发、执行关联及简短结果。团队工作可引用 OpenSpec 等工作区计划，计划正文、验收标准和详细报告留在文件中。
- 团队成员管理只改协作资格。Thread 删除不在本变更范围。

## Capabilities

### New Capabilities

- `session-team-control` 覆盖已有 Thread 的团队成员管理、团队任务控制、团队摘要，以及成员变化对模型上下文的影响。

### Modified Capabilities

## Impact

依赖 `unify-thread-task-turns` 的协作任务准入、目标校验与执行控制合同。只读团队目录和面板定位可以先接现有权威快照。最近任务时间、精确任务控制及涉及共享写入点的成员变更按实施清单中的依赖顺序推进。用户进入子 Thread 对话后沿现有 Composer 提交普通消息并操作该 Thread 的当前执行。
