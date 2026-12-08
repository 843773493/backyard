## MODIFIED Requirements

### Requirement: 模型执行组合不得准备未使用对象

正式 Agent、普通派生和压缩生成 SHALL 在业务准入使用模型方案，复用原 primary／fallback、路由、凭据和封存规则。单模型消费者 SHALL 复用正式构造与请求规则，不额外构建未使用的 Agent 候选、路由及指令。已确定实际模型的内部派发 SHALL 使用已绑定的模型实例，不重复解析方案或构造无用 SDK，不把此机制作为业务选模入口。只读压缩检查 SHALL 直接复用已有权威配置解析与单模型构造入口；不为此另设模型准备抽象或重新拆分已有 instruction 构建函数。

#### Scenario: 压缩规划只使用一个模型
- **WHEN** 压缩检查仅依赖当前选定模型的信息
- **THEN** 不构造之后未被使用的 fallback、routing middleware 或 Agent 指令；正式执行的模型回退能力不受影响

#### Scenario: 执行入口显式提供模型
- **WHEN** 已完成候选解析的内部派发传入明确的模型实例
- **THEN** 直接使用该实例及既有路由约定，不提前构造随后弃用的配置模型，工具和 Thread 必要校验仍执行
