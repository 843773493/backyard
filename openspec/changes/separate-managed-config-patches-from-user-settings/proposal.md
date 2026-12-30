## Why

同一 Home 中的两份配置都能编辑，但用途不同。需要让用户和模型清楚哪些设置随新包替换，哪些设置适合长期保留。

## What Changes

- **BREAKING** 新包安装或升级时，直接用包内对应内容覆盖目标 Home 的 `config/gateway.jsonc` 和 `config/workspace.jsonc`。旧内容不合并、不搬到本地配置。普通启动不会覆盖这两份文件。
- `*_inline.jsonc` 继续随包提供内置默认。无后缀文件可用于修改默认值或临时打补丁，用户和模型均可编辑，构建时可以直接修改待打包的配置内容。
- 日常设置默认写入 `*_local.jsonc` 或所选工作区的 `.bkyd/workspace.jsonc`。保留来源选择，明确标注随包覆盖的文件。
- 沿用现有文件归属、读写权限、层名、父链和迁移流程。此次只改变安装时替换的内容和设置入口的引导。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `configuration-bootstrap` 区分构建、新包安装和普通启动的文件处理。
- `target-scoped-settings` 明确默认保存位置、手动编辑和模型编辑行为。

## Impact

涉及发行打包、安装与更新入口、设置来源选择和 Agent 设置说明。沿用配置加载、校验、热应用及待重启处理。现有来源标识、协议和数据库结构不变。
