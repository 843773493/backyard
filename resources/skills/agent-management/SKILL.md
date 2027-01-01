---
name: agent-management
description: 用 read_settings 查询默认助手、语言、时区、工具策略、自动命名、消息预测和静默压缩。Agent language, timezone and derived tasks.
---

优先用 search_tools 查看设置工具参数，再用 invoke_extension_tool 调用。核对目标、继承链和预览，提交后按回执判断生效或需重启状态。用户指定直改或工具未覆盖时，可按普通文件权限编辑配置，自行核实并发修改和生效状态，保留注释与无关字段。不要在对话中收集密钥。

核对当前助手的派生任务时，直接用 read_settings 的 domain=task，identity 选下面的任务 ID。以返回的 effective 为准。某层未填写开关不等于显式关闭。要查其他助手时按字段路径读取。automatic 只控制自动命名，suggestion 单独控制推荐，composer_predictions 控制预测，idle 控制静默压缩。常规摘要跟随 Thread，不改变当前执行。指定其他 Agent 或同时配置多个任务时按 /agents/对应ID/derived_tasks 下的字段编辑。四项均可只改 enabled。沿父链合并后未指定 model_plan_id 时，使用工作区对该 Agent 的默认方案覆盖，缺省跟随 Agent 默认。恢复继承时移除本层覆盖，勿把当前默认值写死。核对预览中的外发数据和目的地，静默压缩与预测只用首选模型。

同源相关变更可一次预览。用 fields 指定核实过的字段路径。核对目标与差异，只将最近一次预览的 preview_id 交给 apply_settings。以实际回执为准，勿自行增加确认步骤。需要本人操作时说明入口并继续独立工作。拒绝后停止该操作，修改或冲突后重新预览。区分保存、生效和实际触发。结果未知时核对原回执，不要重新写入。

以下示例的对象和路径需按查询结果替换。

```json
{"tool_name":"preview_settings","arguments":{"fields":{"/agents/default/derived_tasks/session_naming/automatic/enabled":false}}}
```
