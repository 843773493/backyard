# src/clients/electron

## 目录用途

Electron 桌面客户端的最小宿主边界；桌面 renderer 入口位于同级 `electron-web/`，与 Web 使用相同的 Workbench 源码。

## 可修改内容

- `main/` 中的窗口、应用生命周期、固定存储和共享静态服务启动，以及 `preload/` 中的窗口按钮配色、任务栏徽标和桌面新回复通知桥接。

## 不可修改内容

- 未经独立 OpenSpec 和用户明确要求，不得新增 Electron 原生产品代码、依赖或测试。
- 不得复制 `web/` 或 `electron-web/` 的桌面 DOM 应用形成分叉。
- 不新增原生文件系统 IPC、原生扩展或其他系统能力；文件和网络继续复用 Web 的后端 URI、虚拟文件系统和 Gateway。

## 规范

- renderer 通过 `clients/electron-web` 导入共享工作台入口，不暴露 Node 或 Electron API，不新增空 preload。
- 原生端测试必须覆盖产物启动、窗口生命周期和持久化；不能由 `electron-web` 浏览器测试代替。

首次执行 `bun install --cwd src/clients/electron` 安装宿主依赖和运行时；`bun run build:electron` 构建共享工作台，`bun run dev:electron --gateway=<Gateway HTTP(S) 地址>` 启动。`bun run package:desktop` 在 Linux/macOS 生成桌面归档和 SHA-256，在 Windows 正式构建中生成含本机 Gateway、后端与 Electron 的完整 NSIS 安装器以及在线更新组件。桌面快捷方式经原 Launcher 自动启动服务组和桌面。Windows 使用 `--windows-artifacts portable` 可生成便携归档。输出位于 `out/packaging/electron/`。便携归档解压后执行 `backyard --gateway=<Gateway HTTP(S) 地址>`。

默认与 npm 后台共用当前用户 `.backyard`；Launcher 统一处理同 Home 的等待/连接和版本冲突。Windows 安装快捷方式通过固定入口启动已提交版本，工作台和托盘先于 Gateway 就绪即可使用。后台启动失败时仍可在「软件更新」重试后台、换源、更新或请求回退。试启动只加载独立维护页，不访问业务数据。再次启动打开或恢复并聚焦同一实例的主窗口。明确的后台启动只显示托盘。关闭窗口保留托盘和后台；托盘「退出」先保存并关闭窗口，再通过原 Launcher 停止所属服务组。便携客户端只关闭自身。命令行继续提供 `bkyd stop` / `bkyd restart`。

Linux 任务栏徽标要求桌面支持 LauncherEntry，并匹配当前发行的启动项文件名 `backyard-desktop.desktop` 或 `backyard-insiders-desktop.desktop`。便携包用户可在此启动项的 `Exec` 中使用解压后的 `backyard` 和已有 Gateway 参数。

桌面通知消费 Workbench 首次将会话标为未读的事件和当时的声音偏好。主进程检查整个应用的原生窗口焦点。Windows 安装版使用 Electron 通知 API 和原开始菜单启动项。Linux 使用支持操作按钮的 `notify-send`（0.8 或更高）投递 Freedesktop 通知及声音提示。
