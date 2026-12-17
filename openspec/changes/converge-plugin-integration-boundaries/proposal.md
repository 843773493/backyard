## Why

插件源码已经按发行包归位，部分接入仍依赖 Gateway 私有运行状态、重复维护的路由参数和两端各自实现的协议。运行时或协议调整后，调试、通道、浏览器和终端容易对同一实例或同一回执得出不同结论。

## What Changes

- 由目标 Gateway 的插件运行管理组件解析可用实例及登记，向调试、通道和服务代理提供精确实例接线及失效通知。入口 Gateway 持有显式连接的路由租约，各业务入口负责授权、贡献和回执。
- 将具名命令查询、调用和取消迁入同一实例及注册准入。Python 插件通过公开 SDK 接收已认证的原请求身份，命令测试以可独立安装的包验收。
- 通道配置 owner 依据安装声明和可核实的历史归属解释账号，账号管理和运行协调复用同一规则。注册操作返回本次流程身份，两个窗口可分别处理自己的流程。注册流程和一次多段发送均绑定发起时的原实例及 provider 登记。
- 在现有 Node SDK 收敛 Browser 二进制帧编解码，在现有 Python SDK 提供独立于具名命令的基础运行管理路由。迁齐产品与插件调用方，删除重复实现。
- 共用 Terminal／Browser 的产品侧传输接线。Browser 会话下载使用明确的 HTTP 下载入口，并与已发布截图和录制的资源 URI 保持各自归属。
- 固定已发布截图和录制的跨语言交付约定。迁齐容易误读的代理策略、运行钩子和开发工具插件入口命名。
- 通道手工凭据由 provider 声明字段，沿用宿主的私有输入和同一注册流程。为 Telegram Bot API 预留只需 `bot_token` 的形状，用测试 provider 验证，正式通道仍按实际安装并登记的能力显示。
- 收敛 Developer Tools 和 Gateway Channels 重复的 Bun 依赖准备，将包保留策略和共用 Skill 解析器归入其职责目录。

## Capabilities

### New Capabilities

### Modified Capabilities

- `multi-target-extension-hosts` 明确精确实例、服务及命令注册的准入，补充通道账号归属和注册操作回执。
- `plugin-source-packaging` 明确 Browser 二进制画面协议、Python 基础运行管理及原请求身份的公开 SDK 入口。

## Impact

涉及 Gateway 插件运行管理、具名命令、通道注册与账号、调试发现、Workspace Terminal／Browser client、产品 attach 页面、Developer Tools、MCP stdio、构建装配及 SDK。通道注册 API 交付显式操作回执，Browser 附加结果增加 HTTP 下载服务身份，相关协议与消费者同步迁移。通道实时订阅继续发布通道快照。沿用现有插件管理协议版本、安装身份、权限与持久数据格式。主题继续走现有声明、资产读取和 Workbench 外观生效链。

本变更承接 `decouple-workspace-and-gateway-owners` 的代理权限、通道接管与已发布浏览器产物合同，以及 `converge-plugin-source-layout` 的独立发包边界。扫码／手工录入、账号去重、私有输入和发送结算沿用 `add-gateway-channel-plugins`。
