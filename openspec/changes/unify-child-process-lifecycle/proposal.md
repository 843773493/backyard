## Why

hyf_win 上旧 Gateway 退出后，三个 SSH 转发进程继续占用端口及日志，新 Gateway 无法恢复原规则。项目中的 Gateway、Launcher 和终端插件分别管理原生进程，需要统一异常退出时的回收合同，并允许用户有意让后台命令跨软件重启继续运行。

## What Changes

- 建立唯一的跨平台子进程模块，供产品自有的进程启动入口使用。集中创建、真实进程身份、停止、等待和平台回收机制，由领域 owner 决定何时启动、停止或交接。
- 默认绑定声明的运行 owner。正常关闭等待真实进程退出，owner 崩溃或被强制终止时按平台释放其托管进程。已有正式接管的服务沿原安装域和交接合同处理。
- 先迁齐 Gateway SSH 转发与 `exec_command` 的正常路径，再迁其它产品运行入口，逐项移除原平台实现和直接启动分支。Linux、Windows、macOS 均使用真实进程验收。
- `exec_command` 增加显式 `lifetime="independent"`，用于可跨 Backyard 重启和升级的工作区后台命令。沿用终端资源身份和管理入口，首版交付后台命令状态、输出读取和停止。

## Capabilities

### New Capabilities

- `child-process-lifecycle` 规定唯一启动边界、随 owner 退出的进程回收、正式交接和独立运行合同。

### Modified Capabilities

- `managed-backend-lifecycle` 明确 Gateway 的受管服务使用统一的进程所有权，并规范独立 SSH 端口转发的恢复。
- `multi-target-extension-hosts` 将 Developer Tools 的原生 PTY 构建归入产品运行时交付。
- `workspace-persistent-resources` 明确终端资源保留范围和命令进程生存期的关系，接通独立命令及重启后管理。

## Impact

涉及 Gateway 和 Launcher 进程管理、终端插件的 PTY 与后台命令、受管 Backend 和扩展宿主、浏览器和调试等产品自有启动入口，以及原生平台组件的发行与测试装具。独立运行所需的可恢复身份沿现有工作区资源 owner 保存。开发服务的 systemd 启动方式和发布部署策略在本变更范围之外。
