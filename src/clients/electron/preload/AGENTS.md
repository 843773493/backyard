# src/clients/electron/preload

## 目录用途

为共享工作台提供 Windows 窗口按钮配色、Windows／Linux 任务栏徽标及桌面新回复和新留言通知的安全桥接。

## 可修改内容

- `contextBridge` 暴露的最小类型化 API。
- renderer 与 main 之间的 IPC 请求和响应适配。

## 不可修改内容

- 不得暴露 Node.js、Electron 或任意文件系统 API 的全量对象。
- 不得放桌面页面组件、Gateway API 或 Workspace 业务逻辑。

## 规范

- 默认启用 context isolation，所有桥接能力都必须显式白名单化。
- `electron-web` 浏览器 parity 模式必须有无原生桥接时的明确行为。
