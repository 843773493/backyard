## Why

Gateway 的资源快照与 HTTP 计数随进程退出而消失，用户重启后难以判断内存持续增长、请求变慢或插件频繁重启的时间。逐条长期保存遥测会重复日志并增加磁盘开销。

## What Changes

- 在「日志与诊断」按目标 Gateway 查看资源趋势。沿用默认关闭的 `statistics.runtime`，最近一小时原始样本只留内存，分钟汇总保留 24 小时，小时汇总保留 30 天。
- 沿同一统计开关保留 30 天 HTTP 小时聚合。逐请求遥测继续受 `telemetry.runtime` 控制，只使用有界内存，不新增请求明细文件。
- 从 Launcher、Gateway、受管 Backend 和插件生命周期已有事实提取异常退出与恢复摘要，最多保留 90 天。原日志仍负责故障详情，正常停止、更新和热切换不计为崩溃。
- 不新增外部服务、独立采样进程或客户端轮询。Provider 用量与性能遵循[独立计量提案](../add-provider-usage-metering/proposal.md)，不受诊断开关和清理影响。

## Capabilities

### New Capabilities

- `runtime-diagnostic-history` 规定资源及请求聚合、异常事件、分级保留、目标选择与读取预算。

### Modified Capabilities

无。沿用现有 Gateway 配置、实例计量、日志轮转、运行监督及实时同步规则。

## Impact

涉及目标端运行观测、进程监督、已有日志、诊断存储、公开查询协议与工作台。测试性能产物和业务会话数据保持原归属。已有环境从首次成功采集起提供历史，不扫描旧日志补造趋势。
