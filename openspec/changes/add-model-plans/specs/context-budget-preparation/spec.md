## MODIFIED Requirements

### Requirement: 小窗口fallback重新准备并保留每次请求身份

实际fallback到不同模型时 SHALL 重新检查完整请求，先模拟适用候选，不足时沿同一链生成完整替换提案；生成压缩提案使用发起执行的完整冻结方案，是否可用由当前真实目标的完整请求决定。实际采用模型时才提交，不为试过未采用模型提前切换view。纯profile切换只重投影；发生正文替换时 SHALL 显式提交compaction并创建新计划／seal／request hash。旧attempt及已封存assembly保持可重建。不可适配的候选可按既有路由顺序跳过并记录容量原因，不得伪造Provider失败；取消、存储错误和工具协议错误不属于模型回退理由。

#### Scenario: 400k输入切换至200k窗口
- **WHEN** 500k窗口模型失败，下一真实候选窗口为200k，模拟已有候选替换后完整输入仍为230k
- **THEN** 保持原view，针对200k继续规划，必要时分块补成足够的完整提案，再至多一次提交实际压缩；只有通过新预算和协议校验的新seal能发送，不发送230k或复用旧hash冒充新请求

#### Scenario: 必须保留内容自身过大
- **WHEN** 系统说明、真实工具定义或不可替换新输入本身已超过目标允许容量
- **THEN** 返回cannot_fit并保留内容及原因，沿原候选顺序选择适合模型或明确失败，不删内容、不伪造工具结果

#### Scenario: 摘要由不同成员完成
- **WHEN** 备用 B 的实际窗口更小，主准备需要压缩，而摘要由同方案的 A 生成
- **THEN** 按 B 的真实窗口及投影核完整提案；不足则沿原准备合同处理，不能用 A 的生成成功证明 B 可继续

### Requirement: 手动控制和状态展示明确Thread与真实阶段

HTTP手动压缩 SHALL 支持显式Thread目标并核Session归属，省略目标保留原main Thread语义；子Thread操作必须提交真实目标。模型工具只操作发起Thread，并与HTTP共用同一个幂等compaction intent；工具调用／结果闭合之前不得应用。scheduled只代表登记，skipped不得伪报成功采用；状态查询、消息计数单位及既有错误协议保持明确。

手动请求 SHALL 沿同一候选记录显式登记下一请求采用意图；复用自动生成的在途或ready候选时不新增task、不重置冻结输入或预算。on_demand及auto_summarize=false不得使该手动意图失效；低于策略阈值的下一合法请求仍须对完整适用ready结果核实际预算与能力后采用，未经显式请求的自动候选继续遵守自动开关及策略。

状态 SHALL 沿现有上下文查询和统一实时通道提供；后台ready不追加transcript摘要、不弹全局成功通知、不混入前台usage／思考进度，实际采用才产生原compaction Item／notice。后台错误可查；只有阻止当前执行时才显示该执行的必要错误。

#### Scenario: 从子Thread发起手动压缩
- **WHEN** 用户在子Thread界面发起压缩或该Thread模型调用compact_conversation
- **THEN** 登记并作用于该真实Thread，main Thread上下文不变；模型工具回执仍沿原调用身份提交

#### Scenario: 手动压缩从发起入口取得模型选择
- **WHEN** Session 已从方案 A 改选 B，用户通过 HTTP 发起手动压缩，或者仍在执行冻结方案 A 的模型工具发起手动压缩
- **THEN** 首次受理时 HTTP 冻结当前会话的完整 B，工具沿用发起执行的完整 A；复用已有任务时两者均保留已受理方案
- **AND** 工具或自动准备已有实际目标时保留该目标约束。HTTP 尚无后继目标时只冻结生成方案和现有压缩策略；最终采用仍按实际派发的模型及完整请求检查

#### Scenario: 后台ready与实际采用分别展示
- **WHEN** 候选ready但策略尚未应用
- **THEN** 仅更新已有上下文状态镜像，不在历史加入summary；真正采用后才展示一次真实压缩事实，刷新／重连不重复插入
