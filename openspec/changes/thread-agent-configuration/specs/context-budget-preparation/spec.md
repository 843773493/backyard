## MODIFIED Requirements

### Requirement: 手动控制和状态展示明确Thread与真实阶段

HTTP手动压缩 SHALL 支持显式Thread目标并核Session归属，省略目标保留原main Thread语义；子Thread操作必须提交真实目标。模型工具只操作发起Thread，并与HTTP共用同一个幂等compaction intent；工具调用／结果闭合之前不得应用。scheduled只代表登记，skipped不得伪报成功采用；状态查询、消息计数单位及既有错误协议保持明确。

手动请求 SHALL 沿同一候选记录显式登记下一请求采用意图；复用自动生成的在途或ready候选时不新增task、不重置冻结输入或预算。on_demand及auto_summarize=false不得使该手动意图失效；低于策略阈值的下一合法请求仍须对完整适用ready结果核实际预算与能力后采用，未经显式请求的自动候选继续遵守自动开关及策略。

状态 SHALL 沿现有上下文查询和统一实时通道提供；后台ready不追加transcript摘要、不弹全局成功通知、不混入前台usage／思考进度，实际采用才产生原compaction Item／notice。后台错误可查；只有阻止当前执行时才显示该执行的必要错误。

#### Scenario: 从子Thread发起手动压缩
- **WHEN** 用户在子Thread界面发起压缩或该Thread模型调用compact_conversation
- **THEN** 登记并作用于该真实Thread，main Thread上下文不变；模型工具回执仍沿原调用身份提交

#### Scenario: 手动压缩从发起入口取得模型选择
- **WHEN** 目标 Thread 已改选 Agent 和方案 B，用户通过 HTTP 发起手动压缩，或者仍在执行冻结方案 A 的模型工具发起手动压缩
- **THEN** 首次受理时 HTTP 从实际目标 Thread 取得 Agent 并冻结完整 B，工具沿用发起执行的 Agent 与完整 A；复用已有任务时按该任务冻结的 Agent 和方案继续
- **AND** 工具或自动准备已有实际目标时保留该目标约束。HTTP 尚无后继目标时只冻结生成方案和现有压缩策略；最终采用仍按实际派发的模型及完整请求检查

#### Scenario: 后台ready与实际采用分别展示
- **WHEN** 候选ready但策略尚未应用
- **THEN** 仅更新已有上下文状态镜像，不在历史加入summary；真正采用后才展示一次真实压缩事实，刷新／重连不重复插入
