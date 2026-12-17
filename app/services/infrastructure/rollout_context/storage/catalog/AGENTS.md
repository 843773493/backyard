# 目录用途

承载当前 canonical catalog 与其 SQLite 派生索引的存取和完整性边界；canonical 格式与 SQLite 结构采用各自 owner 的版本，不混用编号。

# 可修改内容

- item catalog、消息与 Turn 索引的 SQL 查询和写入。
- 基于不可变 JSONL 的 catalog 完整性校验。

# 不可修改内容

- 不得实现 LangChain、Provider wire 或 UI DTO 投影。
- 不得自动修复已提交 catalog，或保存第二份 canonical 正文。

# 规范

- catalog 与提交链及 JSONL 必须一致；损坏时明确报错。
- 摘要坐标只从 SQLite 定位；需要展示正文时可按本页已选 Item 补读有字节上限的 canonical 正文。

- item轻量投影读取必须显式传入`(session_id, thread_id)`；不得用Session ID冒充Thread或隐式查询main，且冷读不得物化未初始化的rollout。

工具结果名称目录复用 message_search 的可见载体选择，仅查询原 tool_calls 与 item 元数据，不读取 projection content／JSONL 或新建索引。
