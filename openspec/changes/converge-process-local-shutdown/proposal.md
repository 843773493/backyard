## Why

Workspace 的 fork 导出恢复循环在现有维护作用域之外自行跟踪任务。Gateway 的关闭路径在目录索引或流式连接池关闭失败时可能跳过后续独立资源，导致故障诊断报出一个错误，却遗留其他任务和连接。

## What Changes

- 把 Workspace 的 fork 导出恢复循环交给现有维护 `LifetimeScope` 持有，保持恢复节奏、失败报告和持久待处理记录。
- 将 Gateway 手动管理的后台任务、客户端和独立服务的关闭归到从首次获取资源开始的现有生命周期内。保留 Backend 使用监听和插件收尾的阶段，各阶段复用 `LifetimeScope` 排空所属资源并报告失败。
- Workspace 和 Gateway 的原 owner 继续决定阶段依赖、外部资源收尾和 Gateway 换代交接。可独立释放的同阶段资源都要尝试关闭，依赖未就绪的阶段保留原有失败边界。

## Capabilities

### New Capabilities

### Modified Capabilities

- `context-injection-lifecycle` 补齐 Workspace 和 Gateway 进程内资源按关闭阶段排空、失败和换代的行为。

## Impact

- 后端 `WorkspaceLifespan` 的维护任务和 Gateway `lifespan` 中手动管理的进程内关闭项。
- 复用 Python SDK 的 `LifetimeScope`、现有故障报告和 Gateway 换代入口。现有协议和持久格式继续适用。
