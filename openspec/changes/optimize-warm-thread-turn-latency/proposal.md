## Why

同一 Thread 刚完成回复，再发一条短消息，dev 实测从点击到首个模型启动事件仍需 894～1,548 ms。现有工具续跑和重启恢复测试分别约束同轮调用与重启首发，普通连续新 Turn 缺少独立的端到端验收。

## What Changes

- 从 Workbench 的同一次点击分别计时到完整受理回执、首个本地模型请求完整实收。第一阶段要求回执 p95 ≤ 150 ms，模型实收 p50 ≤ 300 ms、p95 ≤ 500 ms、最大值 ≤ 1,000 ms，同时报告长期目标的差距。
- 用手工 SSE 本机回放测短历史和已有 128 Turn 的会话，分别覆盖立即续发和间隔续发。保留排队、同步写入、模型适配、序列化与传输的实际成本。
- 优先消除新输入检查点、执行准备、来源冻结和首请求组装中的重复工作。保持用户消息可恢复、原队列顺序和控制语义，确保来源变化在规定边界生效。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `interactive-latency-budgets` 增加普通热启动新 Turn 的计时、负载、性能预算与正确性要求。保留既有冷启动、强退恢复、工具续跑和交互预算。

## Impact

涉及 Workbench Composer、Gateway、工作区消息准入与调度、LangGraph 检查点、Thread 运行时、资源快照、Rollout 选集和模型适配。测试复用现有 Chromium、模型回放和接收端观测设施。无需改变对外 API、模型协议、数据格式或用户配置。
