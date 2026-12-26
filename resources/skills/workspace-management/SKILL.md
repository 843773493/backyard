---
name: workspace-management
description: 创建工作区、连接 Gateway、管理设置、跨端同步 Provider、模型方案和 Agent。Create workspace, manage Gateway connections and sync settings.
---

这是随产品发行的只读指引。先用 search_tools 核实 workspace_management 的可用性，再通过 invoke_extension_tool 发起。没有权限或发起窗口不可用时，说明限制。不要运行脚本、代发管理请求、修改文件或索要密钥。

- create_workspace 打开添加工作区流程。gateway_connections 打开入口 Gateway 的连接管理。gateway_settings 让用户选择连接并打开对应 Gateway 设置。opened 只表示进入操作界面，实际目录、配对、授权和保存由用户在工作台完成，不宣称操作已完成。
- 从发起对话所在工作区已保存的定义同步时，按依赖顺序分别使用 sync_providers、sync_model_plans、sync_agents。用户在原窗口选择定义、目标连接、工作区与共享层或工作区层。核对稳定 ID 和同 ID 更新，先确认外发，再核对预检结果并决定是否保存。目标缺少凭据时请用户在目标端绑定，不能根据同名凭据改绑。
- 每次只处理一个目标来源和一类定义。分别报告各次回执的保存、导入、待重启、共享层生效范围及缺凭据数量。取消或拒绝立即停止。连接失效、撤权或结果未知时不换路、不重发，按原操作编号核对目标设置。

```json
{"tool_name":"workspace_management","arguments_schema":{"additionalProperties":false,"properties":{"action":{"enum":["create_workspace","gateway_connections","gateway_settings","sync_providers","sync_model_plans","sync_agents"],"title":"Action","type":"string"}},"required":["action"],"title":"WorkspaceManagement","type":"object"}}
```
