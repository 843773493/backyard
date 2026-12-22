## MODIFIED Requirements

### Requirement: 每次 Provider 请求必须形成可审计的 ContextAssemblySnapshot

系统 SHALL 为每次 model call 形成在 dispatch 前 sealed 的 `ContextAssemblySnapshot`，记录 `plan_id`、`assembly_id`、`turn_id`、`execution_id`、`model_call_id`、active context view、按逻辑顺序排列的 canonical/request-only `ContextRef` 与 `ToolSetRef` references、应用的 contribution references/order、每个引用的 included/omission reason、tool set manifest、目标 provider/model、编译器版本、`hash_algorithm`、plan/request hash、可见性策略和 loss/redaction 结果。若使用缓存保持型 source overlay，还 MUST 记录 `history_view_revision`、`source_overlay_epoch`、base source revision/reference、按序 delta references、target/materialized revision、materialization reason 和 overlay hash。sealed snapshot 的 plan 内容不可变；其 lifecycle outcome 可以单独记录为 completed、completed_empty、failed、interrupted 或 unknown。实时请求失败、中断、空输出或执行丢失时也 MUST 能区分“canonical item 未提交”和“request-only overlay 已应用”；snapshot 不得反向成为 canonical history。

detail 正文与 manifest 作为 `context_plan_details` 的一行写入已解析 Thread 的 `rollout/index.sqlite`。`detail_ref` 是规范化为 `{session_id, thread_id, assembly_id, detail_id}` 的逻辑引用。跨 owner Fork 的历史 detail 保留原 ID/ref 与封存 scope，经目标本地 snapshot binding 验证后读取所选正文。新的 detail 由自己的 owner 创建。required detail 缺失或 source/content hash 不匹配必须在 seal/dispatch 前显式失败。

assembly snapshot metadata MUST 在 provider dispatch 前通过 `RolloutCheckpointSaver` 持久化；业务层和 projector 只能消费 Saver 提供的已提交 plan/snapshot，不得直接扫描 `RolloutStorage`、`AppendWriter` 或内部 context reader。若 snapshot 或 required detail reference 无法持久化，系统不得发起 provider 请求。provider 结果、canonical item、Turn finalization 和 assembly outcome 的提交 MUST 遵守 sealed-before-dispatch 与 terminal convergence 两阶段 JSONL/SQLite 收敛边界；没有 item 时使用 `commit_kind=terminal_convergence`、`commit_mode=metadata_only`，不能另造 `metadata_only` commit kind。`plan_hash` 必须是 provider-neutral canonical plan 的 hash，同一 plan 在不同 provider projector 中可比较；`request_hash` 必须覆盖具体 projector 的规范化 request，但排除 provider request ID、时间戳、认证和 retry identity，仅在相同 projector/provider profile 内用于 exact replay。request-only prompt、middleware 输入和完整渲染 prompt 只有在需要精确重放时才进入工作区会话节点内有界、受保护的 detail store；detail 正文和引用、长度、hash、retention、availability 由同一次 SQLite 事务发布。detail store 不得成为 canonical Item 正文的第二事实源。

工作区 runtime owner MUST 在真实 Provider 接线中复用既有 detail owner，以原 typed detail 身份持久化一份精确正文。sensitive/protection SHALL 只控制访问与默认外部投影，不要求磁盘加密；默认 history/API 仍脱敏。所有 included 正文 MUST 校验 source_revision、content_hash、content_length、版本与 typed owner，required body 缺失或不匹配 MUST 拒绝 seal/dispatch。MUST 删除 AES 加解密、旁挂密文、protected_detail_key 参数、workspace `.context-detail-key` 与 thread `.context-redaction-key`/HMAC 生命周期；MUST NOT 提供旧密文迁移、双读、替代密钥或伪 digest。Provider 原生 opaque encrypted reasoning 与 Gateway 联邦签名/认证密钥不受此要求影响。

#### Scenario: 单份精确 detail 跨工作区后端重启恢复

- **WHEN** 正式 Provider 入口冻结并 seal required activation detail，随后同工作区后端重启
- **THEN** 真实 container/runtime 不依赖密钥文件即可从同一 detail owner 恢复精确 sealed 正文，并校验原 hash、length、source revision 与 owner；默认 history/API 不返回敏感正文

#### Scenario: 正文缺失或篡改不能伪装恢复成功

