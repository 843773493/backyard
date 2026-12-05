## 1. 桌面启动与窗口

- [x] 1.1 使用原 Launcher 和同 Home 就绪回执接入 Gateway。
- [x] 1.2 接入 Windows 单实例托盘、原生窗口按钮和窗口生命周期。
- [x] 1.3 统一桌面快捷方式、开始菜单与安装完成时的启动目标。
- [x] 1.4 将共享标题栏前景色和透明底板接入 Windows 原生窗口按钮。

## 2. 验证

- [x] 2.1 运行 Launcher 检查、Electron 类型检查和 NSIS 编译。
- [x] 2.2 在 Windows 隔离实例验证托盘启动、原生窗口控件、关窗后重开及退出时释放实时连接。
- [ ] 2.3 在 Windows 安装新版后点验实际快捷方式及托盘菜单的「打开 Web 端」。
  - `hyf_win` 的 0.0.47 已通过实际桌面快捷方式启动托盘，实际开始菜单快捷方式复用同一个托盘和 Gateway。仍需在可交互桌面点验「打开 Web 端」。原件为 `out/tests/temp/2026/12/05/openspec_completion/artifacts/windows-restore-installed-shortcuts-047-01.log`。
- [x] 2.4 对照 Web 和 Windows Electron，验证标题栏材质、图标配色和焦点更新。
- [ ] 2.5 在原生 Windows 验证托盘「关闭客户端」保留后台，「退出」等待所属服务组退出，以及工作台拒绝关闭时继续运行。
