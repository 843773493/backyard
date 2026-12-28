# 目录用途

承载当前 canonical catalog 与其 SQLite 派生索引的存取和完整性边界；canonical 格式与 SQLite 结构采用各自 owner 的版本，不混用编号。

# 可修改内容

- item catalog、消息与 Turn 索引的 SQL 查询和写入。
- 基于不可变 JSONL 的 catalog 完整性校验。

# 不可修改内容

- 不得实现 LangChain、Provider wire 或 UI DTO 投影。
- 不得从 JSONL 推断提交、Turn、视图成员、授权或执行状态，也不得保存第二份 canonical 正文。

# 规范

- 精确读取严格校验 catalog、提交链与 JSONL。历史和新请求通过 `read_available_items` 读取已授权的选集，逐项返回可用正文和缺口。仅在原提交范围及身份可复核时原子重建派生定位与展示投影，不改写历史。
- 摘要坐标只从 SQLite 定位。Turn 分页和定点预览读本页的有界投影，仅短内联正文按原上限补读。正式摘要的精确读取在同一快照按顺序核对采用者、派生执行、最终调用及全部输出，分别限制读取量和展开后的 UTF-8 字节，不依赖临时候选。
- Composer 预测的取材在同一快照内由当前选集、精确完成 Turn 和权威最终 Item 定位。正文只取需求、最终回复、较早用户意图及已采用摘要；按字段裁剪，canonical 补读仍使用原 Item 的有界读取。
- 已采用摘要可以在逻辑历史中排在本轮用户根消息之后，其取材以权威最终 Item 为界。
- 尚未物化的快捷 Fork 从发布回执取得共享段，按各段冻结的视图和提交位置查找命名正文，只补读已选中 Item，不因取材创建目标 rollout。

- item轻量投影读取必须显式传入`(session_id, thread_id)`；不得用Session ID冒充Thread或隐式查询main，且冷读不得物化未初始化的rollout。

工具结果名称目录复用 message_search 的可见载体选择，仅查询原 tool_calls 与 item 元数据，不读取 projection content／JSONL 或新建索引。
