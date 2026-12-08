## MODIFIED Requirements

### Requirement: 业务选择必须使用结构化模型引用

方案成员、Provider／Model inspection、模型工具测试、上下文准备和实际模型调用 SHALL 使用同一 `{ provider_id, model_id }` 引用。全局或跨目标操作还 SHALL 携带原 Gateway／Workspace 归属，不按名字猜路由。同一 Provider 的多个 Model 保留不同身份，不新增“选 Provider 第一个模型”或隐式模型默认来源。

Agent 默认、SessionDefaults、会话当前选择，以及持续任务、普通派生、摘要压缩和委派等业务生成的方案选择 SHALL 使用所属工作区 model_plan_id。方案中的 primary／fallbacks 是唯一候选顺序；Agent 不再定义第二份候选或允许集合，用户选择方案不在运行时把某个 fallback 临时置首。Settings 管理完整模型目录，Composer 选择完整工作区方案集合；收藏或发现结果不能新增方案或成员。切换 Agent 保留当前合法方案，显式恢复默认才采用该 Agent 默认方案。

#### Scenario: 两个 Thread 选择同服务不同模型
- **WHEN** 会话 A 和 B 分别选择首选引用同一 Provider 不同 Model 的方案
- **THEN** 执行、会话恢复和选择器保留各自 plan_id，实际请求保留完整 ModelReference；A 不覆盖 B 或工作区默认值

#### Scenario: 主模型与 fallback 共享服务
- **WHEN** 同一方案的 primary 和 fallback 使用同 Provider 的不同 Model
- **THEN** 执行保留两者 model_id、参数和声明顺序，不按 provider_id 去重

#### Scenario: 已配置模型与会话可选范围
- **WHEN** 工作区添加一个 Model，但任何方案均未引用它
- **THEN** 可在 Settings 管理和测试，也可用它创建方案；工具准确率测试可从该工作区已发布的配置模型简表选择并只调用它，Composer 仍只选择方案

#### Scenario: 新方案不属于 Agent 原模型列表
- **WHEN** 用户创建引用新 Provider 模型的方案，当前 Agent 默认另一方案
- **THEN** 当前会话可选择新方案，Session 和执行准入按完整方案验证，不保留旧 Agent 候选拒绝

#### Scenario: 当前定义被删除后访问历史会话
- **WHEN** 一个历史会话引用已不存在的方案
- **THEN** 历史证据和原 ID 保持，后续执行明确不可用并允许改选，不自动改绑或扫描重写历史

### Requirement: 配置保存与执行生效必须保持原快照边界

模型节点、方案定义、引用和代理变更 SHALL 沿原 source writer、CAS、active／pending 和后续 Job 生效边界。正在运行的 Job／请求保持已冻结方案、有序候选及模型配置；保存、active 和后续执行分别报告。来源编辑中的引用取自该来源实际父链及当前文档草稿；原预检 SHALL 核对当前声明的引用可以在其来源解析，即使工作区后代恰好存在同名模型或方案。完整候选校验 SHALL 覆盖最终方案成员、Agent 默认方案和当前工作区默认值，共享影响只报告已观察消费者，不扫描全部工作区、历史会话或 Trace 作为保存条件。

单独创建、移除或编辑合法方案及更改 Agent 默认方案引用 SHALL 可热发布，后续准入读取相应新值。现有其他设置的重启判定与候选发布规则保持。

#### Scenario: 编辑默认值时已有模型流在运行
- **WHEN** 用户保存 Provider 节点、方案候选或代理，旧 Job 仍输出
- **THEN** 旧 Job 保持原冻结绑定，后续合法边界采用 active 新值；需重启则显示 pending，不把保存当全部已生效

#### Scenario: 删除当前 Agent 使用的模型
- **WHEN** 候选删除被方案 primary／fallbacks 引用的模型、使其选项节点无法解析，或删除被 Agent／当前工作区默认引用的方案
- **THEN** 原 owner 定位具体冲突并拒绝，旧有效配置保持，不自动选择替代或全历史扫描

#### Scenario: 手改共享来源引用仅存在于后代的模型
- **WHEN** 某模型只配置于一个工作区，用户在该工作区的 Settings 打开后端默认来源的 JSONC，把该模型写成某方案的首选
- **THEN** 原来源预检拒绝并定位该首选字段，不因当前工作区能解析它而写入共享来源
