## MODIFIED Requirements

### Requirement: 跨会话协作沿 Gateway 连接准入

跨 Gateway 协作 SHALL 使用既有联邦传输，稳定地绑定原认证来源、权威 Workspace 和精确 Thread、实际请求方式与原 request ID。连接准入由 Gateway 裁决，实际中继至第三台另查中继授权。目标 Workspace 验证 Thread 属于指定 Session、仍可受理以及适用的团队和操作资格。Gateway 不持久化协作正文或执行账本，调用方不得通过参数声明可信来源或成员资格。

新通信合同 SHALL 经现有协议能力协商表达。缺少能力且明确未转发时确定拒绝，远端收到后未知的按原操作对账，不降级到主 Thread、不重选投递方式、不重复副作用。

#### Scenario: 远端原目标不可用或连接撤销

- **WHEN** 跨 Gateway 的发送指向精确子 Thread，目标不支持该合同，或已持久受理后发生掉线或连接决定阻止披露
- **THEN** 未转发的请求明确拒绝；已转发但未知的保留原身份及未确认事实，恢复后按原回执对账，任何阶段都不改投主 Thread

#### Scenario: 混合类型的撤回

- **WHEN** 调用方批量撤回同一目标 Thread 的普通消息及回复
- **THEN** 目标按原发送 Thread、业务范围和每条消息的实际阶段裁决，重试沿用原目标
