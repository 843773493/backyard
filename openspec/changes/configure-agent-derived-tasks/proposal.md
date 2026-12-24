## Why

会话命名由 Thread 发起，现有开关却在模型方案页按整个工作区设置，并把生成建议与自动改名绑定在同一种模式。不同 Agent 无法独立选择启用哪些派生用途。普通摘要只围绕容量准备，用户无法主动选择在预计缓存冷却后，用低价模型保留任务进度并缩短下一次请求。Composer 也缺少基于刚完成对话的下一条用户消息建议。

## What Changes

- Agent 管理新增「派生任务」。配置属于所选 Agent，沿目标工作区的 Workspace 配置来源继承。改名弹窗内的「生成会话名称」和后台自动命名分别开启，沿用原命名输入范围、Fork 资格及目录提交规则。
- 常规摘要跟随 Thread 当前模型方案，新 Thread 的方案默认来自 Agent。在原压缩设置和候选链路中增加静默压缩，可选指定模型、静默时长和触发方式。定时生成与下一次真实活动生成复用现有摘要候选，只有原上下文 owner 能在新请求边界采用。
- 同工作区的用户 Fork 默认继承静默时长和触发方式，跨工作区 Fork 使用目标 Agent 的完整策略。目标独立开始计时。恢复继续识别原执行和候选，静默准备不会重写已封存请求或原历史。
- Composer Predictions 作为可选 Agent 派生用途，在 Thread 完成且无后继时开启当前 Composer 的自动补全。之后每次编辑都更新建议，空草稿使用整条建议，已有文本使用匹配的续写。两者共用有界历史前缀，优先复用候选及匹配的在途请求，结果仅交付申请的 Composer。Tab 填入草稿，发送沿原流程。
- 扩展后续派生用途时复用当前调度、调用额度和模型适配，取材、触发和结果提交由各领域 owner 管理。

## Capabilities

### New Capabilities

- `agent-derived-task-policy` — Agent 级配置、继承、方案解析、授权和迁移合同。
- `context-idle-compaction` — 静默事实、到期调度、费用型准备、Fork 独立计时与请求采用。
- `composer-predictions` — 完成 Turn 上的有界取材、瞬时预测和用户操作。

### Modified Capabilities

- `harness-agent-configuration-ui` — 派生任务入口从模型方案管理移到 Agent 管理。
- `model-plans` — 对齐静默与预测使用方案首选成员、派生配置引用校验及既有普通候选合同。
- `model-assisted-session-naming` — 以独立开关替代工作区模式，明确每种命名的 Agent 来源和结果权威。
- `background-context-compaction` — 区分摘要生成方案与续聊目标方案，增加静默触发来源并保持原候选门禁。
- `context-budget-preparation` — 容量自动压缩与显式静默授权各自控制触发，继续共用目标请求的容量判定。
- `derived-execution` — 共同入口支持有截止时间的瞬时结果持有，沿用统一配额、取消和模型发送。
- `checkpoint-context-branching` — 为用户 Fork 冻结可复制的静默参数和目标计时边界。
- `responsive-session-composer` — 定义预测的非阻塞接入、键盘交互及原草稿归属。

## Impact

- 配置、编辑与验证涉及 Workspace schema、Agent 配置 owner、工作区会话默认值和 Workbench Agent 管理。旧全局命名字段由原 Workspace 校验报告，保留来源文件。
- 后端涉及 Job 的准入与收敛事实、命名服务、摘要候选和 CSM 请求边界、派生调度、用户 Fork 及观察流。新增数据须按所属 Workspace 或 Thread 的已定结构版本纳入维护。
- Web 与 Electron 共用 Workbench 和 Composer。预测经入口 Gateway 路由到目标 Workspace，使用已建立的观察或有限请求传输。
- 参考 Codex 的下一条消息预测及 VS Code 的行内候选复用。预测前缀缓存命中及成本以 Provider 实际返回的数据核验。
