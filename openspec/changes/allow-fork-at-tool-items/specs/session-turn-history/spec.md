## MODIFIED Requirements

### Requirement: Turn 和历史投影必须精确归属于 SessionThread

Turn acceptance identity、`turn_ordinal`、root item、history view 和 `final_item_id` SHALL 在 `(session_id, thread_id)` 范围内唯一。默认 Session history 只解析 main thread。显式 Thread history SHALL 以目标 Thread 的目录、有效 view 与所选成员为范围。同 Session 引用型 Fork 的历史分页、搜索、around 和详情通过同一 Rollout owner 解析目标已登记的冻结引用。已选的继承成员保留原历史身份，结果定位和续页仍绑定请求的目标 Thread 与其视图。该绑定不授予访问来源 Thread 或后缀的权限。child thread 的 assistant/tool/result 不得混入 main-thread Turn，跨 thread 汇报必须作为带 source-thread provenance 的独立 canonical/runtime item，由目标 thread 的 owner 提交，不得把原 item 复制为普通用户输入。

#### Scenario: delegated child history 不污染主聊天

- **WHEN** delegated child thread 产生 tool result 或最终报告
- **THEN** 主 thread 的默认历史不包含 child 的原始 Turn/item；若系统需要向主 thread 发送汇报，则该汇报保留 child `session_id/thread_id` 和 source item/execution identity，且不是新的真实 user Turn root

#### Scenario: 搜索和详情定位停留在引用分支

- **WHEN** 用户在引用型子 Thread 搜索继承的工具结果并打开命中，随后尝试使用该目标历史请求访问未继承的来源 Item
- **THEN** 原 around 和详情入口在该子 Thread 的视图定位已继承结果，保留原结果身份。未继承的 Item 明确不可达，即使该 Item 的裸 ID 或来源侧原始位置已知

## ADDED Requirements

### Requirement: Fork 历史只投影截点已选的 Turn 事实

历史 owner SHALL 用同一冻结选集投影导入的 Turn、工具声明、真实结果与活动证据。截点内的 Turn 保留原根、身份和已选成员，原历史元数据保留用于审计。仅当终态事实属于该冻结边界且最终正文入选时才投影正常最终回复。真实运行状态、耗时结算、最终指针及未选结果不得从来源 Turn 后续状态推断或补读。仍未结算的导入 Turn 在目标中按只读截断历史呈现，没有目标运行 Job 或恢复入口。请求专用回执不进入 Turn 历史正文、工具结果目录、活动计数或成功状态。

截断历史的公开 Turn 状态 SHALL 为 `truncated`，完成时间及整轮耗时为空。Workbench 在所属 Turn 的过程标题显示该状态。已选实际工具结果及已提交的 `completed_empty` 任务根保留各自的原有语义。

#### Scenario: 来源工具后来完成但分支保留截点

- **WHEN** 源 Turn 尚在等待 B 时用户从 B 参数 Fork，源 Turn 后来完成并返回结果与最终回复，用户刷新或重新打开目标
- **THEN** 目标 history、around 和工具详情仍只展示截至 B 参数的真实成员，可显示截点尚无结果。来源后来交付的结果、最终回复和运行状态不进入目标。目标发送新问题时只创建自己的新执行
