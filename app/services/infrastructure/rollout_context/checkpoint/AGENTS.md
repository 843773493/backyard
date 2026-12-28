# 目录用途

`checkpoint/` 负责当前 canonical checkpoint persistence、view projection、fork 和 compaction adapter。

# 可修改内容

- 可以实现 checkpoint/view/branch 的 adapter 和已提交 Item anchor 操作。
- 可以调用 rollout storage 与 domain identity。

# 不可修改内容

- 不得实现 v1 runtime fallback、Provider normalization 或 LangChain 纯映射。
- 不得把 checkpoint message projection 作为 canonical item 事实源。

# 规范

- durable 操作绑定已提交 anchor，history-only 变化不得隐式物化 source overlay。
- 活动执行由 `ExecutionWrites` 串行接纳图、正文和来源。普通工具续跑从 `ActiveSelection` 取得已采用前缀与当前尾部，`GraphTail` 维护图位置。后台提交只确认持久位置，不能把较新的内存采用状态退回旧位置。
- 退出执行时，只有最后一次调用已确认接收、完成且写入结清，才把已提交的选集、冻结投影和目录交给同一 Saver 的有界缓存。新执行独占领取，重核存储、分支、派发、选集和来源，授权和工具状态按本次准入重新取得。取消、重启和 Fork 不移交。
- `ActiveSelection.known_items_by_id` 用于按身份查找已接纳的载体，包含未选成员。请求顺序取 `selected_items()`，沿用已闭合前缀并核对新增工具组。压缩试算可读尚未闭合的 `selected_tail()`，不得据此派发。
- `GraphTail` 按任务路径、任务身份和槽位更新内存进度，读取或推进时才生成有序快照。仅核验位置用 `checkpoint_id`；合并内存进度不能跳过业务提交或改写已交付的快照。
- 写入容量只继承仍存活且经确认的不可变前缀。对象地址位图随原快照失效，计量候选单独复制，只有受理后才能推进。不能跨执行或在重建后按旧地址抵扣。
- 需要持久证据的操作按所属位置等待写入。窗口外的审批、重试通知等若直接改变活动视图，必须经原 owner 结清写入并使旧选集失效。外部提醒的真实序号可能落在内存预分配的尾部，准备请求时在同一快照核对提醒位置，变化后重新读取真实选集。冷恢复只承认已提交事实。
- 采用摘要等待当前图父检查点的接纳位置。压缩试算和提交共用同一份包装及有序输出引用，模型预算取展开正文。检查点消息按提交的逻辑顺序恢复，不能按 Item 物理追加顺序重排。
