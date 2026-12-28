## MODIFIED Requirements

### Requirement: Rewind 与 compaction 必须遵守模式和恢复 role

系统 SHALL在rewind时从目标checkpoint恢复版本化tracking registration，按snapshot、tracked、untrack语义重建active view，并提交`PendingPrefixEpochTransition(reason=rewind)`；compaction提交summary/view时登记对应`reason=compaction` transition。pending transition没有wire bytes且不是applied epoch。下一次实际采用 tracked 来源时 SHALL 在活动视图中一并确定恢复事实、首个新前缀和 transition 消费。写入器在同一事务发布这三者，普通请求可先在内存推进。采用前失败保留原 transition 且不派发，采用后持久化失败按实际已发状态处理，不能当作未发出。同epoch或`tail_only`恢复/物化source必须保留独立逻辑item并按来源分组合同投影为user消息；只有真实新epoch中`root_eligible`受信source的完整有效状态可合并唯一system root。

任何会用于继续执行的 rewind、compaction、replay 或 Fork 目标 view SHALL 在创建 view 或 pending transition 前验证该操作适用的工具协议边界。用户工具 Item Fork 的准入及其子分支已冻结的缺失关系按 `checkpoint-context-branching` 的「用户可从已提交的工具参数或结果创建分支」处理。其它新切断的配对 SHALL 返回 `tool-protocol-boundary-conflict`，保持旧 view 与 transition，返回最近安全锚点元数据。所有 Provider dispatch 均要求实际封存请求已经合法配对。

#### Scenario: 有排队写入时回退

- **WHEN** 用户发起回退，原视图尚有未落盘的末尾更新和压缩观察
- **THEN** 先按原控制规则停止旧代继续接纳，等待切换所需的原序列与依赖，锁内复核精确目标后提交新视图。仅恢复目标位置仍可见的来源。新视图生效后，旧代的确认、候选和迟到工具结果均不能改写它

#### Scenario: rewind anchor 切入 tool 调用组

- **WHEN** rewind anchor保留assistant tool-call group却排除其中任一匹配terminal result
- **THEN** 系统返回`tool-protocol-boundary-conflict`，不改变active view、不创建pending prefix epoch transition，并向调用方返回可重选的安全anchor metadata

#### Scenario: snapshot 被 rewind 移除

- **WHEN** snapshot activation item 位于 rewind cutoff 之后
- **THEN** 该 item 从 active view 消失，系统不读取文件、不重新追加也不创建 tracking registration

#### Scenario: tracked revision 被 rewind 移除

- **WHEN** rewind 目标 checkpoint 仍包含 tracked registration，但其最新已注入 revision 不在重建后的 active view
- **THEN** 下一次真正model-call preparation从activation coordinator冻结的ResourceRegistry内存snapshot取得当前published revision，在内存一起采用恢复事实、首个 rewind epoch assembly 与 transition 消费，再由写入器原子提交；`root_eligible`可进入新root，`tail_only`按来源分组合同投影为user消息；snapshot不可用时保留rewind view/pending transition但不追加item或dispatch，且不读取文件、网络或其它provider

#### Scenario: 回到自动来源首次登记之前

- **WHEN** AGENTS 或自动 instruction 来源首次在 input checkpoint 之后的 preparation 登记，而 rewind 目标控制快照尚无该来源；自动 instruction 包括 Agent 基础说明、运行时身份、CSM 协议、Skill catalog metadata 及已启用工具的团队、Todo、Filesystem、compact 规则
- **THEN** 原 owner 仅保留该自动来源已有的 tracking 声明，清空后来观察、applied revision 与选择序号；下一次 preparation 从所属 owner 的本次冻结发布版本重新装配。已有 untracked 声明不得自动激活；Skill 正文等显式激活来源仍按目标历史边界停用，不因 root 资格、source ID 前缀或重复 register 恢复。旧 canonical item、assembly 与 request hash 保持不变

#### Scenario: untrack 状态参与 rewind

- **WHEN** rewind 目标 checkpoint 位于一次 untrack 之前或之后
- **THEN** 系统分别恢复该 checkpoint 当时的 tracked 或 untracked 状态，不使用进程当前内存状态覆盖 checkpoint 因果顺序

#### Scenario: 显式snapshot转换参与rewind

- **WHEN** Skill由tracked显式切换为snapshot，随后rewind到转换前或转换后的checkpoint
- **THEN** 系统分别恢复当时的tracked或snapshot状态；转换后的snapshot不自动恢复被移出的正文，不能因历史上曾tracked而重新启用追踪

#### Scenario: 编辑回退到模式转换前的 Turn

- **WHEN** 正常执行已产生多个 Turn 及 tracked／snapshot／untrack 转换，用户从正式编辑入口回退到指定 Turn 输入之前，包括连续回退
- **THEN** canonical 内容与 activation 引用沿来源 checkpoint 和精确 cut 恢复，追踪控制态沿该 Turn 输入前的冻结 state header 恢复；两种 checkpoint 身份由同一 owner 的 typed intent 与控制事件绑定并在同一事务校验提交，不使用最新来源 checkpoint 的后续模式覆盖历史控制态，也不改写旧 assembly 或封存追踪字段

#### Scenario: compaction 物化 tracked source

- **WHEN** active source 为 `A(base) + A→B(delta) + B→C(delta)` 且 compaction 实际重建上下文
- **THEN** compaction先提交view/pending transition，下一次实际模型请求在内存一起采用以 C 为完整内容的新 revision、首个 compaction epoch assembly 与 transition 消费，再由写入器原子提交；`root_eligible`只在新root投影一次，`tail_only`保留独立逻辑item并按来源分组合同投影为post-user消息，旧链保留审计引用

#### Scenario: compaction 处理 snapshot 或 untracked 内容

- **WHEN** compaction 遇到 active view 中的 snapshot 或 untracked Skill 内容
- **THEN** 系统只能使用已提交 item/detail决定是否携带，不重新读取 `SKILL.md`，CSM 不执行自动恢复
