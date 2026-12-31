# 目录用途

保存 Workspace 配置域的 JSONC 文档和 SQLite 配置快照版本转换。

# 可修改内容

- 维护已核实来源到当前配置节点的转换。SQLite 快照转换使用调用方提供的候选连接。

# 不可修改内容

- 普通 loader 只接收当前格式。数据库 schema 增量归数据库 owner。

# 规范

- v3 来源用于用户明确授权的 dev 恢复，不构成已发布版本支持声明。
- Workspace v6→v7 支持用户确认的 0.0.76（`4123da12d`）配置。沿现有离线维护入口升级 JSONC 和 SQLite 配置正文，不提升 SQLite 结构版本。
- Workspace v7 已识别的旧 `runtime.team.enabled` 按用户裁定在原维护入口直接退役。保留已有插件绑定、候选其余设置和业务数据。此清理沿用配置 v7 和原 SQLite 结构。
- Insiders 1.0.23（`d35ea6a01`）及已登记的开发来源（`acd717d86`）通过 v7 快照维护退役内置的 `manage_memory` 确认项。只处理已核验的冻结 inline，保留各层同值覆盖及 Agent 策略。私有输入先由原入口完成移交。
- Windows Insiders 1.0.5（`ce49d2fcb`）的 Workspace v7 冻结快照可退役已核实来自内置来源的 `llm.tasks.session_naming.mode = "off"`。显式旧命名配置仍由当前版本拒绝，预检保留原件；正常加载沿用当前格式。
- Insiders 1.0.34（`40433e39f`）的 Workspace v7 冻结快照退役已核实的内置 `workbench_settings` 与 `workspace_management` 条目，包含待重启候选中保留的 Insiders 1.0.26（`5caafe2f8`）内置配置。保留待重启候选、其它冻结设置和来源。显式旧声明保留原件并由现行 Schema 拒绝，旧权限不转换成界面控制权。
- 跨文件与 SQLite 的锁、备份、冻结来源、发布及恢复归 [maintenance/](../../maintenance)。
