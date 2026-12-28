## Why

Thread 需要操作桌面应用时，现有浏览器和终端工具无法直接读取原生窗口、选择控件或验证界面结果。内置 Cua Driver 可以复用上游的平台实现，让同一台机器的不同工作区共享桌面能力。

## What Changes

- 随目标平台内置 Gateway 级插件、官方 Cua Driver 精简制品和配套 Skill。在现有插件页显示。已启用的插件按需托管驱动，禁用或启动失败时不由远端调用拉起。关闭驱动独立更新检查与对外遥测。
- 通过现有工作区 MCP 入口选择已启用的服务。默认操作 Thread 实际运行的电脑，无需选择或确认默认目标。显式跨端沿原 Gateway 路由，反向调用复用现有反向访问许可。
- 在目标 Gateway 的电脑操作插件设置中贡献「允许控制系统鼠标及前台窗口」，默认关闭。用户明确开启并生效后才允许请求系统指针、全局键盘或前台操作。关闭时仍可观察和使用受支持的后台操作。
- 同一目标桌面共用驱动运行时，工作区复用各自的 MCP 连接，插件内隔离各 Thread 的操作上下文。输入协调、窗口定位、快照失效和平台差异交给上游，单步和批量调用遵守同一工具及前台操作策略。
- 第一版默认用 Linux Xvfb 验收真实桌面操作。最终验收须用仓库根 `.env` 的真实 `OPENAI_API_KEY` 建立 WebRTC 语音通话，由原 Thread 操作测试窗口并在同一通话播报核实结果。此次真实验收按[公共测试录放机制](../unify-test-upstream-replay/proposal.md)自动保存可复用数据，随后无密钥离线重跑。Windows 实机验收暂缓，单独标注未验证。

## Capabilities

### New Capabilities

- `gateway-desktop-automation` 规定桌面目标、内置插件、并发与故障语义、工具结果和首版验收。

### Modified Capabilities

- `plugin-source-packaging` 由安装服务在发布前为已声明的包内原生程序准备执行权限，统一开发目录和发行 ZIP 的结果。
- `mcp-installation-management` 区分调用工作区与目标 Gateway 插件，补齐具名跨端接入和可信调用上下文，沿用原连接监督、目录和操作租约。

## Impact

涉及自有插件包、发行和开发装配、公开协议与 SDK、Gateway 插件配置和服务代理、工作区 MCP 管理与工具调用。复用现有设置和连接界面。跨端部分依赖[后端公共请求入口](../unify-gateway-connection-recovery/specs/cross-end-state-sync/spec.md)，本机链路可独立验收。Xvfb 仅用于测试，不随产品发行。
