## ADDED Requirements

### Requirement: Agent 能发现工作区和会话并沿原入口选读历史

内置记忆助手 SHALL 默认装配 `discover_workspaces` 与 `search_resources`，其他 Agent 沿现有工具策略使用相同入口。Agent SHALL 能在发起 Thread 中发现当前 Gateway 已登记的工作区（包括导入的远端工作区），并按会话标题、Thread 名称或消息正文在已选范围查询。工作区发现 SHALL 只读原登记及导航元数据。资源查询 SHALL 复用 Quick Access 的范围和分页合同，省略范围时只查发起工作区，跨工作区使用明确选集或用户明确要求的 `all`，无命中、拒绝和失败 MUST NOT 自动扩大范围。

Agent SHALL 能用搜索命中的精确 Thread URI 调用 `read_thread_evidence`，或用已有的 Session／目录资源引用调用 `read_context` 支持的视图。历史正文读取和续页 SHALL 继续使用所属历史 owner、原连接选择和既有读取检查，包括跨 Gateway 的 `read`。查询消息正文的搜索也 SHALL 沿原领域搜索授权。发现结果 MUST NOT 替代正文读取检查。用户无须预先提供 Thread ID、切换工作区或在目标端创建 Thread。

#### Scenario: 从当前 Thread 找到远端同名会话

- **WHEN** 用户以工作区名和会话标题指向一个远端会话，其他工作区也有同名会话
- **THEN** Agent 可先发现目标工作区，再在明确范围内搜索并用命中的精确 URI 读取该 Thread 历史，无需用户提供 ID；如果现有 `read` 被撤销，后续正文读取沿原入口返回拒绝

### Requirement: 现有记忆工具支持指定工作区与 Home

`read_memory` 与 `manage_memory` SHALL 支持显式工作区目标 `(gateway_id, workspace_id)`，并沿原路由保留连接选择。省略目标时 SHALL 使用发起工作区。跨 Gateway 请求 SHALL 经入口 Gateway 转交目标 Gateway，由目标 Gateway 核对工作区直接归属及可路由性，再调用目标 Workspace 的记忆 owner。同 Gateway 请求由该 Gateway 交给目标 Workspace。Gateway SHALL 复用现有连接认证及路由。发起 Workspace SHALL 使用真实执行身份检查原 Agent 工具策略，并沿用写入确认。确认 SHALL 对应解析后的目标、操作、正文与受众，目标变更须按原确认规则重新处理。目标端 SHALL 使用已认证的调用身份及路由核验结果，MUST NOT 依赖模型或请求正文自报的身份，或要求目标 Workspace 已有或新建 Thread。系统 MUST NOT 新增记忆读写 capability、授权配置字段、额外 ACL 或授权流程。

创建时省略受众或指定 `audience="workspace"` SHALL 写入目标工作区，`audience="home"` SHALL 写入目标工作区所属 Home 的共享范围。多个工作区共用后端时，操作仍 SHALL 使用实际目标工作区身份。查询、更新和撤回 SHALL 按目标工作区可见范围及 `memory_id` 寻址，更新和撤回沿原受众处理。目标歧义、不可达或所选连接失效时 MUST NOT 改投其他连接或回写发起工作区。

写入 SHALL 使用发起 owner 生成并冻结的稳定操作身份。目标记忆 owner SHALL 在同一次记忆事务提交变更与回执，幂等核对已认证的发起归属、操作身份、目标工作区和原写入内容。相同身份及内容的重试 SHALL 返回原回执，相同身份的不同目标或内容 SHALL 在各自负责核对的 owner 处显式拒绝。首次核验未确认时，`manage_memory` SHALL 返回 `status: "unknown"` 和原 `operation_id`。发起工作区可用 `read_memory(write_operation_id=...)` 沿原目标、连接及身份核验。回执不可查或先前请求仍在途时 MUST NOT 当作明确未提交，也不以新操作身份补写。

#### Scenario: 从一个工作区读写另一个工作区及其 Home

- **WHEN** Agent 在 A 的 Thread 中选择 B 为目标，分别创建工作区记忆和 Home 共享记忆，随后按返回的 `memory_id` 查询、修改或撤回
- **THEN** 操作由 B 的记忆 owner 提交并回执。B 读取两种记忆，同 Home 的其他工作区只读取这次写入的 Home 共享记忆。若 A 与 B 属于不同 Home，A 的自动 CSM 视图不随 B 的提交变化

#### Scenario: 记忆写入期间所选连接断开

- **WHEN** 请求已发往目标，所选连接在目标回执送达前断开
- **THEN** 发起端报告结果未知，恢复后沿原连接及操作身份核验目标回执，其他连接和发起工作区均不会收到替代写入

#### Scenario: 同一创建请求重复到达目标

