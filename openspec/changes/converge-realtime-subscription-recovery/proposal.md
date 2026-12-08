## Why

页面已经通过同一 WebSocket 接收常驻业务事件。留言、自动化、会话目录等调用方仍各自处理断线后重试，退避和预算重置规则不同。短连接反复收到首帧时，业务层还可能不断重置自己的预算。

## What Changes

- 由现有实时订阅入口统一处理意外断开、可重试故障、退避、取消和预算用尽。移除调用方的传输重试循环。
- 保留领域游标、首帧快照或按版本补读的恢复方式。恢复失败沿原错误通路呈现，补读范围由原 owner 决定。

## Capabilities

### New Capabilities

### Modified Capabilities

- `cross-end-state-sync` 细化常驻逻辑订阅的自动恢复预算、错误分类及游标衔接。

## Impact

- 共享实时传输、Web 和 Workbench 的订阅入口，以及常驻订阅的调用方。
- 沿用现有 Gateway WebSocket、公开协议和业务查询。使用真实连接验证初始化、断线恢复和稳定空闲的业务请求。
