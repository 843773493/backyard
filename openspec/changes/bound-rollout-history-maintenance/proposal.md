## Why

周期性全量枚举历史 Thread 会重复打开无变化的 rollout 库，未发送消息的空 Thread 还会中断整轮维护。

## What Changes

- Workspace 从到期登记领取有限的 rollout 清理工作。
- rollout 写入方登记可能产生的清理工作。既有历史经有界补登记进入相同入口。
- 原存储 owner 复核回收资格，并区分空历史与真实损坏。

## Capabilities

### Modified Capabilities

- `rollout-checkpoint-storage`

## Impact

涉及 Workspace 维护、rollout 写入、已有历史的清理候选发现。权威历史格式和现行保留规则继续沿原 owner 处理。
