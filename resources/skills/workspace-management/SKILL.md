---
name: workspace-management
description: 创建工作区、连接 Gateway、管理设置、跨端同步 Provider、模型方案和 Agent。Create workspace, manage Gateway connections and sync settings.
---

这是随产品发行的只读指引。先用 search_tools 核实 workspace_management 的可用性，再通过 invoke_extension_tool 发起。没有权限或发起窗口不可用时，说明限制。不要运行脚本、代发管理请求、修改文件或索要密钥。

- create_workspace、gateway_connections、gateway_settings 分别指向添加工作区、入口 Gateway 的连接管理和对应 Gateway 的设置。工具返回办理入口即结束。用户在工作台选择目录或连接、配对、授权和保存，不能宣称操作已完成。
- sync_providers、sync_model_plans、sync_agents 返回同一个导入流程的分类入口。请用户在目标端的「设置 → 用户数据 → 导入配置」选择后端共享层或具体工作区，也可以从分类里的「从其他位置同步…」进入。在一个来源一次勾选所需 Provider 或单个模型、模型方案和 Agent，连同依赖一起预览。确认仅加入草稿，仍需用户保存来源。凭据留在原处，缺失时请用户在目标端绑定。
- 需要用户在工作台选择或授权时，说明办理入口，继续独立工作。不要轮询或把打开界面当作已保存。
- 每次只处理一份目标草稿。仅按实际回执说明保存、导入、待重启、共享层生效范围及缺凭据数量。取消或拒绝立即停止。连接失效、撤权或结果未知时不换路、不重发，按原操作编号核对目标设置。

```json
{"tool_name":"workspace_management","arguments_schema":{"additionalProperties":false,"properties":{"action":{"enum":["create_workspace","gateway_connections","gateway_settings","sync_providers","sync_model_plans","sync_agents"],"title":"Action","type":"string"}},"required":["action"],"title":"WorkspaceManagement","type":"object"}}
```
