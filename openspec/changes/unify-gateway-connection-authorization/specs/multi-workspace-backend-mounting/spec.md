## MODIFIED Requirements

### Requirement: 工作区物理根必须绑定到唯一原生 Gateway

创建、浏览、替换、重启和移除工作区 SHALL 由目标原生 Gateway 使用已认证的 SSH 配对连接接受请求，在原注册、目录和运行时 owner 核验并提交。每个物理根 SHALL 只绑定一个原生 Gateway 所有的稳定 Workspace ID。

#### Scenario: 远端新建工作区
- **WHEN** A 通过 SSH 配对 B 并选择 B 上可写的目录
- **THEN** B 针对该目录执行权威注册和启动，A 通过同一连接获取稳定工作区身份
