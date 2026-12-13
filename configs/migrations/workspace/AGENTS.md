# 目录用途

保存 Workspace 配置域的 JSONC 文档和 SQLite 配置快照版本转换。

# 可修改内容

- 维护已核实来源到当前配置节点的转换。SQLite 快照转换使用调用方提供的候选连接。

# 不可修改内容

- 普通 loader 只接收当前格式。数据库 schema 增量归数据库 owner。

# 规范

- v3 来源用于用户明确授权的 dev 恢复，不构成已发布版本支持声明。
- 跨文件与 SQLite 的锁、备份、冻结来源、发布及恢复归 [maintenance/](../../maintenance)。
