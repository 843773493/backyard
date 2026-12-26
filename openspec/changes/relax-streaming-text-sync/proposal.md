## Why

当前每个消息流事件都在 Turn 锁内等待 JSONL 的 `fsync`，连续正文和思考片段的磁盘等待会推迟显示及下一片段处理。普通文字允许在整机掉电后丢失最近尚未同步的尾部。工具是否已启动、打断是否受理和执行是否完成仍须可靠恢复。

## What Changes

- **BREAKING** 普通模型正文和思考的纯追加片段写入完整日志记录并 `flush` 后即可交付。操作系统崩溃或断电可能使已显示但尚未同步的少量尾文消失。应用进程单独退出仍按实际日志恢复。
- 关键事件在对外确认或放行对应动作前同步本流日志。沿用现有快照间隔限制未同步的事件数，裁剪前保留完整恢复依据。
- Thread 观察无法证明原前缀连续时，从原权威快照或已结算历史校正受影响的流。超大快照沿现有快照引用取回。保留现有事件粒度、顺序和原调用身份。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `turn-message-stream` 明确普通文本提交、关键同步和恢复的不同保证。
- `cross-end-state-sync` 明确断电后续点可能指向已丢失尾文时的展示恢复。

## Impact

改动范围为 Workspace 消息流存储、Thread 正文观察、客户端续点与快照交付及对应验证。保留事件协议、磁盘格式、Rollout 提交、工具回执和历史保留策略。与[公共入口提案](../clarify-shared-infrastructure-entrypoints/design.md)中的单文件原子替换分开验收。
