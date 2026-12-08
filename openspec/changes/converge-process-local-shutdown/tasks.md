## 1. 释放链路

- [x] 1.1 将 Workspace fork 导出恢复循环交给现有维护 `LifetimeScope`，移除原任务列表和取消回调，保留原恢复节奏、持久状态和失败报告。
- [x] 1.2 在 Gateway 首次获取资源前接入原生命周期，按阶段持有恢复任务、日志回收、目录同步、联邦、HTTP、registry 与状态存储等已获取资源，保留既有上下文的所有权。以真实任务句柄排空，收敛监听关闭前及 ASGI 收尾的重复关闭。按实际依赖和原换代合同收尾，在启动与关闭均失败时保留两类原始错误。

## 2. 定向验收

- [x] 2.1 复用 Workspace lifespan 和 fork 导出的现有验证入口，使关闭发生在导出恢复期间，核对任务先退出、后续依赖的关闭顺序及持久待处理记录能够继续。
- [x] 2.2 复用 Gateway lifespan 和配置换代的现有验证入口，覆盖早期资源获取后失败、关闭与监听后启动竞争、Backend 通过仍在服务的 Gateway 退出、目录同步失败时其它独立资源继续释放、换代过渡及候选失败。核对实际恢复任务退出，包括路由映射为空，以及待接管与共享实例仍由原 owner 管理。
- [x] 2.3 运行相关静态检查及带进程外超时和内存保护的定向验证。复查每个句柄只有一个关闭 owner，去掉重复排空和失败回调。

验收记录：Gateway lifespan 12 项、catalog stop 1 项、HTTP shutdown 5 项以及相关 Ruff／`py_compile` 已通过；Gateway 组合验证另有 43 项通过，2 项失败已归因为并行 archive schema 改动。Workspace 真实竞态 `lifespan_shutdown_preserves_pending_remote_export_for_cold_retry and ConnectionError` 通过，确认关闭排空原 worker、保留 durable pending，并由 cold owner 重试成功；原件位于 `out/tests/runner/run-tests/artifacts/2026/11/30/run-f35a1692c90b/integration-mounted-workspace-lifespan`。

额外运行 `integration-activity-prune` 得到 3 项通过、2 项未通过，原件位于 `out/tests/runner/run-tests/artifacts/2026/11/30/run-3c79a40ec6c5/integration-activity-prune`。`deadline-sqlite` 中 maintenance scope 在释放写锁后约 0.112 秒排空，随后关闭链的 `config.close` 约 5.4 秒，超过用例内部 5 秒等待；startup prune 用例确认裁剪在线程外执行，但释放后其余 startup 超过内部 5 秒并被取消。两项均未卡在本变更收敛的 maintenance 任务排空，不通过测试放宽时限取绿；其原因继续由对应配置／启动 owner 核对。
