## MODIFIED Requirements

### Requirement: AGENTS、Skill 与团队状态必须使用统一 source 边界

系统 SHALL 将 AGENTS、Skill metadata/activation、团队角色/任务状态和同类动态上下文接入同一 source lifecycle。生产代码不得绕过该边界直接向模型请求追加未登记的内部 `HumanMessage`，不得让通用 read 工具承担 Skill 激活，也不得通过普通 `MessageRole.user` 创建仅用于内部状态的新 Turn。

AGENTS 是自动装配的工作区来源。回放或 rewind 到其首次登记之前时，唯一恢复 owner MUST 保留已有自动跟踪声明，清空目标边界之后的 observed/applied revision 及选择序号；下一次真实 prepare 仍从本次冻结 activation 接受正文，不回读当前文件修改历史 assembly。已有明确的 untracked 状态不能借此自动恢复；显式激活的 Skill 仍按历史边界恢复 tracking，不扩展该例外。

Workspace 内置团队贡献 SHALL 只为已激活工作流且有权的精确 Thread 发布角色指引、成员和任务状态。工作流参与由团队 owner 根据已提交的创建、协调者登记或成员加入决定。每个来源 MUST 以团队贡献、模式、`team_id`、目标 Thread 和 facet 定位，并按原成员登记或协调资格发布。团队模块负责来源版本和撤回，CSM 管理已采用版本和冻结正文。模型请求准备只读取已发布的冻结来源快照。团队指引采用带来源标签的动态内容，工具可发现性本身不启用指引。

普通版本更新默认在新 Turn 首次领取时冻结，显式选择 `model_call` 的来源在下一次安全模型调用准备时冻结。退队、授权撤回和贡献停用 MUST 在目标下一次合法封存边界撤回对应来源的当前资格，即使同一 Turn 原来按 `turn` 冻结；已有历史与封存字节继续按原规则保留。旧资格的迟到发布不得恢复来源，重新加入只能采用新资格下发布的版本。撤回一个团队的来源只影响该团队和该目标。单纯的状态更新或撤回不唤醒 Thread。

显式依赖团队来源的工作项按团队任务准入合同核对所需版本。普通 Thread 装配、已封存历史及普通对话独立于团队恢复。需要协调者处理的有效任务结论按后台结果交付合同提交，团队来源 owner MUST 允许该协调者在同一个合法模型请求边界采用结论所需的任务状态版本。该次 `model_call` 采用只适用于任务状态 facet 和原授权目标，普通成员、角色和被动状态仍按原激活策略冻结。通知只含工作项身份和所需的精确来源版本引用。状态、摘要和失败原因由 CSM 已跟踪的任务来源提供。原关联执行无法合法采用所需版本时，仅在原团队资格与继续意图仍有效时安排接续。

#### Scenario: AGENTS 文件变化

- **WHEN** 共享file provider经SourceReconciler与ResourceDerivationGraph发布AGENTS语义revision B，而SessionThread已应用revision A
- **THEN** 系统在该resource配置的turn或model_call activation boundary登记A→B delta并以user role追加；原root/base不被原地替换，model request路径不读盘也不运行`rg`

#### Scenario: 二次回放到首轮输入前

- **WHEN** 两轮真实执行后先改写第二轮，再回放至首轮输入前，目标控制快照尚无首次 prepare 登记的 AGENTS
- **THEN** 恢复保留自动跟踪声明并清空后来 revision，下一次真实 Provider 请求成功消费冻结 AGENTS 和新输入，排除被替换历史，旧封存 assembly 原字节不变

#### Scenario: 技能包文件读取与激活分离

- **WHEN** 模型通过统一寻址的技能包文件 URI 读取 SKILL.md、references 或 scripts
- **THEN** 文件 owner 按导航/读取能力返回有界内容，不隐式注册 source、activation 或 tracked state，也不写入来源控制事实；只有 name-only skill_load 按冻结 catalog/source snapshot 建立激活和追踪

#### Scenario: 文件读取后显式激活仍以冻结来源为准

- **WHEN** 模型读取 SKILL.md 后文件发生变化，再调用 skill_load
- **THEN** skill_load 仍使用发起该调用的冻结 catalog/source binding，不把普通读取结果当作激活 snapshot，不在工具路径临时重新读盘；旧 .boxteam Skill 挂载与路径白名单不恢复

#### Scenario: 团队任务状态更新

- **WHEN** 团队成员更新任务状态并需要通知协调者 Thread
- **THEN** 协调者的下一可用安全请求同批采用结论通知及满足版本要求的任务来源，正文只由 CSM 权威来源提供。采用时保留原任务与来源身份，不重复发送状态正文，不改变已封存请求

