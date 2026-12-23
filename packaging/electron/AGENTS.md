# 目录用途

构建与打包只承载现有 Web 工作台的 Electron 桌面容器；发布入口为 `bun run package:desktop`（`scripts/release/package-desktop.mjs`）。

# 可修改内容

共享 renderer 构建编排、最小宿主 bundle、固定 Electron 运行时打包、便携归档、Windows 当前用户安装器与摘要。

# 不可修改内容

不实现会话、文件系统、网络或 Agent 业务；不增加原生文件系统 IPC、原生扩展或系统能力。不依赖开发服务器或源码目录启动发行物。

# 规范

ESM；依赖通过 bun 安装。默认产物统一写 out/packaging/electron；正式测试通过同一发布入口的 `--output-root` 将构建、下载缓存、bundle 和归档全部写入该测试镜像的 runtime。下载固定版本并校验摘要。保留上游许可，失败保留明确退出信息。真实验证必须从迁移后的产物启动并经过已有 Gateway。

Windows 完整桌面安装器使用 `installers/windows.nsi`，把 Electron 放入 runtime 暂存目录并登记桌面入口。指定 `--with-standalone-runtime-packages` 时，独立后台制品从同一暂存目录生成。稳定入口启动已提交版本的 Electron，工作台和托盘可先于 Gateway 就绪。桌面关闭不停止后台，同 Home 已有兼容后台时直接等待或连接。npm 与安装器共享 Launcher 的准入和控制通道，不另建桌面服务管理器。

桌面应用由 `build-app.mjs` 编译，`assemble-distribution.mjs` 组装最终制品。Windows 的 `--windows-artifacts release` 同时交付完整 EXE 和在线组件，`portable` 交付连接已有 Gateway 的桌面归档。完整包嵌入预压缩组件，Node 首装由 NSIS 直接释放。在线切换由应用组件内的 `launcher/windows-apply-update.mjs` 执行。复用旧 `component-release` 时只接受内容一致且归档校验通过的对象，保留本轮版本和提交。

Windows 桌面先完成 runtime 构建；后台安装验收仍用原 runtime verify 入口单独执行。任何前置构建阶段失败都停止桌面组装，且本轮开始前清除旧 release.json，避免把上轮成功清单误认成本轮结果。Linux/macOS 仍交付连接已有 Gateway 的桌面容器，不宣称已包含本机后台。

打包显式选择当前平台的 `icon.ico`／`icon.icns`／`icon.png`，资源缺失直接拒绝，不能隐式使用 Electron 默认图标。Windows 的安装器与卸载图标继续沿 `packaging/installers/windows.nsi` 共享模板。

发行文件按产品命名为 `backyard-desktop-<平台>-<架构>-<版本>`，Windows 安装器追加 `-setup.exe`；文件名中的平台为 windows／macos／linux，Electron 元数据仍保留其原始平台值。
