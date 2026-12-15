## 1. 桌面启动与窗口

- [x] 1.1 使用原 Launcher 和同 Home 就绪回执接入 Gateway。
- [x] 1.2 接入 Windows 单实例托盘、原生窗口按钮和窗口生命周期。
- [x] 1.3 统一桌面快捷方式、开始菜单与安装完成时的启动目标。
- [x] 1.4 将共享标题栏前景色和透明底板接入 Windows 原生窗口按钮。

## 2. 验证

- [x] 2.1 运行 Launcher 检查、Electron 类型检查和 NSIS 编译。
- [x] 2.2 在 Windows 隔离实例验证托盘启动、原生窗口控件、关窗后重开及退出时释放实时连接。
- [x] 2.3 在 Windows 安装新版后点验实际快捷方式及托盘菜单的「打开 Web 端」。
  - 独立 Windows VM 使用校验过 SHA-256 的 0.0.47 安装包和独立 Home。桌面与开始菜单快捷方式复用托盘 PID 1440 和 Gateway PID 1516。实际点击通知区「打开 Web 端」后，默认 Edge 进入 `http://127.0.0.1:8014/` 并显示已初始化的本地工作台。原件位于 `out/tests/temp/2026/12/05/openspec_completion/artifacts/` 的 `windows-isolated-vm-install-04.log`、`windows-isolated-vm-tray-02.log`、`windows-isolated-vm-tray-close-menu-10.png` 和 `windows-isolated-vm-lifecycle-before-close-02.log`。
- [x] 2.4 对照 Web 和 Windows Electron，验证标题栏材质、图标配色和焦点更新。
- [x] 2.5 在原生 Windows 验证托盘「退出」等待所属服务组退出，以及工作台拒绝关闭时继续运行。
  - 在同一 VM 的 0.0.47 工作台中，测试在真实 renderer 中登记一次 `beforeunload` 拒绝，点击托盘「退出」触发该拒绝并保留客户端和两个后台 PID。移除测试监听后在同一个工作台再次点「退出」，原 Workspace 后端于 `15:45:42.694Z`、Gateway 于 `15:45:47.107Z` 退出，Electron 于 `15:45:47.588Z` 以退出码 0 结束，三个监听端口均已释放。原件为同目录的 `windows-isolated-vm-debug-tray-veto-observed.log` 和 `windows-isolated-vm-debug-tray-exit-watch.log`。
- [x] 2.6 在隔离 Windows 安装中验证桌面和开始菜单快捷方式打开主窗口；已有托盘时复用原实例并恢复或聚焦窗口。保持明确后台启动与安装事务退出行为。
  - 隔离 VM 安装 0.0.76 后，桌面快捷方式打开窗口，开始菜单快捷方式恢复同一窗口，显式后台启动保持无窗口，关窗后的快捷方式复用 Electron 4616 和 Gateway 5836。交互会话中的修复安装返回 0，原 Electron 4616、Gateway 5836 和 Backend 8128 全部退出，原监听端口释放。证据为 `vm-shortcuts-resume-076.log` 和 `vm-repair-interactive-076-04.log`。0.0.76 的通知区图标自动定位未通过；通知区点击的独立实测以 2.3／2.5 的 0.0.47 为准。
