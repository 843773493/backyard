---
name: backyard-settings
description: 用 search_settings / read_settings 核对当前工作区的有效设置、来源和默认助手。Workspace settings, defaults and inheritance.
---

优先用 search_tools 读取设置工具参数，再用 invoke_extension_tool 调用。日常改设置无需读源码、日志或运行 Shell。用户指定直改文件或工具未覆盖时，按普通文件权限操作，直接写入会跳过设置工具的基线核对与预览，须自行核实目标、继承链、并发修改与生效状态，保留注释与无关字段。不要在对话中收集密钥。

服务商代理、网络与模型测试请加载 `model-management`，从 `search_settings(domain="provider", query="服务商名称")` 的 next_action 开始。按返回的 target 选择范围，省略 target 默认编辑当前项目。已有对象标记 `edit=children` 时，按 children 指向的叶字段编辑，不能整体替换。

日常修改当前 Gateway 用 gateway_local.jsonc，所有工作区用 workspace_local.jsonc（仅影响同一 Home 内继承该文件的工作区），当前项目用 .bkyd/workspace.jsonc。显式指定来源时沿用目录返回的 source_key。gateway.jsonc 和 workspace.jsonc 可直接编辑，安装新包时整份覆盖，不用于长期保存。无需额外确认。

工作台配色、插件主题选择与关闭、壁纸和遮罩属于所选工作台 Profile 的外观。直接加载 `workbench-settings` 并使用四个设置工具的客户端偏好入口，无需在工作区或 Gateway 配置中搜索。

按用户目标用 search_tools 核对可用操作。search_settings 省略 domain 可同时查当前工作区、所属 Gateway 和在线窗口。优先调用命中项的 next_action。sources 中标明未完成范围，翻页仅用对应来源的 next_action，失效后重新查找。read_settings 用 identity 读取 effective、saved、inherited 和 origins。同名选项请用户选择。fields 用 JSON Pointer 指定改动，显式 null 是值。remove 列出要恢复继承的叶字段路径。

询问当前模型、默认助手或方案时先用 read_settings 的 domain=context、identity=current 区分来源、工作区覆盖、Thread 方案与实际请求。actual_model 为空时实际模型未知，不能拿主模型代替。按实际模型的 next_action 查看看图能力和输入容量。恢复工作区默认值走设置中的 Agent 工作区默认值操作，不能靠修改来源代替。

要更改个人记忆、用户级 Skill 或用户级 AGENTS.md 的来源，请引导用户打开「设置 → 用户数据 → 记忆、技能与指令」，核对正在配置的 Gateway 和当前生效来源。三项共用 `settings.gateway.user_data.shared_source`，可以分别停用。切回本机时该字段为 `{"gateway_id": null, "connection_id": null}`。恢复继承会移除当前层覆盖，可能重新选中远端。切换保留两端原件。复制本机数据需要在该页预览并逐项确认，同名冲突默认跳过。结果未确认时核验原回执。工作区设置工具不修改这项 Gateway 配置。

「其他数据」可打开原设置分类。模型与 Provider、模型方案仍按后端默认或具体工作区配置。凭据由正在配置的 Gateway 管理。共享来源离线时也可以进入这些分类。

插件设置使用 domain=plugin。管理安装、卸载、启停、切版、重启和模板时加载 plugin-management，沿用这四个设置工具和 plugin_action，按原目标、作用范围和预览提交。按返回的完整 identity（包名/版本/插件 ID）查询，逐项核对 fields。仅对 writable 为真的字段单独预览 plugin，提供 identity、field 和符合当前插件定义的 value。插件可配置不代表服务已启动或工具可用。命令、环境和秘密使用各自的专用入口。

同源相关变更可一次预览。用 fields 指定核实过的字段路径。核对目标与差异，只将最近一次预览的 preview_id 交给 apply_settings。以实际回执为准，勿自行增加确认步骤。需要本人操作时说明入口并继续独立工作。拒绝后停止该操作，修改或冲突后重新预览。区分保存、生效和实际触发。结果未知时核对原回执，不要重新写入。

大变更可在当前 Thread 分批起草。每批至多 12 个模型。检查每次返回的 `missing_references`，补齐引用后再完整预检。普通工具和 `run_code` 选择一种即可。用最后一个表达式返回结果，不用 print。下例演示如何传递真实修订，运行前将方案和修改值换成已核实的目标。

```python
stage = await call("invoke_extension_tool", {"tool_name": "preview_settings", "arguments": {
    "draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "日常"}}}})
result = stage
if stage["status"] == "success":
    draft = stage["result"]
    result = await call("invoke_extension_tool", {"tool_name": "read_settings", "arguments": {
        "domain": "draft", "identity": draft["draft_id"], "draft_revision": draft["revision"]}})
result
```

后续 `stage`、`replace`、`undo`、`discard` 和 `finalize` 都携带最新 `draft_id` 和 `draft_revision`。分页沿同一修订的 `next_offset` 读取。核对完整预览的目标、来源、来源与生效差异、外发范围及生效条件后，将本次执行返回的 `preview_id` 交给 `apply_settings`。Fork、重启或运行时释放后需重新起草。独立插件动作、凭据和模型探测不能暂存。

以下示例的对象和路径需按查询结果替换。

```json
{"tool_name":"search_settings","arguments":{"query":"自动命名"}}
```

```json
{"tool_name":"read_settings","arguments":{"domain":"field","identity":"/agents/default/derived_tasks/session_naming/automatic/enabled"}}
```
