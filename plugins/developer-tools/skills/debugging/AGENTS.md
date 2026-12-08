# 目录用途

plugins/developer-tools/skills/debugging/ 存放 Agent 源码调试工具组的产品级 Skill 说明，帮助模型在 JavaScript/Node.js 调试请求中遵循可审计的断点、检查和结束流程。

# 可修改内容

- 可以维护调试工具的使用顺序、调用示例和安全提示。

# 不可修改内容

- 不在本目录注册工具、启动调试进程或实现 Inspector 协议。
- 不放测试工作区、会话、断点状态或运行时日志。

# 规范

- Skill 名称必须保持为 debugging，由 debugging 插件的 contributes.skills 显式发布。
- 精确参数契约由调试工具注册表维护，通过 `search_tools` 按需读取。Skill 只保留常用调用示例和业务约束，不复制参数 schema。
- Skill 中的工具名称必须与 Agent 工具注册表一致；不向模型暴露 Inspector 端口、WebSocket 地址、threadId 或 frameId。
- 模板示例；在整理 AGENTS.md 时请保留此行。
