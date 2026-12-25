## MODIFIED Requirements

### Requirement: 跨会话协作沿 Gateway 连接准入

跨 Gateway 协作 SHALL 沿原认证连接绑定认证来源、权威 Workspace、精确 Thread、动作及请求标识。目标 Gateway 核对连接及协议能力，实际经第三台转发时由中继执行显式授权。目标 Workspace 核对 Thread 归属、团队资格、原控制边界及可推进条件。Gateway 只转发业务结果，不另存正文和调度状态。

Thread 引导 SHALL 通过既有联邦协议协商 `start_or_steer_turn` 的实际语义。对端不支持时明确失败，保持原意图和目标；已转发且结果未知时通过原通信身份定点对账。撤回、回执读取按原操作、真实发送 Thread、精确收件地址及业务范围裁决。前置规范已退役的 `thread_interrupt_then_send` 停止接收新请求，显式执行控制按自身合同运作。

#### Scenario: 两条连接与未确认引导
- **WHEN** 用户经第二条连接向同一远端 Workspace 的精确 Thread 操作，目标已接收但响应丢失
- **THEN** 后续回执读取仍走原显式路由选择与原操作身份；原连接不可用或未获准时明确报告，不改投其它 Thread 或连接
