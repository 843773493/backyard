## 目录用途

承载 canonical rollout 的逻辑 pruning 操作和 Workspace 清理到期索引；逻辑 compaction/view 边界由 checkpoint adapter 调用统一事务。

## 可修改内容

可修改 checkpoint/view pruning 的候选、引用保护、元数据及有界清理调度。到期索引记录调度身份和时间。仅外置工具文件登记发布身份、暂存名和摘要，保留资格由原 rollout 执行与引用核实。

## 不可修改内容

不得实现 canonical domain schema、LangChain/Provider 映射、业务规则、一次性 v1 import 或第二套持久化事实源。

## 规范

改写 rollout 的操作必须使用 RolloutStorage 的锁、offset 不变量和显式状态提交。已提交 canonical JSONL 字节、item sequence 和 locator 永久不可变。源码注释使用中文。

有序 SQLite 迁移由配置维护入口在 Workspace 停写、取得独占进程所有权后调用原清理索引 owner。各运行进程共享当前结构。
