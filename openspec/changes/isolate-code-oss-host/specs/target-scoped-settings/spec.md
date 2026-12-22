## MODIFIED Requirements

### Requirement: 设置归属必须复用原 owner 而非统一成新配置域

Workbench 展示设置、Gateway runtime 配置、Workspace 配置、会话设置、Gateway 用户视图和 registry 手动操作 SHALL 保留各自权威来源及提交语义。已接入的客户端偏好 SHALL 只使用原用户／Profile 配置 owner；不得读取、创建或写入原生工作区／文件夹设置，不显示无法生效的原生项目作用域。Backyard 业务设置保持原显式目标、来源和 writer，界面及命令 MUST NOT 根据原生标签、项目配置或 Profile 变化改投业务写入。统一设置 UI 只导航／编辑合法对象，MUST NOT 将非配置状态伪装成 runtime candidate，或增加跨 Gateway 自动继承／同步规则。业务配置更改不得只写前端状态。

#### Scenario: 布局与工作区默认 Agent 分别修改
- **WHEN** 用户修改当前 profile 的布局，再修改 B1 的 default_agent
- **THEN** 两者分别写原展示态和 B1 配置 owner，不互相产生对方的配置提交；既有会话继续遵守原 Agent 绑定规则

#### Scenario: 业务文件不是客户端配置来源
- **WHEN** 业务工作区 A 与 B 的 `.vscode/settings.json` 含冲突值，用户切换导航、打开其中一个文件，再在客户端设置修改编辑偏好
- **THEN** 业务文件只作为显式打开的普通文件；切换或读取文件不改变有效客户端偏好，客户端保存只改当前用户／Profile，不写这两个文件或触发业务配置提交