- **WHEN** sealed required detail 缺失、正文 hash/length 不匹配、版本不支持或 typed owner 冲突
- **THEN** restore/dispatch 明确失败，不重读当前 Registry/source、不重建旧正文、不发送 Provider 请求，也不删除 fresh 数据掩盖 writer 错误

#### Scenario: 同一历史生成不同 Provider 请求

- **WHEN** 同一个 active view 分别编译为 LangChain request 和原生 Provider item request
- **THEN** 两个 assembly snapshot 共享相同的 item identity/order 和 provenance，但分别记录目标 codec、tool schema 和 loss 结果

#### Scenario: middleware 详情预留

- **WHEN** 将来某个扩展按 item 请求显示“由哪个 middleware 产生、使用了哪个版本和哪些输入”
- **THEN** 服务可以通过 assembly/item/source reference 展开受权限和 retention policy 限制的详情；本 capability 不要求现在实现具体前端页面

#### Scenario: assembly 持久化失败时禁止请求

- **WHEN** ContextRequestPlan 已生成，但 sealed assembly 或其必要的 source/hash metadata 无法持久化
- **THEN** 系统拒绝发起 Provider request，并返回可诊断的 assembly persistence error，不使用未记录来源的临时请求继续执行

#### Scenario: required detail 写入失败

- **WHEN** exact replay 或 provider dispatch 所必需的 ContextPlanDetailStore 内容写入失败、hash 校验失败或无法绑定到当前 session/assembly
- **THEN** sealed assembly 提交失败，Provider request 不发起；非必需 detail 的失败必须作为 sealed metadata 中的 `availability=unavailable` 显式返回

#### Scenario: Provider 调用后在提交前崩溃

- **WHEN** Provider 已收到 request，但进程退出时缺少已提交完整 canonical projection group 与精确 checkpoint 的模型节点完成证明
- **THEN** 重启将该 model call/assembly 标记为 `unknown` 或 `execution_lost`，不得伪造 completed/final item；JSONL 已写但 SQLite 未提交的 item 对 reader 不可见

#### Scenario: detail store 丢失

- **WHEN** 历史仍有 assembly/source reference，但有界 detail store 中的完整 prompt 或 middleware 输入已过期或不可读
- **THEN** 默认历史仍可读取 canonical item 和安全 provenance summary，并明确返回 detail-unavailable，不从当前 middleware 配置重新伪造旧详情

#### Scenario: 敏感 detail 精确持久化且默认投影脱敏

- **WHEN** owner seal `sensitive=true` 的 detail 并在重启后恢复
- **THEN** 同一 detail 文件保存并恢复精确正文、hash/length 与 typed owner，不产生 key、HMAC 或旁挂密文；默认 history/API 仅返回策略允许的安全 metadata，读取 detail 仍需显式权限

#### Scenario: detail store 拒绝父级 symlink 和路径越界

- **WHEN** resolved SessionThread node 到 assembly/detail target 的任一父组件是 symlink，或 realpath 超出 workspace/session/thread containment
- **THEN** write/read/root 统一返回 detail path error，不跟随 symlink，不写入或读取越界文件

#### Scenario: contribution source hash 校验

- **WHEN** Saver 恢复 `ContextRef` 或 `ContextContribution`，但正文、`source_revision`、逻辑 `content_length` 或 `content_hash` 与 sealed plan 不一致
- **THEN** projection/dispatch 返回 `source-mismatch` 或 `detail-unavailable`，不发送当前覆盖文件或错误 source 的正文；仅有 ref、hash 或 metadata 不算正文可用

#### Scenario: plan ordinal 决定跨 projector 顺序

- **WHEN** LangChain、native Provider 和 Web history 从同一 snapshot 恢复 canonical item、request-only contribution 及 base→delta overlay
- **THEN** 三者按 Saver 冻结的 `selection[{plan_ordinal, ref}]` 读取，并按持久 `contribution_ordinal` 恢复 contribution 顺序；不得按 `created_at`、`contribution_id`、物理邻接或无条件 prepend request-only refs，顺序冲突必须显式失败

#### Scenario: Saver 是 plan owner

- **WHEN** 业务 service、LangChain projector 或 Provider projector 需要构造请求上下文
- **THEN** 它只能消费 RolloutCheckpointSaver 返回的已提交 context view/plan/snapshot 和显式 runtime contribution；直接访问 RolloutStorage、AppendWriter 或内部 context reader 必须被拒绝
