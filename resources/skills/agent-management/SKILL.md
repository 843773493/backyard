---
name: agent-management
description: 用 read_settings 查询默认助手、语言、时区、工具策略、自动命名、消息预测和静默压缩。Agent language, timezone and derived tasks.
---

优先用 search_tools 查看设置工具参数，再用 invoke_extension_tool 调用。核对目标、继承链和预览，提交后按回执判断生效或需重启状态。用户指定直改或工具未覆盖时，可按普通文件权限编辑配置，自行核实并发修改和生效状态，保留注释与无关字段。不要在对话中收集密钥。

用 search_settings 的 domain=task 列出当前助手的派生任务，按名称区分独立开关，沿 next_action 核对 effective，使用 children 返回的字段路径。其他助手按其实际 ID 查字段。未指定方案时沿用工作区为该助手选择的方案，缺省跟随助手默认。常规摘要跟随 Thread。移除本层覆盖可恢复继承。核对预览中的外发数据和目的地，静默压缩与预测只用首选模型。

同源相关变更可一次预览。用 fields 指定核实过的字段路径。核对目标与差异，只将最近一次预览的 preview_id 交给 apply_settings。以实际回执为准，勿自行增加确认步骤。需要本人操作时说明入口并继续独立工作。拒绝后停止该操作，修改或冲突后重新预览。区分保存、生效和实际触发。结果未知时核对原回执，不要重新写入。

```json
{"tool_name":"search_settings","arguments":{"domain":"task"}}
```
