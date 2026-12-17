# 目录用途

`assembly/` 负责 v2 ContextRequestPlan 与 ContextAssemblySnapshot 的 seal、manifest 和恢复适配。

# 可修改内容

- 可以实现 assembly 生命周期、selection manifest 和 terminal outcome 的持久化适配。
- 可以调用 domain 计划/引用值对象与 storage port。

# 不可修改内容

- 不得读取 v1 artifact，不得生成 LangChain message 或 Provider tools。
- 不得成为 canonical item payload 的第二事实源。

# 规范

- `content_store.py` 用 AC05 编码精确请求与历史证据，沿用 SQLite 列名 `context_assemblies.snapshot_json` 保存压缩字节。精确冷读校验原 hash，退役清单从原封存行取得身份，精确冷读返回 `context-request-expired`。Fork 的历史证据保留原 owner。旧内容编码由存储迁移目录负责解码。
- 完整封存、活跃引用与退役后的历史证据遵循 [itemized-rollout-context 的请求保留规则](../../../../../openspec/specs/itemized-rollout-context/spec.md#requirement-每个-thread-保留一份已结清的完整请求以恢复续聊前缀)。
- 生产入口按 ID 恢复单份精确请求，诊断列表读取清单摘要。读取全部仍保留正文的快照只在测试装具中使用。
- selection 只在 assembly scope 产生，seal 前不得 dispatch；manifest 不一致必须 fail-closed。
