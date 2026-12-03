# plugins/developer-tools/src/terminal

## 目录用途

`plugins/developer-tools/src/terminal/` 存放 Terminal 插件服务。Gateway 按安装绑定管理实例，产品页面由客户端 attach 目录提供。

```text
terminal/
└── server/
    ├── processes/  操作系统进程、隔离 PTY 宿主与退出确认
    ├── output/     输出边界、重放与流控
    └── commandText.js  命令状态与退出码解析
```

共享线协议及供两侧消费的展示标记从 Node SDK 导入。原始 PTY 缓冲、输出序号和执行状态归服务端。

## 可修改内容

- 可以新增或修改终端服务、传输接入与本地运行脚本。
- 可以维护与 `.boxteam/terminal-manager/` 状态文件相关的实现。
- 可以调整终端 attach/detach、输入输出、resize、kill 等本地终端交互逻辑。

## 不可修改内容

- 不要把 Python 业务服务或 FastAPI 路由实现放到这里。
- 不要在这里实现主聊天 UI 的资源视图；主 UI 仍由 `src/clients/web` 负责。
- 不要把终端状态写到 workspace 以外的位置。

## 规范

- 使用 ESM，通过 `import`/`export` 编写 Node.js 代码。
- 终端错误必须显式返回或抛出，不要静默失败。
- 插件服务由 Gateway 按安装与工作区绑定配置启动；页面静态资源由 Gateway 发布，不再单独启动 Terminal 前端服务。
- 保留“模板示例；在整理 `AGENTS.md` 时请保留此行。”这一行。
