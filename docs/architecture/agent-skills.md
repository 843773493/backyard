# Agent Skill 资源布局

## 当前源码布局

- 独立内置 Skill 从 [`resources/skills/`](../../resources/skills) 随运行时发布，例如 `gateway-context` 和 `web-search-fetch`。发行路径由 runtime manifest 的 `skill_resources` 指定。
- 随插件交付的 Skill 由对应插件清单登记，随包安装。例如开发工具的 Browser、Debug 及渠道插件的通信说明。[开发工具清单](../../plugins/developer-tools/plugin.jsonc) · [渠道插件清单](../../plugins/gateway-channels/plugin.jsonc)
- Workspace 后端读取工作区根下的 `.bkyd/skills/` 和 `.codex/skills/`。仓库自身的 `.codex/skills/` 属于开发 checkout，打开该 checkout 为业务工作区时才按工作区来源读取。

## 运行时加载链路

Workspace 从有效配置的 [`settings.workspace.resources.skill_sources.bundled_groups`](../../configs/workspace_inline.jsonc) 选择并注册对应的发行包内置资源。更新应用于下一项 Job，已开始的 Job 保留冻结配置。插件 Skill 和 Gateway 用户 Skill 从认证 Gateway 发布的来源快照读取，内容留在其原来源。工作区目录由 Workspace 后端观察。[目录装配](../../app/agents/skill_catalog.py)

[用户数据来源](cross-end-routing.md#用户数据来源)只选择用户自有 Skill 文件。消费 Gateway 通过[用户文件发布](../../app/gateway/federation/skill_sources.py)读取来源 Gateway 自己的文件，保留本端插件按工作区授权的贡献。停用用户级 Skill 不改变显式网络来源、插件或内置组。管理与导入入口位于「设置 → 用户数据」，工作区的 `create_skill` 仍只创建工作区资源。

同名 Skill 按 `workspace > gateway > network > inline` 选择。工作区内 `.bkyd/skills/` 高于 `.codex/skills/`。同层同优先级的重名会报告冲突；目录条目保留原资源 URI 和来源身份。[优先级与冲突处理](../../app/services/business/resource_derivations/skills.py)

## 动态扩展工具契约

Skill 说明工具的用途、调用顺序和前置条件。`search_tools` 从当前目录返回工具的实际入口、参数 schema 和有效策略；非直接工具统一经 `invoke_extension_tool(tool_name, arguments)` 调用。启用与执行权限由工具配置和策略决定。发行包内置 Skill 的编写约定见[资源目录](../../resources/skills/AGENTS.md)。[工具发现协议](../../openspec/specs/task-oriented-tool-discovery/spec.md)

外观按用户要做的操作分流。安装、卸载主题包由 [插件管理](../../resources/skills/plugin-management/SKILL.md) 处理。选择或关闭已安装的插件主题、切换基础配色、调整壁纸和遮罩均通过 [工作台设置](../../resources/skills/workbench-settings/SKILL.md)。[所选窗口](../../src/clients/workbench/src/settings/clientActions.ts) 从入口 Gateway 的安装库存解析主题，调用设置页共用的 Profile 保存入口。远端 Thread 无需提供设备、插件或 Profile 标识。

## 工具执行与本人操作

[确认中间件](../../app/agents/tool_confirmation_middleware.py)只处理显式启用的 LangChain 策略。默认调用由对应工具核对业务权限、目标及操作回执，直接返回结果。设置预览和记忆目标的冻结不授予权限。显式要求确认时，原业务入口提供本次操作说明，批准后仍要核验，未命中的调用不触发这些说明回调。

需要本人参与的操作由用户在原入口独立办理，参考[异步留言](../../app/agents/tools/user_questions.py)与 [MCP 授权续办](../../app/agents/tools/connections.py)。历史检查点、手动按钮和实际提交回执均不代表新调用已获批准。详见[默认工具循环](../../openspec/changes/optimize-agent-tool-continuation/design.md#默认工具循环与人工操作)和[客户端动作合同](../../openspec/changes/add-agent-assisted-backyard-settings/specs/agent-assisted-settings/spec.md)。

## 新增 Skill 组

按以下顺序修改，保持源码、默认配置和发行包一致：

1. 独立内置 Skill 组在 `resources/skills/<skill-group>/` 新增 `SKILL.md`；随插件发布的说明放入插件已声明目录，名称和描述从 frontmatter 派生。
2. 独立组需要默认启用时，更新 Workspace 内置配置的 `resources.skill_sources.bundled_groups`。开发模板继承该来源，只有确有开发专用选择时才覆盖。[配置目录约定](../../configs/AGENTS.md)
3. 如果 Skill 使用新的扩展工具，补齐 Workspace 工具工厂、工具策略和 `configs/workspace_inline.jsonc` 中的默认工具配置；不要把工具启用逻辑放进 Gateway。
4. 测试从原 manifest 或内置资源来源安装、发布并读取，验证 metadata、完整 URI 读取和相关工具调用。fixture 只保存测试特有输入。
