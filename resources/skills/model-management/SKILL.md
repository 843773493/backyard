---
name: model-management
description: 查询和修改 Provider 代理、网络、模型与方案，核对继承、主备、看图和容量，测试模型连通性。Provider proxy, model plans, credentials and testing.
---

优先用 search_tools 查设置工具，再用 invoke_extension_tool 调用。日常改设置无需读源码、日志或运行 Shell。用户指定直接编辑文件或工具未覆盖时，按普通文件权限操作，自行核实继承、并发修改和生效状态，保留注释与无关字段。不要在对话中收集密钥。

修改服务商代理时，按下面的顺序操作。

1. 用 `search_settings(domain="provider", query="服务商名称")`，核对稳定 ID，沿命中项的 `next_action` 读取。查看 `connection.network`、本层与继承值和 `chain`。查单个模型用 `domain="model"` 和返回的完整模型 ID。
2. 核对 `connection.proxy.target` 与用户选的范围。“所有工作区”只影响继承该来源的工作区。“当前项目”只改项目层。共享节点会影响其他引用者，不能换一个 source_key 就假定同名节点等价。范围不符时先核对来源与引用。
3. 将该 target 和 `children` 返回的叶字段路径交给 `preview_settings`。已有显式代理只改 URL 时，fields 只传 URL 路径与带 http:// 或 https:// 的地址。切换模式时按 `variants` 补齐必填字段，用 remove 移除不再适用的本层字段。不要替换整个 proxy。
4. 核对 `source_changes`、`effective_changes` 和 `profile_impacts`。overridden 表示下游另有覆盖，unreferenced 表示当前工作区没有引用该来源的节点。按本次 preview_id 提交一次。回执中 active 表示当前工作区已应用，fanout 只报告已观察的工作区。无需用 Shell 反复验证。用户需要实测时再按模型的 `connection.test_action` 单独预览和提交，测试可能计费，只证明该模型当次的结果。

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
