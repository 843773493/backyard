## MODIFIED Requirements

### Requirement: Turn 是默认分页边界

历史加载必须使用统一的 `Turn.status` 闭合集合 `open | active | completed | completed_empty | interrupted | cancelled | failed | unknown`；其中 `completed_empty` 是唯一的无 canonical output 正常终态名称。普通 `cancelled` 及 fork 导入的全部历史 Turn（无论原 status）只能作为不可运行历史读取，不能由历史加载触发 `resume_turn` 或 `dispatch_replay`；对原 Turn 的这两种请求必须由业务层显式返回 `turn_not_resumable`。导入保留原 status、final item 和业务 hash，以目标本地冻结 namespace binding 核验历史归属，不把原历史批量改成 cancelled，不为此取消 source 执行。若需要重新执行，只能由独立的 `replay_as_new_turn` 创建新的 Turn/root/acceptance/initial execution，在 active view 登记新的 view-local `logical_turn_ordinal`，source history 可以作为上下文前缀但 source Turn/root 不能成为新 Turn 的 root，并记录 `replay_of_turn_id`，不能把新 Turn 创建操作混入原 Turn 的错误响应。

系统 SHALL 以完整 Turn 作为默认加载和分页单位。Turn 必须由 `TurnRecord.root_input_item_id` 表示它已接受的任务输入起点；真实任务根、实际在该 Turn 采用的独立非 root 引导输入、工具活动和最终状态 MUST 保持在同一个 Turn 中。历史顺序使用当前 context view 的 `logical_turn_ordinal`，不使用会跨 branch/view 保持不变的全局 `turn_ordinal` 重排；root lookup 必须沿 view fork lineage 解析到同一个 TurnRecord。`pending_next_turn` runtime notice、request-only prompt、缓存保持型 source delta 和其它仅上下文输入不得创建 Turn、占用 root 或把一个 Turn 拆成独立分页项；overlay 正文只通过按需的 assembly/provenance 详情查看；默认历史允许返回不含正文的上下文存在性标记，标记关联实际请求边界且不占用 Turn、用户输入或活动计数。

存在性标记是原历史页的 metadata，展示锚点不占用真实任务根；其因果位置 MUST 遵守 `context-history-markers` 的封存选择和历史视图顺序。请求在任务根前选入的初始来源或打断提醒才显示在该根之前，根之后选入的来源不得前移，首个请求也不例外。历史分页、实时投影、折叠和输出提交不得改变标记相对于原消息的位置。不创建伪 Turn，不因提醒产生于旧 execution 就归回旧轮次；未派发使用的 pending 提醒不冒充已用上下文。

完整 Turn 分页指保留真实 Turn 分组边界，不要求重新展示选定 view 已隐藏的成员。某 Turn 仍有可见 canonical 成员时，root 可仅保留为 hidden backing identity/排序坐标，summary/detail 只返回选中可见正文；不得因 root hidden 遗漏保留的回答，也不得为了分页把 root 加回可见历史或模型输入。普通完整 view 的原读取行为保持不变；具体分组和坐标规则复用 `session-turn-history`，不增加第二条 reader。

默认分页完整性 SHALL 指真实 Turn envelope 与成员归属不被拆散，不代表一页必须交付该 Turn 的所有正文。过程内部的 activity_outline 和选中 Item 正文可以有界续读，响应明确所覆盖成员与未加载范围；不产生伪 Turn、不以详情片段替换整个 Turn，不影响主时间线分页坐标。

#### Scenario: 多条引导属于原 Turn

- **WHEN** 同一 Thread 接收多条引导，其中部分在当前 Turn 采用，其余仍待采用或由另一轮使用
- **THEN** 历史保持原 Turn envelope 和 root，包含实际同轮采用的各独立输入；新轮输入按实际归属显示，待采用或未采用从原回执读取。已结算旧史保持原成员身份、顺序及采用结果

#### Scenario: 工具调用中的 Turn

- **WHEN** 一个 Turn 包含多个工具调用和工具结果
- **THEN** 默认 summary 返回一个 Turn，工具数量和状态作为 Turn 内摘要

#### Scenario: pending runtime notice 位于新 Turn 之前

- **WHEN** 被中断 execution 产生 pending runtime notice，随后真实派发在新用户输入之前选用了它
- **THEN** 历史以新用户输入的 `root_input_item_id` 开始新 Turn；notice 通过 ambient/assembly relation 参与请求，不成为用户消息或 Turn root；实际派发使用后，默认 metadata 返回位于新用户消息上方的轻量标记，右键才读取对应冻结正文

#### Scenario: 缓存保持型 source delta 不污染历史分页

- **WHEN** `AGENTS.md` 在两个普通用户 Turn 之间从 revision A 变为 B，并追加了 A→B 的 ambient `runtime_notice` delta
- **THEN** 默认历史只按已接受的真实任务根返回原有 Turn，不新增一条用户消息或独立 Turn；默认页可返回该 delta 的轻量存在性标记；用户明确选择查看后才通过冻结 assembly/provenance reference 读取正文

#### Scenario: 大型 Turn 的内部详情分页
- **WHEN** 一个 Turn 的工具活动或中间文本超过详情单页预算
- **THEN** 主时间线仍展示同一个 Turn，内部轮廓与正文分片补读且保留既有成员，未加载内容不被当作已删除或完整交付

#### Scenario: 无可公开正文的自动任务仍有可读过程
- **WHEN** 目标 Thread 接受一个内部触发任务，其根只允许公开来源摘要，且该 Turn 已产生工具结果
- **THEN** 摘要、工具结果和后续最终输出由同一个 Turn envelope 返回，默认响应不包含任务私有正文，Item 定点补读不揭露该正文

#### Scenario: 从父 Thread 回报打开委派来源

- **WHEN** 已结算委派的回报明确触发父 Thread 的后续对话，且父 Thread 的读取者打开来源报告
- **THEN** 父 Turn 只公开安全摘要和原 SessionThread／Turn 绑定。来源报告按该精确 Turn 走普通历史入口和过程续页，后续报告发布不会改变已打开的来源
