## MODIFIED Requirements

### Requirement: 内部 execution history 由持久 admission 独立加载

历史 loader MUST 从目标 `(session_id, thread_id)` 的持久 `ExecutionAdmission`、execution owner state 与 committed canonical items 加载内部 execution history。无 cursor 时，有效 include 由请求中明确提供的集合决定；未提供时，tail 使用配置 `initial_include`，before/after/around 使用 `anchor_include`。两套内置默认集合各加入 `internal`，并保留原消息/summary 选择；显式配置覆盖按实际集合执行，不再新增 `default_include`。continuation 未提供 include 时沿用 token 冻结的有效集合，显式提供时必须相同；不得重新按方向或当前配置计算默认。只有有效 include 包含 `internal` 时，响应才填充顶层 `internal_executions[]`。Web 的默认集合保留原 messages/summary 并包含 `internal`；明确排除时不得查询后再合并、不得把 internal execution 塞进普通 Turn summary/detail，也不得从 source completed Turn 或邻接项推断归属。

`internal_executions[]` MUST 按 execution owner 身份返回 standalone history envelope；每项不得要求 `TurnDetailDTO`、`turn_id`、root 或 final pointer。`RuntimeNoticePayload` 的 history projection 只读取 `display_part`，Provider/checkpoint 消费的 `prompt` 不得出现在 Web history。内部输出仍按该 `execution_id` 的 committed item identity/order 投影，不挂到 source Turn；普通 Turn 的分页、`item_count`、elapsed 和 `final_response` 不因内部 execution 改变。

历史无 Turn 执行的已保存来源绑定和 `source_kind=display_only` membership 仍是可展示成员的唯一事实；幂等读取不能改绑当前分支。checkpoint 后继、rewind 和 fork 必须按选定源成员显式继承或裁切，fork 保留历史local ID并核目标本地snapshot归属binding；不得只凭 admission 的源 view、物理 sequence 范围或时间猜测当前成员，也不得新增第二 context tree。Provider 的 canonical history selection 只消费 `source_kind=canonical`，不从全局 catalog 补入 pending notice；合法精确重放沿原封存输入读取；独立派生按自己的冻结执行记录继续，不从主历史吸收私有 prompt 或输出。两者仍需保证工具调用与结果闭合。

独立 envelope 只承载选定历史中已登记可展示的无 Turn 执行成员。独立对话任务的最终回复、思考和工具 SHALL 只按其 Turn 返回，即使任务来源不是用户消息。读取公共通知不授予派发权限，派生判断不进入独立历史 lane 或 Turn 统计。

#### Scenario: 明确排除内部 execution

- **WHEN** history request 明确提供不包含 `internal` 的 include 集合
- **THEN** 响应不填充 `internal_executions[]`。仅登记为 `pending_next_turn` 的纯回报通知不创建 Turn；明确派发父 Thread 进行后续对话的回报按任务准入，在同一历史入口返回其 Turn 和可公开的来源摘要

#### Scenario: 显式加载内部 execution history

- **WHEN** include 显式请求 `internal` 且目标 Thread 的选定视图存在已登记、可以展示的无 Turn 执行成员
- **THEN** loader 从该 admission 绑定的 execution 与 committed item 坐标返回独立 `internal_executions[]`；runtime notice 的 history projection 只使用安全 `display_part`，不得返回私有 prompt 或 branch result；默认 Web 只展示安全固定文案和标签，不渲染来源 ID。模型 prompt、控制 ID 和 source branch 正文不作为展示内容
- **AND** 输出不会被并入 source completed Turn，也不会增加任何 Turn 的 item count 或 elapsed 统计

#### Scenario: 分支切换不吸收其它分支的内部记录

- **WHEN** 两个分支分别有 internal execution，随后读取一个选定视图或执行 rewind/fork
- **THEN** 只返回该视图明确登记或继承的 display-only 成员；Provider 不因全局物理序号补入另一分支的 pending prompt；合法精确历史重放仍消费自身已封存输入

#### Scenario: 判断完成不改变对话历史

- **WHEN** 自动化判断使用某 Thread 作冻结来源并产出结果，期间用户在该 Thread 继续对话
- **THEN** 主历史不增加判断输入、过程、输出、内部执行行或虚线；任务 Run 沿独立结果引用显示真实判定。只有明确发起的对话任务沿普通 Turn 投影，源正文仍受已有保护
