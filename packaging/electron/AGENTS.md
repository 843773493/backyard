# 目录用途

构建与打包只承载现有 Web 工作台的 Electron 桌面容器；发布入口为 `bun run package:desktop`（`scripts/release/package-desktop.mjs`）。

# 可修改内容

共享 renderer 构建编排、最小宿主 bundle、固定 Electron 运行时打包、便携归档、Windows 当前用户安装器与摘要。

# 不可修改内容

不实现会话、文件系统、网络或 Agent 业务；不增加原生文件系统 IPC、原生扩展或系统能力。不依赖开发服务器或源码目录启动发行物。

# 规范

ESM；依赖通过 bun 安装。默认产物统一写 out/packaging/electron；正式测试通过同一发布入口的 `--output-root` 将构建、下载缓存、bundle 和归档全部写入该测试镜像的 runtime。下载固定版本并校验摘要。保留上游许可，失败保留明确退出信息。真实验证必须从迁移后的产物启动并经过已有 Gateway。

Windows 完整桌面安装器复用 `installers/windows.nsi` 与本轮 runtime 已组装的便携目录，加入 Electron 并在 runtime manifest 登记桌面入口。后台 ZIP 和后台安装器先从同一目录生成，之后无需解包 ZIP。Launcher 在本机 Gateway 就绪后打开独立的 Electron 客户端；桌面关闭不停止后台，同 Home 已有兼容后台时直接等待或连接。npm 与安装器共享 Launcher 的准入和控制通道，不另建桌面服务管理器。

Windows 的 `--reuse-components-from` 只读取可信本机旧构建的 `component-release`，复用与本轮组件内容一致且归档校验通过的对象；当前版本和提交重新写入清单。离线安装器照常包含全量内容。

Windows 桌面先完成 runtime 构建；后台安装验收仍用原 runtime verify 入口单独执行。任何前置构建阶段失败都停止桌面组装，且本轮开始前清除旧 release.json，避免把上轮成功清单误认成本轮结果。Linux/macOS 仍交付连接已有 Gateway 的桌面容器，不宣称已包含本机后台。

打包显式选择当前平台的 `icon.ico`／`icon.icns`／`icon.png`，资源缺失直接拒绝，不能隐式使用 Electron 默认图标。Windows 的安装器与卸载图标继续沿 `packaging/installers/windows.nsi` 共享模板。

发行文件按产品命名为 `boxteam-desktop-<平台>-<架构>-<版本>`，Windows 安装器追加 `-setup.exe`；文件名中的平台为 windows／macos／linux，Electron 元数据仍保留其原始平台值。
