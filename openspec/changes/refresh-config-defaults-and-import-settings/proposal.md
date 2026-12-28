## Why

升级后的 Workspace 可能仍使用旧 active 中冻结的内置配置。此时一次普通模型编辑就会夹带新版调试等需要重启的差异，连带阻塞模型切换，工具和 Skill 也可能仍按旧默认集装配。跨端复制已有设置入口，但用户难以确认哪些字段被省略、哪些会覆盖目标以及是否已生效。

## What Changes

- Gateway 和每个 Workspace 在启动发布前核对实际继承的内置来源，按原配置事务更新过期默认值。保留显式覆盖、来源文件和仍待处理的用户候选，区分发行默认变化与离线格式迁移。
- 以配置域已有 Schema、应用策略和业务校验为准，统一表单、JSONC、Agent 工具、导入及启动的检查。让新增字段自动受保护，发布时检查遗漏。
- 在「设置 → 用户数据」增加独立的「导入配置」区域。Provider 与模型、模型方案、Agent 分类入口复用同一流程。可勾选多类及条目，在一个目标来源草稿上查看差异、处理冲突并保存。
- 只传允许携带的定义，明确提示缺失凭据、未导入字段和目标不兼容项。导入后各端独立，不改变记忆、Skill 与用户级 AGENTS.md 的共享来源，不新增自动同步、配置镜像或订阅。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `configuration-evolution` 增加启动时内置来源更新、统一配置校验与发布检查。
- `target-scoped-settings` 增加从用户数据及既有分类进入的按需导入、预览、授权与提交规则。

## Impact

涉及配置域启动与受管重启、现有来源和候选服务、配置定义导出与预检协议、Workbench 设置、设置工具及发行检查。沿用原配置存储、应用回执、联邦路由和权限。无需新增用户配置字段、常驻服务或数据库。与 `converge-config-apply-settlement`、`unify-user-data-source`、`add-agent-assisted-backyard-settings` 和 `unify-gateway-connection-recovery` 共用其既有边界。
