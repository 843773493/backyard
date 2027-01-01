---
name: model-management
description: 查询和修改 Provider 代理、网络、模型与方案，核对继承、主备、看图和容量，测试模型连通性。Provider proxy, model plans, credentials and testing.
---

优先用 search_tools 查设置工具，再用 invoke_extension_tool 调用。日常改设置无需读源码、日志或运行 Shell。用户指定直接编辑文件或工具未覆盖时，按普通文件权限操作，自行核实继承、并发修改和生效状态，保留注释与无关字段。不要在对话中收集密钥。

按名称或 ID 搜索，沿 next_action 读取。connection 给出连接来源、继承和可编辑字段，服务商的 models 分页展示各模型是否沿用其代理。按用户范围核对 target 和实际引用，已有对象按 children 编辑，切换类型时核对 variants。共享节点的改动可能影响多个引用者，预览中核对 effective_changes 和 profile_impacts，overridden 表示下游另有覆盖。回执 fanout 只涵盖已观察的工作区。

用 search_settings 的 domain=model_plan、provider 或 model 查目录，省略 query 可分页列出。当前请求实际采用的模型查 domain=context、identity=current，不带 target，按 next_action 查询生效能力。新增 Provider 使用全新 ID 和不含凭据的 endpoint，更改已有地址前核实引用此连接的方案、外发目标与凭据绑定。模型和方案用稳定 ID，不能按同名对象推断。ChatGPT 使用原服务模板与目标机 Codex 登录。不要索要令牌、代替用户登录或将 OAuth 指向其他地址。

已生效的 Provider 可单独通过 preview_settings 的 model_action 请求 credential、discover 或 test。提供 provider_id，只有 test 必须再提供 model_id。三种操作各自经 apply_settings 提交，不能合并，也不能提供凭据正文或引用。credential 返回本人办理入口，调用随即结束。请用户在目标工作区的服务商设置选择或新建密钥并保存来源，ChatGPT 在目标机完成 codex login。不要自动打开窗口、轮询或代为提交。未验证不表示可用。换址请在设置页重新确认凭据绑定。discover 读取上游目录，test 仅发送产品固定问候，可能产生费用。按 observed_at 说明结果时点，目录可见不证明已通过测试。

同源相关变更可一次预览。用 fields 指定核实过的字段路径。核对目标与差异，只将最近一次预览的 preview_id 交给 apply_settings。以实际回执为准，勿自行增加确认步骤。需要本人操作时说明入口并继续独立工作。拒绝后停止该操作，修改或冲突后重新预览。区分保存、生效和实际触发。结果未知时核对原回执，不要重新写入。

较大的模型或方案编辑可按需用 `preview_settings` 草稿分批暂存。`draft_id`、`revision` 和最终 `preview_id` 必须取自同一 Thread 当前运行时工具结果；每批最多 12 个模型，replace 后使用新 revision。Fork、新运行时或重启后重新开始。分页与撤销方式见 `backyard-settings` Skill。

以下示例的对象和路径需按查询结果替换。

```json
{"tool_name":"read_settings","arguments":{"domain":"model_plan","identity":"default"}}
```

```json
{"tool_name":"preview_settings","arguments":{"fields":{"/llm/model_plans/default/name":"日常"}}}
```
