## Why

消息流按单条日志裁剪，结算后的日志、快照与去重记录仍随执行次数积累。工作区启动恢复还会逐条打开旧流，已提交的聊天历史和 Composer 失败提醒可以由各自的持久来源继续提供。

## What Changes

- Workspace 在现有后台维护中分批回收已确认完成持久交接且无在途依赖的消息流。
- 保留历史正文、执行终态与可继续查看的失败活动摘要。长时间离线的客户端从原历史按范围补读，再接回可用的实时流。
- **BREAKING** 直接读取已过期流的事件、快照或有限订阅时返回可区分的 HTTP 410。有过程文件的流在回收前仍可读取。内存展示按活动窗口与业务历史恢复，不以窗口淘汰推断过程过期。
- 沿消息流 owner 完成旧版本预检、派生索引升级和异常恢复。首次升级保留原事件文件。

## Capabilities

### New Capabilities

### Modified Capabilities

- `background-maintenance` 定义消息流回收准入、后台批次及中断恢复。
- `cross-end-state-sync` 定义流过期后有限读取、Thread 订阅与 Composer 提示的行为。

## Impact

- Workspace 生命周期注册、消息流 owner 与活动索引、有限消息流 API 及原 Thread 正文恢复入口。
- 回收实现依赖 `unify-composer-status-bar` 提供的持久活动索引和确认存储。Composer 状态栏可以先独立验收。
