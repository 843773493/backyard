## Why

通过 SSH 完成配对后，逐项配置 Gateway 权限仍会阻止工作区、配置和插件操作。批准反向访问也会遇到第二次授权检查。

## What Changes

- 正向消费目标实例签发的 SSH 配对凭据。反向由本机连接的允许与撤销决定。
- 取消直连的逐项权限、配置、投影和插件命令声明。真正的第三台转发继续要求中继显式授权。
- 保留凭据与 channel 绑定、目标和资源归属、业务前置条件及秘密保护。

## Capabilities

### Modified Capabilities

- `remote-gateway-federation`：统一直连授权和中继边界。
- `multi-workspace-backend-mounting`：工作区管理消费已认证连接。
- `target-scoped-settings`：配置和扩展管理消费已认证连接。

## Impact

Gateway HTTP、联邦 RPC、Gateway 配置 Schema、插件 SDK、Proto 及生成产物、连接界面和现有联邦回归。
