# 目录用途

解析、校验并发布 Gateway 安装域中的自有插件包，供 Gateway runtime 按明确绑定读取。

# 可修改内容

- `plugin.jsonc`、声明资源路径、目标运行时和包内物理文件的校验。
- 已预构建依赖的完整性验证、插件包版本的不可变原子发布、库存读取和引用检查后卸载。
- `package_retention.py` 对内置版本做保留决策与清理，复用原引用核对和逐版本卸载临界区。
- 从原 Workspace 配置 owner 认证交接已提交绑定，并投影到原 runtime；随原 registry 提交协调完整工作区停止和恢复。

# 不可修改内容

- 不启动或接管插件进程；这些操作归 `app/gateway/runtime/`。
- 不读取或写入 Workspace `.boxteam/`，不建立新的包操作或引用账本。
- 不实现 VSIX、第三方市场或旧扩展宿主兼容。

# 规范

- 只读取根 `plugin.jsonc`；插件、入口和 Skill 均由清单显式声明，禁止按目录名或递归扫描发现。
- 发布准备在打包阶段按锁准备完整依赖；Gateway 安装只验证包内制品，不运行 uv、Bun 或依赖安装器。
- Python 包携带发行运行时配套的 `python/site-packages`，由 Gateway 配置的发行 Python 执行；Node 包携带锁定的 `node_modules`，由目标 Node 执行。拒绝 Python `.venv` 和未准备完整的依赖。
- Gateway 安装会解析 ZIP 内锁文件以核对清单与依赖内容，但不重新求解锁、不安装依赖或运行包脚本；包括 `node-pty` 在内的原生构建必须在发布准备阶段完成。
- 已发布包内容不可变；普通库存读取不启动插件或重新哈希包内容。
- 配置投影只存在内存；Backend 单独重启及暂不可达不推断停用，完整停止仍由原运行时意图决定。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

- 本地依赖仅放行已声明 SDK 的包内 tarball/wheel，路径固定 `vendor/sdk/<sha256>/`；核原生锁摘要、归档名称版本及实际依赖树，其余依赖仍沿 registry 规则。
