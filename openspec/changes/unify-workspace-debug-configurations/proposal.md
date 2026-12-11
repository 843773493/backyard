## Why

短期调试方案在工作区中快速迭代。会话隔离的配置库阻碍发现和复用，并让 Agent 和工作台走不同入口。

## What Changes

- **BREAKING** 以工作区保存的方案作为唯一配置来源，退役 Thread 配置 CRUD、活动方案和 Fork 配置复制。
- 工作台与 Agent 共享创建、搜索及按实际修改时间倒序的查询。置顶是用户客户端偏好。
- 已保存配置使用现有工作区运行，临时调试只创建运行。Thread 摘要链接发起或附加的运行。
- 产品跳过旧 Thread 配置。固定 dev 单次盘点旧方案及存量工具注册，并更新实际配置源。

## Capabilities

### New Capabilities

### Modified Capabilities

- `debug-runtime-configuration`：配置、存储、修改时间与运行归属。
- `agent-debug-tool-group`：配置查询、保存和执行工具链。
- `native-web-workbench`：唯一管理入口和本地置顶。

## Impact

涉及 Backend 调试服务、HTTP 和工具协议、工作台与 Fork 的调试资源处理。复用 Gateway、工作区调试进程生命周期和 DAP。
