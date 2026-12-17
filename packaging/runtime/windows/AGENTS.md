# 目录用途

Windows 后台便携包与安装器组装，以及其原生启动器。共享安装模板位于 `packaging/installers/windows.nsi`。

# 可修改内容

- 从已构建 runtime 与 Launcher 生成便携 ZIP、原生 EXE 和安装器。
- Windows 原生启动器和对共享 NSIS 模板的调用。

# 不可修改内容

- 不下载或重建后台 runtime，不实现前端或 Gateway 业务逻辑。
- 不维护另一份 runtime metadata；便携版只在已有 manifest 上变更 distribution。

# 规范

- 唯一编排入口为 `buildWindowsDistribution`，由平台 builder 提供源码、staging、产物目录与命令执行函数。
- runtime 与 Electron 安装器使用 `packaging/installers/windows.nsi`；模板、原生源码与组装实现纳入现有构建输入指纹。
- NSIS 输入使用短物理路径；归档写完后才交付。后台运行时构建清理自己创建的短路径，桌面入口提供的短路径由桌面入口在所有阶段结束后清理。
- 不保留旧位置的转发脚本或模板副本。
- 发行目录、便携 ZIP 与安装器统一使用 `boxteam-runtime-windows-x64-<版本>` 前缀；`distribution.test.mjs` 验证完整 staging，测试输入位于 `out/tests/packaging/runtime/windows/distribution/`，不放入共享 ZIP 测试。

- `launcher.rc` 只引用权威 `resources/branding/icon.ico`；先通过同一 GCC 工具链的 windres 编译资源，再链接 EXE，不维护图标副本。NSIS 从包内同一品牌资源设置 setup／uninstall 图标，快捷方式与 DisplayIcon 指向实际 EXE。
- `icons.test.mjs` 使用真实 MinGW 与 NSIS 构建小型 PE 原件，核对全部 ICO 帧嵌入；Linux 上的资源交叉编译不代表完整 Windows 产品已通过原生安装验收。正式产物写 `out/tests/packaging/runtime/windows/icons/`。
- `launcher.c` 的内部 `--installer-launch` 入口通过交互桌面 Shell 的 COM 接口启动自身，不把安装器管理员 token 传给应用；链接 `ole32`、`oleaut32` 和 `uuid`。普通启动仍只运行包内 Node 与原 Launcher。
