## Why

用户在工作区添加 Provider 和模型后，会话仍只允许选择当前 Agent 的 primary／fallback。引入可复用的“模型方案”，让服务接入独立完成，用户在 Composer 选择有名称的执行方案。项目已有正式对话的模型回退实现和经过产品消息入口的集成测试，本次把候选配置从 Agent 移到方案，保留原有回退行为及测试断言。

## What Changes

- 新增“模型方案／Model Plan”（协议及代码统一 ModelPlan），以稳定 plan_id 标识，保存显示名、首选 ModelReference 和有序回退列表；允许只有首选模型。
- `settings.workspace.llm.model_plans` 沿显式 extends 单父链按稳定 ID 合并，同 ID 按字段继承，首选完整引用和备用数组各自整体覆盖。
- 主模型和每个备用模型可以声明请求参数覆盖，复用模型参数表单和现有继承与保存规则。成员参数随候选配方冻结。
- 原生 Settings 增加模型方案列表与详情，按内容宽度在双栏和同页列表／详情之间切换。Provider／Model 的新增、发现和测试独立进行，已配置模型也可通过“用此模型创建方案”进入详情。
- **BREAKING**：Agent 改为引用默认方案；移除 Agent primary／fallback。Composer 改为选择当前工作区的方案，不再把 Agent 回退集合当人工选择白名单。
- **BREAKING**：会话当前选择、工作区按 Agent 默认值、相关 API／生成协议和持久化结构改为方案 ID；模型工具测试及实际调用仍使用完整 ModelReference。
- 同一方案可被多个 Agent 使用。Composer 的锚定选择器只改当前 Session，同 Session 的多个 Thread 共享，写入确认后才按新选择发送。Agent 设置中分别管理来源定义的默认值及工作区覆盖，后者可清除。新会话和没有所属 Session 的独立执行共用该 Agent 的有效默认。
- 原执行准入冻结方案和候选配置，交给现有候选路由、预算准备、模型发送和调用记录。保留内置 Agent 的候选顺序、取消、工具闭合和终态语义。工作区后端用一张结果策略表统一处理当前请求的重试与回退、候选的跨请求冷却与恢复。每次实际回退保留执行证据，所选方案保持原值。
- 模型方案是业务生成的通用入口。普通对话、内部唤醒、持续任务触发的 Turn、生成会话、fork 和委派执行都沿原受理入口选择方案；普通派生和摘要压缩也执行完整方案。摘要能否应用仍由后续实际调用的模型核算。单模型探测和工具准确率测试继续只调用指定目标。
- 全量迁齐消费者后物理删除旧选择链；不新增方案服务进程、调度器、模型发送器、持久目录索引或运行时旧字段兼容。

## Capabilities

### New Capabilities

- `model-plans`: 模型方案身份、继承、默认值、会话选择、冻结解析、回退及跨执行接入合同。

### Modified Capabilities

- `provider-model-configuration`: 分离方案选择与底层模型引用，修改引用完整性检查和执行快照约束。
- `harness-agent-configuration-ui`: 新增原生 Settings 模型方案分类，替换 Agent 及 Composer 的模型选择交互。
- `derived-execution`: 派生请求改为可选方案选择，复用同一冻结解析，保持独立任务合同。
- `background-context-compaction`: 摘要块和合并复用冻结方案的候选路由，保留完整覆盖、累计调用预算和真实目标适用性。
- `context-budget-preparation`: 手动和自动压缩共用方案选择，同时保留实际目标模型的预算约束。
- `agent-capability-preparation`: 明确业务准入选择方案，封存后的内部调用和只读容量检查使用实际模型。
- `gateway-model-credentials`: 执行凭据准备范围改为所选方案的真实候选，定义读取仍不解密目录。

## Impact

- 配置：`configs/workspace_inline.jsonc`、`workspace_schema.jsonc`、继承校验和 `ConfigService`／`LlmResolution`／`SessionDefaults`。Workspace 配置 v4→v5；Gateway 配置和密钥库合同不变。
- 业务与存储：`AgentService`、`SessionService`、session catalog／创建 intent／导航投影、工作区默认值、消息队列冻结输入／Job metadata、执行准入和既有冻结派生计划。改变格式的 owner 分别登记版本，不机械提升无变化数据库版本。
- 执行：沿 `prepare_agent_model`／`AgentModelSetup` 接入方案候选，正式对话、普通派生与压缩使用共同候选路由和原模型派发。跨请求冷却由原工作区后端运行时持有，跳过与恢复探测结算进入工作区运行日志，真实模型调用继续沿现有 Trace 记录。迁齐运行时和初始执行种子的冻结字段，保留跨协议封存、窗口缩小、真实代理及冷读回归。
- 前端：`src/clients/workbench/src/settings/`、`modelPicker.ts`、`react/chatView.tsx`，以及 `src/clients/web` 的 Composer、会话镜像、API、展示偏好与类型。
- 协议：Python DTO、`proto/backyard/workspace/v2/`、OpenAPI、SDK 和 Web 生成结果、所有直接／间接调用方及相关测试。既有公共模型探测接口不改成方案探测。
- 迁移：当前发布基线工具未登记已验收 release；不据开发数据补造自动迁移。实施前复核支持来源，保留原数据并按各 owner 的正式升级约定处理，本变更不授权转换真实 dev／用户 Home。
