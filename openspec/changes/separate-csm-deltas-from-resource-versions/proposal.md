## Why

当前 CSM 把资源版本写进模型来源块，并在同一版本再次出现时回读旧补丁链。来源能否更新只取决于当前上下文中实际生效的基准、来源 owner 本次提供的有效正文，以及更新的授权和替代范围。

## What Changes

- 资源 owner 发布和读取冻结正文，负责版本身份、授权与保留周期。CSM 记录选定 Thread 视图里已生效的基准和最新观察，从两份正文生成统一差分。
- 新来源协议用稳定来源身份表达更新。移除发往模型的 `revision`、`base_revision` 和带版本的差分标题。历史封存继续按其原协议精确读取。
- 原封存链路记录实际选用的来源、基准位置和更新顺序。同一正文再次生效时按本次应用记录，准备普通请求时无须扫描历史版本或重放补丁链。
- Fork 和 Rewind 按选定历史恢复可见基准。跨工作区或 Gateway 时由目标 owner 解析对应资源，能沿用基准时仅发送净差分。

## Capabilities

### Modified Capabilities

- `context-injection-lifecycle`：定义来源版本归属、基准比较和模型来源协议。
- `itemized-rollout-context`：定义有界基准读取、封存和历史续接。
- `context-history-markers`：按已派发请求实际选用的来源更新显示标记。

## Impact

影响来源发布入口、CSM 增量、prefix compiler、来源 codec、模型使用说明和历史投影。资源正文的存储实现由来源 owner 决定。既有 Thread 请求封存和历史详情仍由原存储 owner 管理。
