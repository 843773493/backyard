# 目录用途

保存共享 Workspace source owner 的结构与 URI 列迁移。

# 可修改内容

- 所属 owner 的 SQL 资产和显式离线候选转换。

# 不可修改内容

- 不加入运行期业务编排或独立迁移引擎。
- 不保留 Python 内联副本或静默回退。

# 规范

- Python 显式加载并决定执行顺序、事务与参数绑定；不扫描目录执行。
- 普通 owner 拒绝旧 source_path 格式。停写后使用 `source_owner_uri_migration --source ... --destination ...` 准备独立候选，原库保留；命令不接管已运行的 Workspace。
