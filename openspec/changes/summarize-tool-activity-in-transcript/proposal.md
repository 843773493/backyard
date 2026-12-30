## Why

用户看到「思考 5 · 工具 12」时，需要知道这组做过什么。短工具完成到下一次模型响应之间可能相隔几秒，目前这一段和已结束的历史都只剩数量。展开后，扩展入口名称、编排代码和原始回执也很难说明实际工作。为了解一行摘要而补读参数、结果和子调用详情会增加等待，还可能暴露秘密。

## What Changes

- 保留思考与工具数量、折叠层级和已有活动计时。执行时展示当前动作和可安全展示的目标，工具间隙和结束后展示本组主要工作类别，单列失败和结果未知。
- 在原工具 UI 声明增加可选类别与目标字段。工作区后端沿原执行入口生成安全的单行展示信息，客户端负责本地化、排序、合并和布局。普通工具、插件、MCP、扩展信封和编排子调用共用一套规则。
- `invoke_extension_tool` 按已绑定目标展示，一次调用计一次。`run_code` 保留一个顶层工具，子调用单独计数，按实际工作参与类别汇总。折叠时不加载编排明细。
- 通过原事件、活动快照和历史轻投影交付同一事实。仅保留有界的调用摘要与编排统计，不新增数据库、接口、模型请求、输入参数或审批。Shell 只提供可安全展示的短预览，不接入 Tree-sitter 或命令语义分类。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `tool-capability-controls` — 工具声明、可信目标绑定和展示字段提取。
- `turn-message-stream` — 当前调用及子调用的展示信息随业务事件和快照更新。
- `session-turn-history` — 从已有安全投影恢复折叠摘要，维护原详情读取边界。
- `programmatic-tool-calling` — 编排父子统计、实际目标和详情层级。沿用 [PTC 提案](../add-programmatic-tool-calling/specs/programmatic-tool-calling/spec.md) 的执行语义，在该能力归档后合并此增量。
- `conversation-process-presentation` — 单工具行、实时状态与活动组工作摘要。

## Impact

涉及工具声明与现有 SDK、协议生成、后端工具调用与历史投影，以及 Web 和 Electron 共用的 Workbench 会话界面。与[活动组当前 Item](../add-activity-group-live-item-summary/design.md)的衔接见 [design.md](design.md)。无需用户配置模型或开启额外功能。
