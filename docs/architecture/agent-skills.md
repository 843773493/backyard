# Agent Skill 资源布局

## 当前源码布局

- 独立内置 Skill 从 [`resources/skills/`](../../resources/skills) 随运行时发布，例如 `gateway-context` 和 `web-search-fetch`。发行路径由 runtime manifest 的 `skill_resources` 指定。
- 随插件交付的 Skill 由对应插件清单登记，随包安装。例如开发工具的 Browser、Debug 及渠道插件的通信说明。[开发工具清单](../../plugins/developer-tools/plugin.jsonc) · [渠道插件清单](../../plugins/gateway-channels/plugin.jsonc)
- Workspace 后端读取工作区根下的 `.boxteam/skills/` 和 `.codex/skills/`。仓库自身的 `.codex/skills/` 属于开发 checkout，打开该 checkout 为业务工作区时才按工作区来源读取。

## 运行时加载链路

Gateway 将 [`settings.gateway.runtime.workspace.default_skill_groups`](../../configs/gateway_inline.jsonc) 传给受管 Workspace 的 `BOXTEAM_DEFAULT_SKILL_GROUPS`，由 Workspace 选择并注册对应的发行包内置资源。插件 Skill 和 Gateway 用户 Skill 从认证 Gateway 发布的来源快照读取，内容留在其原来源。工作区目录由 Workspace 后端观察。[目录装配](../../app/agents/skill_catalog.py)

同名 Skill 按 `workspace > gateway > network > inline` 选择。工作区内 `.boxteam/skills/` 高于 `.codex/skills/`。同层同优先级的重名会报告冲突；目录条目保留原资源 URI 和来源身份。[优先级与冲突处理](../../app/services/business/resource_derivations/skills.py)

## 动态扩展工具契约

Skill 说明工具的用途、调用顺序和前置条件。`search_tools` 从当前目录返回工具的实际入口、参数 schema 和有效策略；非直接工具统一经 `invoke_extension_tool(tool_name, arguments)` 调用。启用与执行权限由工具配置和策略决定。发行包内置 Skill 的编写约定见[资源目录](../../resources/skills/AGENTS.md)。[工具发现协议](../../openspec/specs/task-oriented-tool-discovery/spec.md)

## 新增 Skill 组

按以下顺序修改，保持源码、默认配置和发行包一致：

1. 独立内置 Skill 组在 `resources/skills/<skill-group>/` 新增 `SKILL.md`；随插件发布的说明放入插件已声明目录，名称和描述从 frontmatter 派生。
2. 独立组需要默认启用时，更新 Gateway 内置默认值。开发模板继承该来源，只有确有开发专用选择时才覆盖。[配置目录约定](../../configs/AGENTS.md)
3. 如果 Skill 使用新的扩展工具，补齐 Workspace 工具工厂、工具策略和 `configs/workspace_inline.jsonc` 中的默认工具配置；不要把工具启用逻辑放进 Gateway。
4. 测试从原 manifest 或内置资源来源安装、发布并读取，验证 metadata、完整 URI 读取和相关工具调用。fixture 只保存测试特有输入。
