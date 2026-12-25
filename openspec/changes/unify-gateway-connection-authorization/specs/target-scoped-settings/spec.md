## MODIFIED Requirements

### Requirement: 远端配置必须在远端授权并持有唯一有效事实

配置和扩展管理 SHALL 沿已认证连接抵达原生目标。目标原 owner SHALL 执行配置读写、CAS、候选状态、运行前置条件、秘密脱敏及状态发布。Relay SHALL 保留目标、请求身份、错误和已接受操作身份。

#### Scenario: 远端配置与插件管理共用连接
- **WHEN** A 经 B 的 SSH 签发凭据读取配置、提交合法候选并操作 B 的插件
- **THEN** B 的原 owner 完成操作并返回本机提交结果，秘密仅返回脱敏投影或引用
