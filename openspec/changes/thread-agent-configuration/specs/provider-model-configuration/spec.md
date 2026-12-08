## MODIFIED Requirements

### Requirement: 业务选择必须使用结构化模型引用

方案成员、Provider／Model inspection、模型工具测试、上下文准备和实际模型调用 SHALL 使用同一 `{ provider_id, model_id }` 引用。全局或跨目标操作还 SHALL 携带原 Gateway／Workspace 归属，不按名字猜路由。同一 Provider 的多个 Model 保留不同身份，不新增“选 Provider 第一个模型”或隐式模型默认来源。

Agent 默认、SessionDefaults、Thread 当前选择，以及持续任务、普通派生、摘要压缩和委派等业务生成的方案选择 SHALL 使用所属工作区 model_plan_id。方案中的 primary／fallbacks 是唯一候选顺序；Agent 不再定义第二份候选或允许集合，用户选择方案不在运行时把某个 fallback 临时置首。Settings 管理完整模型目录，Composer 选择完整工作区方案集合；收藏或发现结果不能新增方案或成员。切换 Agent 保留当前方案 ID，显式恢复默认才采用该 Agent 的有效默认方案。

#### Scenario: 两个 Thread 选择同服务不同模型
- **WHEN** 同一会话的 Thread A 和 B 分别选择首选引用同一 Provider 不同 Model 的方案
- **THEN** 执行、Thread 恢复和选择器保留各自 plan_id，实际请求保留完整 ModelReference；A 不覆盖 B 或工作区默认值

#### Scenario: 主模型与 fallback 共享服务
- **WHEN** 同一方案的 primary 和 fallback 使用同 Provider 的不同 Model
- **THEN** 执行保留两者 model_id、参数和声明顺序，不按 provider_id 去重

#### Scenario: 已配置模型与会话可选范围
- **WHEN** 工作区添加一个 Model，但任何方案均未引用它
- **THEN** 可在 Settings 管理和测试，也可用它创建方案；工具准确率测试可从该工作区已发布的配置模型简表选择并只调用它，Composer 仍只选择方案

#### Scenario: 新方案不属于 Agent 原模型列表
- **WHEN** 用户创建引用新 Provider 模型的方案，当前 Agent 默认另一方案
- **THEN** 当前 Thread 可选择新方案，Thread owner 和执行准入按完整方案验证，不保留旧 Agent 候选拒绝

#### Scenario: 当前定义被删除后访问历史会话
- **WHEN** 一个旧 Thread 引用已不存在的方案
- **THEN** 历史证据和原 ID 保持，后续执行明确不可用并允许改选，不自动改绑或扫描重写历史
