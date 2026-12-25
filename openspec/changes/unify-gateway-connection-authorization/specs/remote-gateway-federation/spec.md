## MODIFIED Requirements

### Requirement: SSH 反向访问须经拨号端用户授权

A 经 SSH 配对 B 时，B SHALL 验证本机签发的入站凭据后接受 A 经 HTTP、WebSocket 和联邦 RPC 请求。操作继续按实际目标和领域 owner 校验。

A SHALL 默认阻止 B 通过该连接主动发起的反向业务，按现有 registry 和原生非模态通知确认。连接页提供同一允许、拒绝和撤销决定。授权 SHALL 绑定 A 的连接登记、B 的 Gateway ID 和握手公钥，并按修订提交。同一身份重连保持决定，删除连接或身份变化重新确认。

批准 SHALL 使 B 能按原协议访问 A 本机业务，且 SHALL NOT 要求附加逐项联邦权限。撤销 SHALL 阻止新请求，终止本机在途等待并阻止在途结果披露。真正访问第三台时，中继 A SHALL 另外核验对认证来源的显式中继规则。

#### Scenario: 正向配对
- **WHEN** A 使用 B 实例经 SSH 签发的有效凭据，读取 B 的配置、工作区或插件
- **THEN** 请求进入 B 的原业务 owner，A 的本机反向决定不影响该方向

#### Scenario: 反向确认与撤销
- **WHEN** B 首次访问 A，随后 A 允许、B 重试并发起等待，随后 A 撤销
- **THEN** 第一次请求返回待确认，重试可进入原 owner，撤销后的新访问和在途结果被阻止

#### Scenario: 显式第三台中继
- **WHEN** A 已允许 B 反向访问，B 以 A 为中继访问 C
- **THEN** A 仅在 B 获显式中继允许时向 C 发送经过身份和路径绑定的请求

#### Scenario: 出站凭据不能用作入站凭据
- **WHEN** 对端将 A 本机保存的出站凭据副本提交给 A 的 HTTP 或 channel 握手
- **THEN** A 拒绝该请求

#### Scenario: 外部设备发现
- **WHEN** 外部设备提交本机签发的有效设备凭据
- **THEN** 可读取配发信息列出的联邦清单和工作区目录；设备凭据不能用于 Gateway 配对通道或管理入口

## ADDED Requirements

### Requirement: 旧版 Gateway 直连配置自动升级

从 Insiders 1.0.21 升级时，系统 SHALL 沿原配置维护流程转换 Gateway v6 的 JSONC 与 SQLite 配置，在停写后备份原件并在恢复服务前校验候选。转换 SHALL 保留中继规则和各来源层的覆盖顺序。直连 allow 仅在规则精确绑定对端 Gateway 和认证主体且本机持有该对端有效的入站 SSH 签发记录时才能自动移除。

#### Scenario: 已授权规则由 SSH 连接接管

- **WHEN** 旧层只声明了可核实的直连 allow、旧默认值或中继规则
- **THEN** 自动备份并移除这些直连 allow 和显式旧默认值，保留中继规则
- **AND** 再次启动无需重复迁移

#### Scenario: 旧直连限制需要用户决定

- **WHEN** 旧配置存在直连 deny、非默认策略或无法确认 SSH 授权归属的直连 allow
- **THEN** 只读预检说明需要用户决定的规则位置并保留原件
