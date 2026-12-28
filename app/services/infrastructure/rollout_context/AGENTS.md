# 目录用途

`app/services/infrastructure/rollout_context/` 是 rollout context 的 I/O owner，连接 domain、session path resolver、SQLite/JSONL 和受保护 detail。

# 可修改内容

- 可以实现当前格式的 storage、recovery、assembly、detail、fork、有序 SQLite migration 与 provider request bridge。
- 可以调用受控会话路径解析器和外部 I/O port。

# 不可修改内容

- 不得复制 domain schema/hash，不得实现 LangChain/history 纯映射。
- 未发布 v1/v2 canonical 转换已退出支持，不保留旧 reader/importer；不得创建双写、双 projector 或第二事实源。

# 规范

- 普通续跑沿 [checkpoint](checkpoint/AGENTS.md) 的活动选集准备输入。[assembly](assembly/AGENTS.md) 提交选集与来源，[provider](provider/AGENTS.md) 负责目标投影。内存已采用、事务已提交、上游已接收分别取各自的证据。
- 分支和回退沿[切点的来源状态](../../../../openspec/changes/share-history-selection-and-reconcile-sources/specs/checkpoint-context-branching/spec.md)恢复。先核对历史范围和当前授权，再从最后可见的已派发应用计算变化。来源失效只追加必要的说明，未派发私有帧不能成为后继基准。
- 清理从 `checkpoint/owner/context_details.py` 的 `retire_settled_request_replays` 进入。引用资格由 `assembly/replay_retention.py` 在写事务内复核。旧切点读取历史和已采用的来源版本，精确重试才要求原封存正文。
- 失败必须暴露 source-mismatch、detail-unavailable 或 recovery_required 等明确错误。
- 所有新 source 子目录都必须有自己的四段式 `AGENTS.md`，并保持依赖只指向 domain/port。