#### Scenario: 冻结边界决定团队版本何时生效

- **WHEN** 新 Turn 在排队期间获得已就绪的团队版本 B，领取后执行两次模型调用，期间发布不需触发协调者行动的已就绪版本 C
- **THEN** 默认边界的两次调用均使用 B。显式 `model_call` 在下一次安全调用采用 C。连续相同版本不重复注入，已派发请求可按原来源身份查看冻结正文

#### Scenario: 退队撤回目标来源

- **WHEN** 团队资格撤回先于同一 Turn 的下一次模型请求封存，随后还收到旧资格的迟到发布
- **THEN** 下一次合法封存消费撤回，旧资格不能重新发布有效状态。其它成员继续获得其已授权版本，旧请求的封存字节及原对话历史保持可查。撤回本身不启动模型

#### Scenario: 相同模式和协调者的两个团队

- **WHEN** 同一个协调 Thread 同时管理使用相同模式的团队 A 和 B，A 发布任务更新，随后 A 的协调资格被撤回
- **THEN** A 的更新和撤回只作用于 A 的来源与版本。B 的角色和任务状态仍按自己的版本采用。A 的迟到回报不能消耗或修改 B 的来源

#### Scenario: 重启时恢复尚未交付的团队版本

- **WHEN** 团队工作已经登记，目标 Thread 的必需来源版本尚未交付，随后后端重启
- **THEN** 尚未向 Thread 准入的团队工作沿原身份等待来源发布。普通输入可以正常执行；已经准入而启动时缺少有效来源的团队工作按原回执明确结算。已封存请求继续引用各自的冻结正文

#### Scenario: 后台结果按实际采用的请求进入历史

- **WHEN** 多条结果在模型流和已准入工具批次期间到达，随后同一执行封存下一模型请求
- **THEN** 旧请求保留原字节，结果作为已登记的结构化非用户输入追加在已闭合的工具批次后，与所取来源版本共同封存。历史和虚线按真实采用位置及其展示边界投影，待交付结果不显示为已采用，不创建用户气泡或重新排列既有历史

#### Scenario: 团队贡献停用或恢复失败时仍可普通对话

- **WHEN** 团队贡献仍在初始化、恢复失败或已被停用，而用户打开普通 Thread 继续对话
- **THEN** 宿主继续完成普通 Thread 的启动与封存，在适用边界撤回失效的团队来源，旧请求保留原字节。显式依赖尚不可用团队来源的工作项报告未就绪或原故障，其他 Thread 与普通对话仍可推进

## ADDED Requirements

### Requirement: Workspace 内置团队贡献按明确的工作流发布工具和指引

产品团队 SHALL 作为已启用的 Workspace 内置贡献注册工具，沿现有 `search_tools`、`invoke_extension_tool`、目录冻结和当前权限校验。工具名称可发现时，模型可用获授权的创建、加入、分派和查询操作。普通 Thread 的模型请求在启用具体工作流前不得采用团队规则。只有明确的启用和目标授权才能登记团队来源，团队贡献停用、撤权和成员退出按各自生命周期撤回未来贡献。已有冻结历史保留原契约。

#### Scenario: 显式创建团队前后

- **WHEN** 已启用内置团队贡献的 Workspace 先执行普通消息，随后用户明确要求创建团队
- **THEN** 第一条普通请求不包含团队指引。创建成功后，明确参与的 Thread 在下一合法边界按授权采用该模式发布的来源，其他 Thread 不受影响

#### Scenario: 当前策略拒绝团队工具

- **WHEN** Agent 当前工具策略禁用团队工具或团队贡献停用
- **THEN** 工具调用按当前工具权限结算，团队来源按当前工作流资格结算。贡献停用时两者都失效。既有冻结请求仍可复查

#### Scenario: 受支持旧版策略升级

- **WHEN** 受支持旧版通过原扩展组、工具名或来源限制了团队工具
- **THEN** 迁移后等价的团队贡献工具与其余匹配工具仍受相应的禁用、隐藏及审批策略约束；不能无损映射时在切换前明确报告并保留原件

## REMOVED Requirements

### Requirement: 团队工具作为默认扩展组注册

**Reason** 工具的可发现性只控制工具入口，已激活的工作流和目标权限才决定是否发布规则。

**Migration** 由 Workspace 内置团队贡献在现有工具目录注册工具和发布对应 CSM 来源。迁移受支持的工具策略及原来源身份。
