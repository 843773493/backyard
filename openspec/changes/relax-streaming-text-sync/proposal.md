## Why

普通正文、思考和工具参数片段即使分批同步，仍需反复编码、写过程日志和快照。快速模型连续调用工具时，用户更需要及时看到输出并继续对话，可以接受后端退出时丢失尚未进入业务历史的流式内容。

## What Changes

- **BREAKING** 新流的普通增量只在内存接纳、合并和推送。取消逐帧磁盘事件日志与展示快照，进程退出也可能丢失已显示的临时尾部。已采用的完整内容和必要控制、工具、计量及终态事实沿原业务 owner 保存。
- 限制每个活动 Turn 的展示内存、重播窗口、在途交付和客户端缓存。无订阅仍维护有界活动投影，慢端独立重建。已确认历史接管、离开视图及后端换代时回收临时内容。
- Thread 观察先登记再取基线，通过 `stream_epoch` 验证展示代，选择短重播或受限快照。对账已提交历史和控制结果，展示缺口不触发模型或工具重放。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `turn-message-stream` 约束易失展示、业务提交、精确读取和故障恢复。
- `cross-end-state-sync` 约束共享观察、换代重连、历史接管和客户端释放。

## Impact

涉及 Workspace 消息流及活动索引、原业务提交与恢复、Gateway 正文观察、共享客户端和测试。与[快速模型派发](../optimize-agent-tool-continuation/design.md)及[过程回收](../retire-settled-message-streams/design.md)联验。保留原业务身份与授权，不新增持久化展示副本或传输通道。
