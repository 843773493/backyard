# 客户端源码与测试架构

Web 与 Electron 共用 [Workbench](../../src/clients/workbench/AGENTS.md) 外层和 [React 会话产品](../../src/clients/web/AGENTS.md)。Electron 主进程与 preload 位于 [`src/clients/electron/`](../../src/clients/electron)，renderer 入口和浏览器 parity 位于 [`src/clients/electron-web/`](../../src/clients/electron-web)。客户端共享协议和模型按仓库源码布局维护，Terminal 与 Browser 服务归 [`plugins/developer-tools/`](../../plugins/developer-tools)，本地插件与产品 attach 页面共用公开 SDK 子路径。

## 客户端运行面与验收

| 运行面 | 验收范围 |
|---|---|
| 浏览器 Workbench | 打开真实工作台并经 Gateway 操作目标 Workspace，用 Playwright 验证界面、普通 HTTP 和业务实时订阅。 |
| Electron | 原生验证运行打包客户端的 main、preload 与 renderer。现有 [Electron 集成测试](../../tests/integration/clients/electron) 覆盖 ASAR 和产品入口；Windows 安装、更新及托盘生命周期走对应打包与原生验收。 |
| Electron renderer Web | 在浏览器验证渲染和可共享的产品交互。主进程、原生窗口和安装行为由 Electron 原生实例验收。 |
| React Native 和 Mobile Web | 目录保留给后续移动端工作。原生移动验证要求真实设备或模拟器；浏览器移动视口只覆盖 Web 运行面。 |

常驻业务事件的浏览器验收观察 [共享 WebSocket](../architecture/runtime-distribution.md#页面实时订阅) 的订阅、响应头、数据、结束和取消，复用 [Workbench 实时测试辅助](../../tests/support/workbench/realtime.mjs)。领域 owner 的 HTTP/NDJSON、有限请求流与 PTY／DAP 等专用连接分别验证。模型录制及回放、测试层级和共享 fixture 归属见[测试目录规范](../../tests/AGENTS.md)。

## 运行与产物

浏览器步骤使用 Playwright ESM；场景需要管理真实 Workspace／Gateway 时，可由 Python fixture 编排进程。只有执行同名脚本的薄包装不保留。测试隔离、进程保护、结果记录及产物归属统一见[测试与验证约定](../architecture/testing-and-verification.md)。
