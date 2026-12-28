# 目录用途

`assembly/` 负责 v2 ContextRequestPlan 与 ContextAssemblySnapshot 的 seal、manifest 和恢复适配。

# 可修改内容

- 可以实现 assembly 生命周期、selection manifest 和 terminal outcome 的持久化适配。
- 可以调用 domain 计划/引用值对象与 storage port。

# 不可修改内容

- 不得读取 v1 artifact，不得生成 LangChain message 或 Provider tools。
- 不得成为 canonical item payload 的第二事实源。

# 规范

- `content_store.py` 在 `context_assemblies.snapshot_json` 保存压缩字节。普通采用用 AA01 单帧 Zstd，带校验和，只从选集恢复工具定义，禁止附加精确重放尾部。精确请求与退役证据沿用 AC05。精确冷读校验原 hash，退役清单从原封存行取得身份，精确冷读返回 `context-request-expired`。Fork 的历史证据保留原 owner。旧内容编码由存储迁移目录负责解码。
- 普通采用的 `_adopted.seal_binding.prefix.state.frames` 由本目录维护索引 v1。按本次选集中 canonical 引用的实际顺序展开单项连续段，多项消息保留完整分组，来源和特殊回执保留原帧。复用前驱需同时证明选集和帧继承，冷读重新投影并核验稳定前缀。派生请求与精确封存保留完整帧。
- [完整请求按实际引用保留](../../../../../openspec/changes/optimize-agent-tool-continuation/specs/itemized-rollout-context/spec.md#requirement-完整请求按实际引用保留)。普通续聊使用已提交的前缀和来源，不能因请求是最近一份就保留精确副本。
- 生产入口按 ID 恢复单份精确请求，诊断列表读取清单摘要。读取全部仍保留正文的快照只在测试装具中使用。
- 普通采用由领域 `AdoptedSelection` 绑定本次身份与有序引用。`selection_ranges.py` 在原写入事务中逐项核验新增成员，只有计划位置连续、段长和间隔一致的完整选段可以合并。读回按冻结页排除间隔并保留显式例外，不能从首尾或活动缓存的全部 Item 推断选集。共享 Fork 的引用可以绑定到子 Thread，正文仍归来源段。只有全部历史引用都已核对本地目录，才可沿此前驱只核对尾部。
- v91 由 `context_range_roots` 固定共享目录的切点、跨度和成员数。短选集和可合并尾段留在 `context_assembly_ranges`，普通追加只发布新增稳定段。反查与恢复共用冻结目录，退役只释放已无任何请求引用的后缀。冷恢复同一次准备只复用已验证的本地正文。
- 当前 Turn 根、引导、任务、提醒、来源和附件锚点从 `context_assembly_explicit_selections` 定位。旧轮的普通用户根可以进入本次冻结页的选段。按任意 Item 反查采用请求用 `selected_item_assemblies`，核对原页归属。仅还原完整选集时展开 `context_assembly_selections`。
- 派发必须取得本次 seal 绑定。普通续跑按写入队列要求的提交位置放行，精确重放须先提交完整封存。清单或身份不一致时拒绝派发。
