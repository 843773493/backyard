## MODIFIED Requirements

### Requirement: Workspace configuration provides a debug namespace

Workspace 有效配置 SHALL 支持可选的 `runtime.debug` 命名空间，按内置默认配置、用户级配置、用户本地覆盖和工作区 `.boxteam/workspace.jsonc` 覆盖的顺序解析。配置 schema SHALL 校验 `enabled`、`default_adapter`、`command_timeout_seconds`、`node`、`python` 和 `launch_profiles` 及其字段，未知字段须明确报错。

`runtime.debug` 提供工作区的 adapter、默认值和启动模板。保存的工作区调试配置单独持久化。启动按当时的有效模板解析，运行期间保留已解析的启动参数。

#### Scenario: Existing configuration without debug settings remains valid

- **WHEN** 有效的工作区配置未声明 `runtime.debug`
- **THEN** 配置通过 schema 校验，调试入口使用内置默认值或报告能力未启用

#### Scenario: Workspace override selects a debug profile

- **WHEN** 工作区覆盖 `runtime.debug.launch_profiles`
- **THEN** 后续启动按有效 profile 解析，已有运行、已保存配置和其他工作区保持原有数据

### Requirement: Portable debug configurations are shared within a workspace

Workspace Backend SHALL 在 `.boxteam/debug/node/configurations/` 保存共享调试配置，包含稳定 ID、名称、schema 版本、入口脚本、工作目录、参数、profile、断点和源码锚点、修订与修改时间。路径使用工作区相对路径。配置内容独立于工作区 JSONC 和 Gateway 配置，也独立于进程、Inspector 连接、运行时验证、调用栈、变量和动作审计。Thread 记录自身调试动作，临时运行及其断点不会创建配置。

#### Scenario: Saved configuration is changed or merely used

- **WHEN** 用户或 Agent 更改持久参数或断点，或仅启动、附加及触发源码重校验
- **THEN** 实质修改会刷新修改时间，其余操作保留原时间。共享查询按修改时间倒序排列

#### Scenario: Session is forked or removed

- **WHEN** 复制或删除 Thread
- **THEN** 共享配置和工作区运行不随 Thread 复制或删除

#### Scenario: Saved configurations survive a backend restart

- **WHEN** 保存多套配置后重启工作区后端
- **THEN** 任意 Thread 均可查询原配置及断点，运行状态由实际进程和运行登记决定

#### Scenario: Legacy Thread configuration is present

- **WHEN** Thread 节点保留旧 `debug/node.json` 或 `debug/node/configurations/`
- **THEN** 产品跳过这些配置文件，共享列表只显示由工作区保存或显式导入的配置

## RENAMED Requirements

- FROM: `### Requirement: Multiple portable debug configurations are stored at session scope`
- TO: `### Requirement: Portable debug configurations are shared within a workspace`
