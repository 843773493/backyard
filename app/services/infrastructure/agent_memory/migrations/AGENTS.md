# 目录用途

保存 Agent 记忆 SQLite 的有序迁移。

# 可修改内容

新增已登记版本之间的 SQL 迁移。

# 不可修改内容

不在此实现业务调度，不修改已登记历史步骤。

# 规范

由记忆库 owner 显式登记迁移，使用 SQLiteStateDatabase 的备份与事务。
