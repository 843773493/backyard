## Why

网页搜索可能需要代理，同一次任务中的网页抓取、内网浏览和终端命令却可能适合直连。修改工作区默认代理会连带改变其他请求，模型也缺少按任务选择工具出口的统一方式。

## What Changes

- 在工作区「网络 → 工具网络」管理可复用的出口，分别选择网页搜索、网页读取和浏览器的默认值。沿用已有配置来源、代理节点和预检，不新增 Agent 或 Thread 设置层。
- `web_search`、`fetch_webpage` 和 `openBrowserPage` 接受可选的 `network_profile`。网页工具按调用选择，浏览器按上下文绑定，已打开的页面不会因修改设置而换线。
- 通过现有设置查询工具按需发现目标端出口和可用于 Shell 的无认证代理地址。Shell 沿用原生环境和命令能力，不新增参数或代写环境。
- 保持模型、Gateway、内部控制通道和未配置工具的网络行为。失败不静默改走其他线路。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `network-proxy-settings` 增加工作区工具出口选择、按需查询、浏览器绑定和跨端隔离。
- `harness-agent-configuration-ui` 在现有网络页选择工具默认出口并说明生效范围。

## Impact

涉及 Workspace 配置 schema、配置图与运行时代理解析、设置查询、网页工具、浏览器资源与 developer-tools 插件的创建和恢复合同、Workbench 网络页及集成验收。不引入新代理服务、网络探测或 Shell 执行路径。
