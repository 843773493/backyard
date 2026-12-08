# 目录用途

提供无外部平台依赖的最小 channels provider，用于真实 Gateway／Workbench 闭环。

## 可修改内容

- 正式通道 handler、受认证测试输入端点和可观察回执／连接计数。

## 不可修改内容

- 不实现产品测试 API，不读取真实凭据，不另开端口。
- 不按固定 package_id、plugin_id 或 provider_id 分支。

## 规范

- 测试控制端点复用运行实例 token 和 loopback 校验。
- inbound 必须经过 SDK 事件流，send 必须经过 SDK 单段发送入口。
