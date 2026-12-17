# 目录用途

`app/gateway/routes/` 存放 Gateway 自有接口（`/api/gateway/*`）的路由模块，按业务分组拆分自原 `app/gateway/main.py`。

# 可修改内容

- 各分组的路由 handler 与其就近使用的依赖提供者、DTO 转换辅助函数。
- `_shared.py` 中跨路由组复用的辅助函数与 HTTP／WebSocket 共用的 Registry 依赖提供者。
- `__init__.py` 中的模块导出。

# 不可修改内容

- 不得改变任何路由的 path、HTTP method、`response_model`，否则会漂移 openapi 契约。
- 不得改变路由注册顺序；顺序契约由 `app/gateway/route_registry.py` 的 `ROUTE_MODULES` 与文件内定义顺序共同决定。
- 不得在路由模块中实现 Agent 业务逻辑或读写被代理工作区的 `.boxteam` 数据。

# 规范

- 每个路由模块只暴露一个模块级 `router = APIRouter()`；handler 用 `@router.*` 装饰。
- 只被单个路由组使用的辅助函数留在该组文件内；被多个路由组共同使用的辅助函数放入 `_shared.py`。
- 新增路由模块必须同步登记进 `app/gateway/route_registry.py` 的 `ROUTE_MODULES`，并保持拆分前的相对注册顺序。
- 路由模块不得反向 import `app.gateway.main`（该模块只负责应用装配）。
- 路由通过既有依赖提供者取得本次请求所需的 Registry、身份与授权，交给原业务入口。
- SSH 连接列表及添加前的配置解析共用受保护 worker 执行同步文件读取和 `ssh -G`；取消须等读取结束，不在事件循环等待子进程。注册、发布和端口转发对账仍由原异步 owner 执行，不增加缓存或重试。
- `remote_connections.py` 只接收 SSH 单项解析、有限连接测试和带修订号的连接编辑请求；编辑和启停编排归现有 `remote_gateway.py`，解析只消费 active 配置快照，不重新加载配置图；改名只提交元数据，配置来源不得绕过原 writer。测试不签发凭据，取消释放本次隧道；停用保留登记并通过原生命周期 owner 释放连接和转发。管理目录事件只投影原 registry commit，不在订阅内做健康探测。
- 工作区 reconnect 的普通错误响应和新写入 connection_error 共用 `app/core/failures.py`；完整原异常及次错只留诊断和原因链，保持原 404/409/502、取消传播及发布后不回退的合同。
- 停用与删除远端连接共用 `remote_gateway.disconnect_remote_gateway_connection`：关闭原准入，按已有连接排空期限等待本入口观察释放，再回收转发和隧道；删除随后由 registry 解绑。不在前端逐业务停止订阅，不停止目标 Backend 或其它入口；排空失败明确保留停用状态。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
