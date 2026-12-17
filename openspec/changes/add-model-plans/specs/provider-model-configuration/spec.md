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

模型节点、方案定义、引用和代理变更 SHALL 沿原 source writer、CAS、active／pending 和后续 Job 生效边界。正在运行的 Job／请求保持已冻结方案、有序候选及模型配置；保存、active 和后续执行分别报告。来源编辑中的引用取自该来源实际父链及当前文档草稿；原预检 SHALL 在声明来源校验模型引用及显式成员参数，即使工作区后代替换了该成员。完整候选校验 SHALL 覆盖最终方案成员、Agent 默认方案和当前工作区默认值，共享影响只报告已观察消费者，不扫描全部工作区、历史会话或 Trace 作为保存条件。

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

### Requirement: 请求参数必须具有一致优先级及明确省略语义

模型方案成员 SHALL 继承被引用模型的实际父链结果，并可显式覆盖 request_options.parameters。默认父链经 Workspace 内置、后端 Home 用户级、机器本地和当前工作区，再到 Provider 与 Model。方案成员参数随候选配方冻结；对话在成员之后按原语义叠加 Agent 和本次调用。各层采用同一合并规则，连接、认证、网络、消息、工具及业务期限继续由原 owner 管理。自定义持久父链按实际 extends 解释。

请求选项统一使用 request_options.parameters，不保留 request_options.overrides 的平行优先级。schema 允许省略的字段 SHALL 区分缺键继承、显式值和 null 不发送；false／0 为明确值。null 标记保留至所有子节点合并完毕才在 SDK 发送前移除，更高显式值可以覆盖省略选择；未知扩展和 extra_body 的合法 null 依协议保留。

未配置采样、reasoning 和输出限制 SHALL 采用上游默认，不能从模型容量推导 max_tokens／max_output_tokens。能力与输入容量不是请求参数。已有协议必需参数合同保持。Agent 别名在所属输入边界规范化后参与合并，同节点重复协议字段拒绝。extra_body 展开字段不得与 SDK 正式参数、编码别名或受保护字段重复，即使值相同也在原预检／调用边界拒绝。Responses 扩展字段在正式参数编码后进入封存正文。SDK 无法传输显式配置的 temperature 时，系统 SHALL 在派发前明确报告。

通用请求参数别名 SHALL 以内部逻辑键沿父链合并。仅目标协议视为等价的字段使用最终叶子协议的键身份判断覆盖，来源保留原文键。同节点重复逻辑键或目标协议别名必须拒绝。参数映射本身按名称合并，各参数的对象值（包括 extra_body）SHALL 整体替换。原持久配置对象参数拼接行为的变化 SHALL 在转换预检明确展示。


#### Scenario: 多层参数最终进入模型服务
- **WHEN** 默认父链中 Provider、Model、Agent 与现有调用接口对同一参数设值
- **THEN** 实际上游请求使用最终临时节点的明确值，所有现有协议一致，inspection 与实际发送相符

#### Scenario: 继承省略与显式零
- **WHEN** Model 把可省略参数设为 null，把允许零的另一参数设为0
- **THEN** 前者在无后续明确值时不发送，后者发送0；恢复继承和不发送为不同操作

#### Scenario: 最小配置不增加额外请求参数
- **WHEN** 用户只配置必需字段，模型另声明输入容量
- **THEN** 实际请求不因此带采样、reasoning 或输出限制，输入容量仅作为元数据

#### Scenario: 高级正文不能绕过 Agent 参数
- **WHEN** extra_body 声明正式入口已有的 temperature，Agent 又明确设置 temperature
- **THEN** 网络请求前定位冲突并拒绝，不按 SDK 展开顺序决定，也不静默删用户字段

#### Scenario: 省略标记在最终合并后处理
- **WHEN** 父有参数、Model 设 null，Agent／调用未覆盖，另一合法扩展含 JSON null
- **THEN** 被省略参数不发，扩展 null 保留；后续明确设置该参数才恢复发送


#### Scenario: 改协议同时覆盖输出上限别名
- **WHEN** 父 Responses 节点写 max_output_tokens，子节点改为 Chat 并写 max_tokens
- **THEN** 最终请求只有目标协议接受的一个输出上限，采用子值；同节点同时写两种别名拒绝

#### Scenario: Responses 的输出上限覆盖和预算
- **WHEN** Provider 设 max_completion_tokens，方案成员以 max_output_tokens 覆盖或显式设为 null
- **THEN** 预算和请求正文使用同一上限或同时省略该字段；extra_body 中的输出上限别名在发送前拒绝

#### Scenario: 对象请求参数只写部分字段
- **WHEN** 父 extra_body 为两个字段，子任意层明确提供仅含一个字段的 extra_body
- **THEN** 有效 extra_body 仅保留子对象，不补父字段；子未定义 extra_body 时才继承，inspection 与线上正文一致
