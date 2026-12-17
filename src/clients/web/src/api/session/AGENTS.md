# 目录用途

`src/clients/web/src/api/session/` 存放浏览器前端的会话域 API 客户端：会话列表与子线程、会话消息、会话目标、会话资源、会话活动事件、会话目录树、会话上下文读取，以及 Turn 历史分页装载。

与相邻文件的边界：

- `api/http.ts`（上级目录）：共享 HTTP 请求、凭据、JSON 解包与目标身份；一次性请求基于它发起，不自带传输层。
- `api/stream/realtime.ts`：页面常驻事件唯一订阅入口，本包活动与目录事件经它共用 Gateway WebSocket。
- `api/stream/sessionMessageStream.ts`、`sessionTraceStream.ts`、`messageStreamSnapshot.ts`、`workspaceFileEvents.ts`：领域事件与快照校验，与本包的会话快照／分页语义不同，不得互相内联复制。
- `types/`：后端协议类型的权威来源，本包只消费不定义。

## 文件职责树

```text
api/session/
├── teams.ts                       会话团队目录、成员与任务控制
├── sessions.ts                    会话、主线程与 fork 来源查询
├── sessionGenerations.ts           目标工作区的生成命名与导航预览
├── sessionCatalog.ts               会话目录快照读取
├── sessionCatalogOperations.ts     目录变更请求、回执与回压状态
├── sessionActivity.ts              会话活动事件请求
├── sessionMessages.ts              消息操作与附件内容读取
├── sessionTurnHistory.ts            Turn 历史读取与分页
├── sessionContext.ts                会话上下文投影读取
├── sessionGoals.ts                  会话目标控制及原操作回执
├── sessionResources.ts              会话资源读取
├── sessionSkillTracking.ts          会话技能跟踪操作
├── sessionApiFetchMock.ts            API 单测共用 fetch 桩与 Gateway 屏障响应
└── *.test.ts                        各 API 模块的就近契约测试
```

API 测试共享 fetch 桩按会话 API 域命名，不按某一个具体端点命名；只由测试导入，生产客户端不得依赖它。

# 可修改内容

- 会话域各 API 客户端的请求构造、响应解包与专用错误类型。
- 会话目录、Turn 历史分页游标等面向会话的客户端契约。
- 本包内部的模块拆分与符号导出调整。

# 不可修改内容

- 不维护 React 展示状态或会话业务状态；本包只做请求与响应转换。
- 不在客户端推导后端协议中不存在的默认业务数据。
- 不复制共享 HTTP 传输或实时连接逻辑；分别复用 `api/http.ts` 与 `api/stream/realtime.ts`。
- 专用 HTTP 错误定义在其所属业务客户端中，不上移到共享层。

# 规范

- 业务 API 按语义模块组织，根级 `api.ts` 只重导出迁移后的公开符号。
- 请求失败必须透明抛出，不得静默降级；调用方以 `HttpRequestError` 区分的语义保持不变。
- 导入上级共享模块使用显式相对路径（如 `../http`），禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

Goal 展示读取归 `api/persistentTasks.ts` 的会话范围快照与事件流，本目录只保留目标、预算及幂等回执所需的专用写入；不重新导出独立 Goal GET。
