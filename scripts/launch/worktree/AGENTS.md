# 目录用途

实现共享主工作树、固定 dev/release 和日期实验 checkout 的 Git 操作与本地配置复制。实例路由位于上级 `workspace.mjs`，发布基线位于 `scripts/release/`。

# 可修改内容

- Git 注册定位、创建、增量同步、配置复制、依赖初始化、回收与实例参数。

# 不可修改内容

- 不操作真实业务 Home 或自动认定用户验收，不覆盖他人的暂存和未提交内容。
- 不实现 Agent 业务、数据库迁移或第二套开发服务管理器。

# 规范

- 使用 Bun/ESM 与既有原生文件锁；所有 Git 操作显式绑定 checkout。
- 测试只在 `out/tests/scripts/launch/tests/worktree/` 下创建 Git fixture，始终有外部超时和内存保护。
- 仓库内 Node 开发使用 Bun workspace SDK，Backend 开发使用 uv 标准 editable SDK；release 初始化使用 `uv sync --frozen --no-editable`，发行依赖仍由普通 tarball／wheel 提供。
- 目录及同步冲突先检查后写入；配置只按清单复制，不输出值。
- 整批提交使用 `sync --ref`，冻结主树提交，核验后接管旧同步内容并快进目标 HEAD；切片才选文件或 JSON `--files-from`。两种模式共用批量快照与冲突检查，Git 清单使用 NUL stdin；不逐文件启动 Git，不输出完整文件数组。根 index 保持不变，提交同步拒绝目标暂存或分叉，不自动停止/重启实例。
