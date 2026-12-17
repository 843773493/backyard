# 目录用途

本目录存放浏览器扩展工具组的产品级 Skill。

# 可修改内容

- 可以维护浏览器工具调用顺序、按需 schema 查询、页面锁和对话框处理说明。

# 不可修改内容

- 不放浏览器 manager 状态、截图、下载文件或用户页面数据。
- 不混入 Gateway Context、Web 搜索或测试工具说明。

# 规范

- 工具调用必须通过固定入口 `invoke_extension_tool`。
- `SKILL.md` 中的工具名称必须与 Workspace 工具注册表保持一致。
- 参数 schema 以 Workspace 注册表为唯一来源，用 `search_tools` 按精确工具 ID 查询，Skill 不复制 JSON schema。这里只说明流程、页面身份、锁和观察结果的边界。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
