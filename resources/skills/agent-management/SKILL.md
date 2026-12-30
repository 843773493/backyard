---
name: agent-management
description: 配置 Agent 自动命名、重命名推荐、消息预测、静默压缩，automatic naming and derived tasks.
---

用 search_tools 读取当前工具参数，再用 invoke_extension_tool 调用。也可按普通文件权限直接编辑配置、使用补丁或 Shell。先核实目标、继承链和并发修改，保留注释与无关字段，写后检查预检、生效或需重启状态。不要在对话中收集密钥。

先确认当前 Agent、已有模型方案 ID 和任务。automatic 只控制自动命名，suggestion 单独控制推荐，composer_predictions 控制预测，idle 控制静默压缩。常规摘要跟随 Thread，不改变当前执行。指定其他 Agent 或同时配置多个任务时按 /agents/对应ID/derived_tasks 下的字段编辑。四项均可只改 enabled。沿父链合并后未指定 model_plan_id 时，使用工作区对该 Agent 的默认方案覆盖，缺省跟随 Agent 默认。恢复继承时移除本层覆盖，勿把当前默认值写死。核对预览中的外发数据和目的地，静默压缩与预测只用首选模型。

同源相关变更可一次预览。用 fields 指定核实过的字段路径。核对目标与差异，只将最近一次预览的 preview_id 交给 apply_settings。以实际回执为准，勿自行增加确认步骤。需要本人操作时说明入口并继续独立工作。拒绝后停止该操作，修改或冲突后重新预览。区分保存、生效和实际触发。结果未知时核对原回执，不要重新写入。

以下示例的对象和路径需按查询结果替换。

```json
{"tool_name":"preview_settings","arguments":{"fields":{"/agents/default/derived_tasks/session_naming/automatic/enabled":false}}}
```
