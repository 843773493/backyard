## MODIFIED Requirements

### Requirement: 仅在缺失时初始化、升级或迁移配置布局
普通启动 SHALL 仅初始化缺失的配置并沿用既有配置格式迁移流程，不覆盖当前格式的已有文件。新包安装或升级提交时 SHALL 用该包的两份默认配置直接替换目标 Home 的 `config/gateway.jsonc` 和 `config/workspace.jsonc`。这两份旧文件不参与值合并、配置搬迁或旧格式转换。此次替换 MUST NOT 覆盖已有 `*_local.jsonc`、项目 `.bkyd/workspace.jsonc` 或其他 Home 的文件。

#### Scenario: 安装后首次启动
- **WHEN** `bkyd` 启动且用户配置不存在
- **THEN** 内置生成器在 Gateway 启动前以原子方式创建带当前 `config_version` 和稳定内置工具 ID 的 Gateway、Workspace 配置及各自同目录 schema

#### Scenario: 配置已经是当前版本
- **WHEN** `bkyd` 启动且用户配置已经是当前版本
- **THEN** 启动流程验证并加载配置，不重写其内容

#### Scenario: 配置属于旧版本
- **WHEN** `bkyd` 启动且需要保留的用户配置版本低于当前版本
- **THEN** 启动流程保留用户自定义值并原子升级该配置，然后验证和加载迁移结果

#### Scenario: 部分配置已经存在
- **WHEN** 普通启动时一个用户配置已经存在而另一个缺失
- **THEN** 启动流程保留已有文件，只初始化缺失配置并验证两个配置域

#### Scenario: 模型在编译打包时修改默认配置
- **WHEN** 模型在构建过程中修改待打包的 Gateway 和 Workspace 默认配置
- **THEN** 发行包包含这两份修改后的配置，构建不会改写运行实例的 Home，安装后的默认设置反映包内修改

#### Scenario: 新包直接覆盖旧的两份默认配置
- **WHEN** 两份旧无后缀文件中有手工修改、旧字段或已撤销的临时补丁，随后安装新包
- **THEN** 两份目标文件以新包内容为准，旧字段不残留也不转存。现有本地和项目覆盖继续按实际父链生效。其他 Home 不变

#### Scenario: 普通启动保留临时补丁
- **WHEN** 用户手改或模型编辑了无后缀配置，随后检查更新、重启或重新加载，未安装新包
- **THEN** 编辑内容保留，按正常配置流程读取并报告实际生效情况，不恢复成包内原文
