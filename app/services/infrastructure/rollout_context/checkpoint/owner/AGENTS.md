# 目录用途

`owner/` 是 Saver 的 context owner 族：draft plan 生命周期、assembly detail/dispatch、
source overlay 与 CSM 控制状态、reconciliation ledger、resource activation 持久化，
以及把它们组合为唯一 context owner facade 的 provider projection 边界。

# 可修改内容

- 可以维护 draft plan registry、detail/dispatch owner 与 assembly seal 前的校验。
- 可以维护 source overlay runtime、CSM 控制状态与 reconciliation ledger 的 owner 端口。
- 可以维护 resource activation snapshot 在 Saver 侧的持久化 port。

# 不可修改内容

- 不得让多个文件并行保留同一 plan/assembly/view owner 事实。
- 不得直接实现 LangChain/Provider wire 编码或 v1 fallback。
- 不得为旧 import 路径提供 re-export 垫片或兼容别名。

# 规范

- context owner 只拥有 plan/assembly/view port，持久化细节归 durable 与 storage owner。
- 每个 owner 事实源唯一；发现双 owner 必须合并，不得并存。
- 请求退役资格沿 [请求保留规则](../../../../../../openspec/specs/itemized-rollout-context/spec.md#requirement-每个-thread-保留一份已结清的完整请求以恢复续聊前缀) 判断。详情 GC 保护当前 assembly、activation 及历史证据实际依赖的详情；引用检查和 tombstone 沿原线程写锁提交，物理删除在锁外执行并可重试。显式 None namespace 用于后台遍历该 Thread 库的全部过期详情 namespace，不物化空 rollout。


- `runtime_execution.py` 的已接受用户／内部消息 reader 同次返回真实 admission 和 HumanMessage；消费者直接核原绑定，不先重复查询 admission。用户正文与准入沿 execution owner 的同一只读快照取得，内部 notice／seed／derived 仍保留冻结 preimage 和引用边界校验。
- Job 用户输入准入由 `open_user_input_snapshot` 取得原存储快照，显式传给正文与队列 reader，保持同次读取的一致性；未物化时沿用缺失准入的 KeyError。快照不得跨异步等待或附件结算，不为复用快照跳过正文、hash、owner 与冻结输入校验。
