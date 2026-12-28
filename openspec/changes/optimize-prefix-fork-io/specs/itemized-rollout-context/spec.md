## MODIFIED Requirements

### Requirement: 每次 Provider 请求必须形成可审计的 ContextAssemblySnapshot

系统 SHALL 为每次 model call 形成在 dispatch 前 sealed 的 `ContextAssemblySnapshot`，记录 `plan_id`、`assembly_id`、`turn_id`、`execution_id`、`model_call_id`、active context view、按逻辑顺序排列的 canonical/request-only `ContextRef` 与 `ToolSetRef` references、应用的 contribution references/order、每个引用的 included/omission reason、tool set manifest、目标 provider/model、编译器版本、精确重放需要的 `hash_algorithm` 与 plan/request hash、可见性策略和 loss/redaction 结果。若使用缓存保持型 source overlay，还 MUST 记录 `history_view_revision`、`source_overlay_epoch`、base source revision/reference、按序 delta references、target/materialized revision、materialization reason 和 overlay hash。sealed snapshot 的 plan 内容不可变；其 lifecycle outcome 可以单独记录为 completed、completed_empty、failed、interrupted 或 unknown。实时请求失败、中断、空输出或执行丢失时也 MUST 能区分“canonical item 未提交”和“request-only overlay 已应用”；snapshot 不得反向成为 canonical history。

detail 正文与 manifest 作为 `context_plan_details` 的一行写入已解析 Thread 的 `rollout/index.sqlite`。`detail_ref` 是规范化为 `{session_id, thread_id, assembly_id, detail_id}` 的逻辑引用。跨 owner Fork 的历史 detail 保留原 ID/ref 与封存 scope，经目标本地 snapshot binding 验证后读取所选正文。新的 detail 由自己的 owner 创建。required detail 缺失或 source/content hash 不匹配必须在 seal/dispatch 前显式失败。

普通调用 MUST 在派发前由原 Saver 冻结当前合法输入、顺序及来源绑定，按因果顺序后台提交。精确重放、审批和不可重复操作只等待各自必要证据。完整 plan/request hash 只用于显式精确重放。正文和引用、长度、适用的校验信息、保留与可用性由同一次 SQLite 事务发布。业务和 projector 不能扫描底层存储，detail store 不保存第二份 canonical 正文。无 Item 时沿原 metadata-only 终态提交。

工作区 runtime owner MUST 在真实 Provider 接线中复用既有 detail owner，以原 typed detail 身份持久化必要且不可重建的正文。sensitive/protection SHALL 只控制访问与默认外部投影，不要求磁盘加密；默认 history/API 仍脱敏。所有 included 正文 MUST 校验身份、长度和 typed owner，另核验独立来源所需的版本和校验信息，required body 缺失或不匹配 MUST 拒绝 seal/dispatch。MUST 删除 AES 加解密、旁挂密文、protected_detail_key 参数、workspace `.context-detail-key` 与 thread `.context-redaction-key`/HMAC 生命周期；MUST NOT 提供旧密文迁移、双读、替代密钥或伪 digest。Provider 原生 opaque encrypted reasoning 与 Gateway 联邦签名/认证密钥不受此要求影响。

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

#### Scenario: 必需的派发前提交失败时禁止请求

- **WHEN** 已承诺精确恢复，但派发前所需的 sealed assembly 或其必要的 source/hash metadata 无法持久化
- **THEN** 系统拒绝发起 Provider request，并返回可诊断的 assembly persistence error，不使用未记录来源的临时请求继续执行

#### Scenario: required detail 写入失败

- **WHEN** exact replay 或 provider dispatch 所必需的 ContextPlanDetailStore 内容写入失败、hash 校验失败或无法绑定到当前 session/assembly
- **THEN** sealed assembly 提交失败，Provider request 不发起；非必需 detail 的失败必须作为 sealed metadata 中的 `availability=unavailable` 显式返回

#### Scenario: Provider 调用后在提交前崩溃

- **WHEN** Provider 已收到 request，但进程退出时缺少已提交完整 canonical projection group 与精确 checkpoint 的模型节点完成证明
- **THEN** 重启按证据将可定位的调用或原执行标记为 `unknown` 或 `execution_lost`，不得伪造 completed/final item；JSONL 已写但 SQLite 未提交的 item 对 reader 不可见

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

- **WHEN** Saver 恢复 `ContextRef` 或 `ContextContribution`，但身份、长度、独立来源要求的版本或摘要与原绑定不一致
- **THEN** projection/dispatch 返回 `source-mismatch` 或 `detail-unavailable`，不发送当前覆盖文件或错误 source 的正文；仅有 ref、hash 或 metadata 不算正文可用

#### Scenario: plan ordinal 决定跨 projector 顺序

- **WHEN** LangChain、native Provider 和 Web history 从同一 snapshot 恢复 canonical item、request-only contribution 及 base→delta overlay
- **THEN** 三者按 Saver 冻结的 `selection[{plan_ordinal, ref}]` 读取，并按持久 `contribution_ordinal` 恢复 contribution 顺序；不得按 `created_at`、`contribution_id`、物理邻接或无条件 prepend request-only refs，顺序冲突必须显式失败

#### Scenario: Saver 是 plan owner

- **WHEN** 业务 service、LangChain projector 或 Provider projector 需要构造请求上下文
- **THEN** 它只能消费 RolloutCheckpointSaver 返回的当前执行冻结视图或已提交 context view/plan/snapshot 和显式 runtime contribution；直接访问 RolloutStorage、AppendWriter 或内部 context reader 必须被拒绝
