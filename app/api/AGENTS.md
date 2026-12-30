# 目录用途

`app/api/` 是工作区后端的 HTTP 接口适配层，承载 `/api/v1/*` 的全部路由。每个文件对应一个路由域，导出模块级 `router = APIRouter(prefix=..., tags=[...])`，由 `app/main.py` 统一以 `prefix="/api/v1"` 挂载。

本目录只做请求解析、参数校验、依赖注入与响应封装，不承载业务规则：

- `deps.py`：工作区服务依赖提供者与产品 `verify_local_token`，按当前请求的挂载范围取得容器。请求 ID 直接使用 `backyard_plugin_sdk.http.get_request_id`。
- `errors.py`：Workspace 业务异常到 HTTP 状态与响应正文的映射，由 `app/main.py` 注册统一异常处理入口。
- canonical `session_id` / `thread_id` 的 `Annotated` 校验类型由 `app.schemas.canonical_params` 唯一定义，并复用 `app.core.session_catalog_store` 的唯一校验器。
- 事件编码与心跳从 `app/protocol/` 读取；Gateway 和 Backend 不通过对方的 HTTP 路由模块访问这些规则。
- Backend 与 Gateway 的进程级内部日志控制路由由 `backyard_plugin_sdk.logging` 提供；不按工作区挂载，不依赖工作区容器，不按工作区复制共享 Backend 的日志设置。入口只接受无浏览器来源头的 loopback 请求，并核对原控制凭据；未显式配置凭据时拒绝管理，不接受固定开发 token。
- `workspace_file_response.py`：复用 Starlette 文件响应的 Range 与头部实现，协调延迟 I/O 错误、发头时点和临时下载清理；普通 raw 完整 GET 按稳定 owner／规范 URI／stat 生成弱 ETag，当前读取权限通过后才可304，下载、临时及Range仍no-store。文件解析与归档准备仍归 Workspace 文件 owner，stat校验器不代替保存CAS。
- 其余 `*.py`：按业务域（`sessions`、`messages`、`workspace`、`jobs`、`tools`、`mcp`、`node_debug`、`runtime` 等）拆分的路由实现。
- `messages.py` 与 `session_turns.py` 分别适配 `sessions/{session_id}/threads/{thread_id}/messages` 和同 thread 的 `/history`，复用消息准入和唯一历史 reader；Session-only 入口仍由业务 owner 解析 main thread。

## 按职责查找

下面是逻辑索引；所有文件仍直接位于 `app/api/`，分组表示请求入口的职责边界。

```text
app/api/
├── HTTP 公共边界
│   ├── deps.py                 工作区服务依赖与产品认证
│   └── errors.py               统一错误响应
├── 会话与执行
│   ├── sessions.py             会话创建、查询与生命周期
│   ├── session_navigation.py   会话目录导航
│   ├── session_activity.py     会话 catalog 事件流
│   ├── messages.py             Thread 消息
│   ├── message_stream.py       消息执行流
│   ├── session_turns.py        Thread 执行历史
│   ├── persistent_tasks.py     工作区持久任务管理、运行摘要分页与精确更新事件流
│   ├── jobs.py                 后台执行任务
│   ├── derived_executions.py   精确 Thread 的派生提交、有限观察与取消
│   ├── agents.py               Agent 目录与选择
│   ├── context.py              上下文资源
│   └── artifacts.py            执行产物
├── 工作区能力
│   ├── workspace.py            工作区信息与设置
│   ├── resources.py            可发布资源
│   ├── tools.py                工具目录与选择
│   └── mcp.py                  MCP 配置与状态
└── 控制与配置
    ├── config.py               应用配置
    ├── runtime.py              运行时能力
    └── node_debug.py           Node 调试会话
```

路由按请求域拆分，跨域状态转换仍交给服务层；同属 `/sessions` 的 `messages.py`、`message_stream.py` 与 `session_turns.py` 分别负责读取、执行流和历史查询，不因共享 URL 前缀而合并为第二个会话 owner。

# 可修改内容

- 可以新增、调整或删除路由域的 `APIRouter` 与处理函数，并在 `app/main.py` 对应位置挂载。
- 可以在 `deps.py` 中补充服务依赖提供者，但必须从应用容器取实例，并保持初始化缺失时显式报错的行为。
- 可以调整请求/响应的 DTO 装配与 事件序列化调用，但 DTO 定义属于 `app/schemas`。

# 不可修改内容

- 不在本目录实现业务规则、会话状态计算或流程编排；这些属于 `app/services`，本目录只转发调用。
- 不重复实现 canonical ID 校验：路径/查询/请求体中的 `session_id`、`thread_id` 只能复用 `app.schemas.canonical_params` 指向的唯一验证器，不得另写清洗、截断或旧 ID 别名逻辑。
- 不得自行生成或补造 `request_id`：必须通过 `Depends(get_request_id)` 读取 TraceMiddleware 注入的权威值，禁止在响应里写入第二个请求 ID。
- 不绕过服务层直接读写 `${workspace_abs_path}/.bkyd/` 业务数据，也不在此实现 Gateway 的工作区路由与代理（属于 `app/gateway/`）。

# 规范

- 在路由装饰器下用 [http_operation](../protocol/http_operations.py) 登记目标和操作。有限查询用 `read`，仅查询原操作结果用 `receipt`，常驻事件用 `subscribe`，可能执行、计费、冻结或写入用 `write`。只为允许断线补读的查询声明 `reread=True`。含隐藏路由在内，运行 `bun run gen:openapi` 和 `bun run check:protocol:application`，领域测试独立核对实际副作用次数。
- 路由域文件名与 `APIRouter(prefix=..., tags=[...])` 的语义保持一致；新增路由域必须在 `app/main.py` 注册。
- 统一使用 `APIResponse(data=..., request_id=request_id)` 封装响应；常驻事件统一走 `event_stream.encode_event` 与 `stream_events_with_heartbeat`，返回 application/x-ndjson；有限 SSE 保留 `sse_heartbeat`。
- 事件端点是领域 owner，页面由 Gateway `/api/gateway/realtime` 复用传输；新增常驻事件须同步 Gateway 允许列表与共享客户端，不要求页面直接建立 HTTP 长连接。快照／游标／权限仍归本领域，不新增跨领域聚合器。
- 处理函数签名中的依赖参数应按仓库既有顺序排列：路径/查询参数、请求体、`Depends(verify_local_token)`、`Depends(get_request_id)`、服务依赖。
- 失败必须显式抛出 `HTTPException` 或业务异常，禁止用虚假默认值或静默降级掩盖错误。
- 本目录的单元测试放在 `tests/unit/api/`，公开协议契约测试放在 `tests/contracts/api/`。
- 精确 thread 历史请求的 execution 选择器及游标合同归 DTO/history owner；API 只校验与转发，不建立第二历史投影、伪造 Turn 或唤醒 cold runtime。
- 消息流 HTTP 快照、事件分页及 事件恢复快照在线程中执行原严格协议投影；事件普通增量沿原顺序直接编码，不为每片创建线程任务。
- 持久任务管理查询及事件源的 SQLite 读取在线程池执行；运行历史按接受序号读取有界摘要页，正文只走单条详情。事件初始与 gap 快照携带在途运行基线，普通更新传递当前 task 与单条 run 摘要；会话关联只查询该 task 的原生成事实，不扫描其它任务历史。

- `runtime_control.py` 共用本机控制凭据与 loopback 检查；隐藏进程关闭入口核 PID 和 Backend generation，拒绝浏览器来源，只调用原受管 HTTP server 的退出回调，不取得工作区服务图或声称已退出。
