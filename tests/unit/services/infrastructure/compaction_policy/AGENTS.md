# 目录用途

本目录镜像工作区压缩策略 owner，验证本地观测、独立学习、不可变快照、
目录获取／预览／采用／恢复及 SQLite 有界持久化。

# 可修改内容

- 压缩策略 owner 的快速单元测试与本目录 fixture。

# 不可修改内容

- 不复制生产策略算法，不访问真实远端目录、真实 Provider 或用户工作区。
- 不以手工写库代替真实 owner 入口的行为验证；仅数据库有界维护的结构探针可在关闭 owner 后构造。

# 规范

- 所有工作区写入 `out/tests/unit/services/infrastructure/compaction_policy/<测试文件>/workspace/`。
- 网络使用 `httpx.MockTransport`，并验证目录请求不携带 client 默认凭据。
- 定向 pytest 必须使用进程外 timeout 与 `ulimit -d` 保护。
