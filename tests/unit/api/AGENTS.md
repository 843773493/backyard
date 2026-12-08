# tests/unit/api

## 目录用途

存放 `app/api/` HTTP 接口适配层的单元测试。

## 可修改内容

- API 参数转换、错误映射和流式响应辅助逻辑的单元测试。
- 测试专用 fixture 与轻量 fake。

## 不可修改内容

- 不启动真实 Workspace 后端或 Gateway 进程。
- 不在此放置完整 HTTP 链路 E2E 测试。

## 规范

- 应通过 FastAPI 依赖覆盖或直接调用公开处理函数隔离依赖。
- 非工作区文件状态使用 pytest 临时目录；工作区数据使用 `TestRunContext` 对应的 `out/tests/` 工作区。
- 仅需 identity 与上下文时使用 `empty_workspace_scope`；需要模板文件时在本测试 fixture 中显式复制所需模板项。
- 资源导航 HTTP 错误测试沿实际路由、中间件及生产异常处理器序列化，仅替换外部 HTTP 边界；核原状态和 request_id、诊断只记录一次及正文不外泄，不将其当作真实 Gateway 网络验收。