- **WHEN** 首次提交成功但未送达回执，两次恢复请求携带同一个操作身份到达目标 Workspace
- **THEN** 目标只创建一条记忆并返回同一 `memory_id` 和原提交结果；使用同一身份修改正文、动作或受众时返回冲突，记忆不再变化

### Requirement: 跨端历史任务可以显式指定派生记忆目标

历史任务 SHALL 仅在用户显式选择长期记忆输出时发布记忆，输出可独立指定目标工作区和 `workspace` 或 `home` 受众。目标解析 SHALL 复用记忆工具的归属规则。任务 SHALL 独立冻结发布工作区、连接和受众，并复用原派生发布及回执流程。任务执行和工具策略检查仍归发起 Workspace，记忆发布不依赖目标 Thread。派生条目 SHALL 保留本次取材中仍有效的来源引用，MUST NOT 借普通记忆写入将提取结果改标为用户独立写入。

发起 Workspace SHALL 沿原取材连接、原联邦主体与历史 owner 复核来源。发布到其他 Home 时，发起 Workspace SHALL 在发送发布前保留可恢复的来源观察及交付引用，沿原目标 Gateway 路由递交已确认的失效事实。目标记忆 owner SHALL 用发布身份及来源引用应用失效，并仅撤出受影响的贡献。目标 Workspace MUST NOT 复用发起端的连接 ID 自行重读来源。重启或断线恢复后 SHALL 沿各自原连接补核并重试未确认的撤回，直到目标 owner 确认结算。普通 CSM 继续读取目标端当前有效视图，不同步发起跨端复核。

#### Scenario: 取材工作区与记忆发布目标不同

- **WHEN** 用户从 A 读取 B 的历史并将长期记忆输出到 C 所属 Home，只有 A 分别连接 B、C，且 C 暂时断线期间 B 撤回原读取权
- **THEN** C 可在没有目标 Thread 的情况下接收原发布。A 沿原取材连接确认来源失效，恢复后沿原发布连接补交撤回。C 结算后，后续实际 Provider 请求不再携带该失效记忆，独立手工记忆及有效来源支撑的记忆继续生效

## MODIFIED Requirements

### Requirement: 共享记忆由后端存储并经 CSM 发布

同一 Backyard Home 的后端 SHALL 提供一个共享、版本化的 SQLite 记忆存储。该存储 SHALL 保存用户直接写入的记忆、派生记忆、来源引用、发布范围和日常提取的成功输入回执。全量任务的续点与覆盖进度 SHALL 只由原持久任务引用和保存。原始会话、诊断和任务产物继续归各自 owner。跨端历史授权 MUST NOT 隐式合并不同 Home 的记忆库。

每次记忆查询和 CSM 发布均 SHALL 按其目标工作区的有效受众过滤。普通 Thread 的自动发布视图只来自所属 Home。显式读取远端记忆 MUST NOT 合并不同 Home 的存储，或让远端记忆自动成为发起 Thread 的 CSM 来源。重复提取 MUST NOT 自动覆盖用户对同一身份的更正或撤回。

记忆 owner SHALL 发布有界、确定顺序、带稳定修订的只读视图。普通 Thread SHALL 通过现有 CSM 跟踪该视图，使用现有结构化来源封装，以 `tail_only` 的参考数据投影给模型。后台提取、重试或空事务在有效视图未变时 MUST NOT 改变其修订或已提交前缀。新的模型派发 MUST NOT 使用已撤回或超出当前可见范围的记忆。日常模型请求 MUST NOT 为此枚举历史、等待提取或查询远端工作区。记忆来源帧不得作为聊天压缩或下一次历史提取的对话证据。

#### Scenario: 空提取不扰动正在使用的记忆

- **WHEN** 一次提取成功但没有改变任何有效记忆
- **THEN** 日常提取可以提交成功输入回执，普通 Thread 的 CSM 记忆修订和未变化的请求前缀保持稳定

#### Scenario: 同一 Home 的两个工作区消费记忆

- **WHEN** 记忆 Agent 发布一条有效记忆，两个工作区各自发起普通模型请求
- **THEN** 两个工作区各自经 CSM 读取同一份有界视图，获得同一有效修订，且不会重复扫描产生这条记忆的历史

#### Scenario: 用户更正一条共享记忆

- **WHEN** 获准的记忆工具按稳定身份更新或删除一条已发布记忆
- **THEN** 工具返回提交结果，下一有效 CSM 修订按实际提交的内容更新，随后重跑同一来源提取不能恢复被更正或删除的旧内容

#### Scenario: 跨端历史任务显式输出长期记忆

- **WHEN** 用户要求完整处理远端工作区的可读历史，并显式选择长期记忆作为输出
- **THEN** 目标记忆 owner 按所选范围提交派生条目，并保留有效的冻结来源引用
