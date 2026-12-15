## MODIFIED Requirements

### Requirement: AGENTS、Skill 与团队状态必须使用统一 source 边界

系统 SHALL 将 AGENTS、Skill metadata/activation、团队角色/任务状态和同类动态上下文接入同一 source lifecycle。生产代码不得绕过该边界直接向模型请求追加未登记的内部 `HumanMessage`，不得让通用 read 工具承担 Skill 激活，也不得通过普通 `MessageRole.user` 创建仅用于内部状态的新 Turn。

AGENTS 是自动装配的工作区来源。回放或 rewind 到其首次登记之前时，唯一恢复 owner MUST 保留已有自动跟踪声明，清空目标边界之后的 observed/applied revision 及选择序号；下一次真实 prepare 仍从本次冻结 activation 接受正文，不回读当前文件修改历史 assembly。已有明确的 untracked 状态不能借此自动恢复；显式激活的 Skill 仍按历史边界恢复 tracking，不扩展该例外。

团队 SHALL 为有权读取的目标 Thread 发布带稳定身份与版本的内部来源，沿 CSM 的跟踪、采用和封存规则交付。默认 `turn` 在新 Turn 首次领取时冻结，显式配置 `team_state=model_call` 时在下一次安全模型调用准备时冻结。未就绪的必需版本 MUST 沿公共激活规则有界等待或阻止派发。单纯的状态更新不得唤醒 Thread 或修改已封存请求。需要协调者处理的有效任务结论按后台结果交付合同提交，团队来源 owner MUST 允许该协调者在同一个合法模型请求边界采用结论所需的任务状态版本。该次 `model_call` 采用只适用于任务状态 facet 和原授权目标，普通成员、角色和被动状态仍按原激活策略冻结。通知只含任务身份和采用所需的版本引用。状态、摘要和失败原因 MUST 由 CSM 已跟踪的任务来源提供。原关联执行无法合法采用所需版本时，按原任务关系交付到受控接续。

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

- **WHEN** 一个使用过团队上下文的子 Thread 退出团队，随后在适用激活边界发起普通对话
- **THEN** CSM 消费该目标的撤回，告知模型旧资格已失效，之后普通对话不再提供团队当前状态。其它成员继续获得已授权版本，旧请求及原对话历史可复查。仅退队不启动模型

#### Scenario: 重启时恢复尚未交付的团队版本

- **WHEN** 团队变化已经提交，目标 Thread 的必需来源版本尚未完成交付，随后后端重启并收到该 Thread 的执行请求
- **THEN** 恢复按原身份结算交付。新请求只在公共激活边界采用已就绪版本，准备失败时有明确结果。已封存请求和退出前仍在处理的原请求继续引用各自的冻结正文

#### Scenario: 后台结果按实际采用的请求进入历史

- **WHEN** 多条结果在模型流和已准入工具批次期间到达，随后同一执行封存下一模型请求
- **THEN** 旧请求保留原字节，结果作为已登记的结构化非用户输入追加在已闭合的工具批次后，与所取来源版本共同封存。历史和虚线按真实采用位置及其展示边界投影，待交付结果不显示为已采用，不创建用户气泡或重新排列既有历史
