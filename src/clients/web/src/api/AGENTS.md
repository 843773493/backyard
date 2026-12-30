# 目录用途

存放浏览器前端按业务域拆分的 API 客户端与共用 HTTP 入口。业务端点在所属领域模块中定义，有限 HTTP SSE 复用 `../sse/`，页面常驻事件统一调用 `stream/realtime.ts`。

## 职责树

```text
api/
├── http.ts                         Gateway 本机凭据、HTTP 请求与 JSON 解包
├── workspace.ts                    工作区信息与默认模型设置
├── workspaceDirectories.ts         已生效 Agent 与模型方案目录的共享观察、换代和释放
├── workspaceIdentity.ts            Gateway 工作区目标和身份头
├── workspaceFilesystem.ts          工作区文件查询、变更、上传和下载
├── workspaceResources.ts           工作区资源请求
├── jobs.ts                         Agent 作业请求
├── nodeDebug.ts                    Node 调试请求
├── toolTesting.ts                  工具测试请求
├── gatewayTokenCache.test.ts       Gateway token 缓存契约
├── http.test.ts                    HTTP 请求和响应契约
├── requestBarrier.test.ts           Gateway 屏障契约
├── workspace*.test.ts               工作区 API 契约测试
├── gateway/
│   └── sessionConnections.ts       Gateway 会话连接请求
├── session/
│   ├── sessions.ts                  会话列表、详情、线程和 fork 请求
│   ├── sessionCatalog*.ts           会话目录查询与变更请求
│   ├── sessionActivity.ts            会话活动历史与实时事件 endpoint
│   ├── sessionMessages.ts            消息、附件与执行请求
│   ├── sessionApiFetchMock.ts          会话 API 单测共用 fetch 桩
│   ├── sessionTurnHistory.ts         Turn 历史与分页请求
│   ├── sessionContext.ts             会话上下文读取
│   ├── sessionGoals.ts               会话目标控制及原操作回执
│   ├── sessionResources.ts           会话资源读取和控制
│   ├── sessionSkillTracking.ts       会话技能跟踪请求
│   └── *.test.ts                     各会话 API 的就近契约测试
├── stream/
│   ├── realtime.ts                   Gateway 实时订阅适配、凭据刷新和错误归属
│   ├── sessionMessageStream.ts       Turn 消息事件流
│   ├── sessionTraceStream.ts         Trace 历史和事件流
│   ├── workspaceFileEvents.ts        工作区文件事件流
│   ├── messageStreamSnapshot.ts       消息快照严格校验
│   └── *.test.ts                     各事件流 API 的就近契约测试
└── tests/
    ├── AGENTS.md                     跨 API 测试职责边界
    ├── api.goal.test.ts              会话目标 API 导出契约
    ├── gatewayApi.test.ts             Gateway API 契约
    ├── toolTesting.test.ts            工具测试 API 契约
    └── workspaceFileEventStreamApi.test.ts 文件事件流 API 契约
```

## 接入业务请求

- [workspaceIdentity.ts](workspaceIdentity.ts) 中，工作区归属用 `gatewayWorkspaceKey`，带连接的观察与在途请求用 `workspaceRequestKey`，管理 Gateway 的请求用 `gatewayRequestKey`。共用集合还需区分资源、入口和查询参数。切换路由、撤权或换代后，原视图负责撤销旧交付。

- 视图调用所属领域 API。新增端点在发起时捕获[目标和显式连接](workspaceIdentity.ts)，通过 [http.ts](http.ts) 的 `requestJson` 取 JSON，原始响应、下载及有限流用 `requestGatewayResponse`。工作区读取示例为 `requestJson(port, path, { headers: workspaceHeader(target), signal })`。不在视图直接请求产品后端、自行选路或刷新凭据。
- 有限正文在 `requestGatewayContent(port, path, init, consume)` 内消费，发送和读完共用一次期限。直接返回 `Response` 的入口只管响应头，调用方负责后续读取及取消。路由放在查询或管理载荷时把同一 `target` 交给请求入口。普通凭据轮换不能当作授权撤销。
- 有限查询从原 API 的 [http_operation](../../../../../app/protocol/http_operations.py) 生成合同，含只读 POST。调用方不声明读写。共享入口按同一语义等待连接、复核凭据和处理启动拒绝，只有目录确认派发期间断线的已声明查询能沿原登记补读一次。可能触发执行、计费或候选冻结的请求不声明为只读。
- 变更通知使原快照失效时，领域可为该快照 GET 声明 `operation: "refresh"`。遇入口 502 最多补读一次，与连接恢复共用原路由、期限和发送次数。工作区后端错误、取消、撤权或换代直接结束，持续失败保留请求错误。普通查询和写入不使用此声明。
- 常驻观察只走 [consumeRealtimeSubscription](stream/realtime.ts)，参考[文件观察](stream/workspaceFileEvents.ts)。重连时请求工厂沿原目标读取最新已消费游标。有限搜索／模型测试流走 HTTP，终端字节、DAP、浏览器画面保留专用协议。禁止独立创建常驻 WebSocket、EventSource、SSE 或叠加传输重试。
- 视图关闭或换目标时释放自己的观察，沿等待和读取传递 `AbortSignal`，回写前核对原目标及当前选择。取消观察不等于停止远端任务。多入口动作共用领域可用性判断，后端仍核验提交。
- 有副作用的操作在发送前明确原操作身份和对账方式。结果未知时只查原回执，无法核实则保留未确认，禁止因取消、断线或 401 盲目重发。例如 [Goal 写入](session/sessionGoals.ts) 用 `getSessionGoalOperation` 核对原 `operation_id`，不能拿 `request_id` 代替。

# 可修改内容

- 按所属业务域维护请求构造、响应解包与专用 HTTP 错误。
- 维护共享 HTTP 屏障，以及 stream 层共享的实时连接。

# 不可修改内容

- 不维护 React 展示状态或会话业务状态。
- 不在客户端推导后端协议中不存在的默认业务数据。
- 不把 SSE 帧解析复制到 API 端点；使用 `../sse/` 的共享实现。

# 规范

- 业务 API 按语义模块组织，根级 `api.ts` 只重导出迁移后的公开符号。
- 专用 HTTP 错误定义在其所属业务客户端中。
- 请求失败必须透明抛出，不得静默降级。
- 凭据失效统一经 `http.ts` 通知，区分显式失效与 HTTP 屏障处理 401 的刷新。原文件读取从响应头等待到 EOF 都受显式失效取消，不能接受迟到正文或推进保存基线；响应头前仍允许原 401 一次刷新，不能因此重放写操作。
- 保留“模板示例；在整理 `AGENTS.md` 时请保留此行。”这一行。

模板示例；在整理 `AGENTS.md` 时请保留此行。
