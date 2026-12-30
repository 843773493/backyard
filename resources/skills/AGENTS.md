# 目录用途

`resources/skills/` 存放项目共同分发的内置 Agent Skill。它们是发行包中的只读说明资源，不属于某个具体用户工作区。

# 可修改内容

- 可以新增或维护产品级扩展工具组的 `SKILL.md`。
- 可以调整 Skill 的 frontmatter、调用顺序、参数说明和安全边界。
- 可以新增对应的目录级 `AGENTS.md`，帮助后续 Agent 快速理解工具组边界。

# 不可修改内容

- 不放用户工作区的自定义 Skill、会话数据、工具结果或测试运行产物。
- 不在 Skill 中注册工具或实现工具 factory；工具注册仍由 Workspace 配置和 `app/agents/` 负责。
- 不把测试专用 `test_tool_2`、`large_test_output` 的说明混入产品默认 Skill bundle。

# 规范

- 一个子目录对应一个稳定 Skill 名称，目录名必须与 frontmatter 的 `name` 一致。
- 每个 Skill 必须包含 `SKILL.md`，frontmatter 必须声明 `name`、`description`；`allowed-tools` 仅作说明，不注册或授权工具。插件工具关联由其 manifest 声明。
- Skill 只能描述正式支持的工具。是否可执行由原工具策略决定，读取说明不启用工具。遵守[Thread 自循环与用户操作](../../AGENTS.md#thread-自循环与用户操作)，不要把预检、核对结果或独立的本人操作写成模型须逐次请示、轮询或等待。工具导出的 schema 与源码一起更新。
- 设置相关 Skill 通过 search_tools 读取实际工具定义，给出精简的 JSON 示例（tool_name、arguments），按真实工厂校验参数及字段，不复制完整 Schema。设置工具之外也可按普通权限编辑真实文件，说明并发、继承与生效条件。
- 其他隐藏工具若声明参数契约，使用 tool_name 和 arguments_schema。无需重复 invoke_extension_tool 的固定外层定义。
- 默认启用列表由 `configs/workspace_inline.jsonc` 的 `settings.workspace.resources.skill_sources.bundled_groups` 控制，不在 Skill 文件中自行声明启用状态。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
