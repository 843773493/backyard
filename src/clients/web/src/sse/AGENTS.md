# 目录用途

`sseClient.ts` 从[共享 SSE 原语](../../../../shared/sse.js)重导出有限 HTTP SSE 的帧解析和消费函数。搜索、模型测试等有限请求流沿原 HTTP 响应消费。`sseRuntimeSchemas.ts` 组合协议校验器，接受解码后的领域载荷，也用于实时 JSON 事件，例如 Trace 与工作区文件批次。

页面常驻事件经 [API 实时入口](../api/stream/realtime.ts)接入 Gateway 的共享 WebSocket，默认空闲期限由[共享实时实现](../../../../shared/realtime.js)提供。

# 可修改内容

- SSE 帧解析与事件定义的重导出边界。
- 有限 SSE 与结构化实时事件共用的领域载荷校验。
- 与上述逻辑直接相关的纯函数测试。

# 不可修改内容

- 不在本目录重复实现 `shared/sse.js` 的协议原语。
- 生成协议类型及绑定由 `@backyard/protocol` 提供，领域请求与订阅留在 `api/`。
- 不吞掉解析或校验错误；错误必须继续抛出。

# 规范

- 校验函数保持输入输出显式，失败即抛出，不返回虚假默认值。
- 导入共享模块使用显式相对路径，禁止任何指向旧平铺路径的转发层。
- 空闲期限、重连和逻辑订阅规则见[页面实时订阅](../../../../../docs/architecture/runtime-distribution.md#页面实时订阅)。
- 代码注释使用中文，专业术语除外。
- 修改本目录后需要运行 `bun run --cwd src/clients/web build`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
