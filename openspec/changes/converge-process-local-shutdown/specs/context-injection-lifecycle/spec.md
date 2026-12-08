## ADDED Requirements

### Requirement: Workspace 与 Gateway 按原关闭依赖释放进程内资源

Workspace 与 Gateway MUST 复用已有进程内所有权机制持有后台任务和异步释放句柄。关闭保护 MUST 覆盖首次资源获取，包含进入正式启动阶段前已获得的资源。若服务在启动中途失败，原 owner MUST 排空其中已取得的资源。启动与清理均失败时 MUST 同时保留两者的实际错误。关闭阶段须先阻止新增工作并等待所属任务退出，再释放仍被这些任务使用的客户端、存储和监管服务。同一阶段中可独立释放的资源 MUST 继续尝试释放。若某项仍在使用依赖，owner SHALL 保留所需依赖并按原关闭合同报告未完成。原进程 owner 被迫继续强制收尾时 MUST 保留失败和实际退出结果。

Workspace 的 fork 导出恢复循环 MUST 随现有维护任务关闭。关闭后端不得将尚未完成的远程导出结算为成功，后续启动沿原持久记录继续。Gateway 正常停止 MUST 允许 Backend 在 listener、代理和插件仍可服务时使用这些依赖收尾。实际恢复任务由代际生命周期持有，按工作区查询的映射仅提供等待入口。Gateway 换代 MUST 排空退出进程的本地任务，并沿原 owner 合同保留待接管或已接管的 Backend、插件及账号连接。失败候选退出不得终止它借用的活跃代实例。正常停止和配置换代均须保留实际关闭或接管结果。

Gateway 关闭期间，仍在途的启动回调 MUST 沿原 owner 等待或撤销，不能在关闭准入后重新启动已关闭的资源。未提交的配置候选按原 owner 的回执与回退合同结算。

#### Scenario: Workspace 关闭时 fork 导出恢复仍在运行
- **WHEN** Workspace 开始关闭，fork 导出恢复循环正在等待本次处理退出
- **THEN** 后端等待该循环退出再关闭它依赖的服务，未完成的导出保持原待处理记录，重新启动能继续处理

#### Scenario: Gateway 同阶段的独立释放失败
- **WHEN** Gateway 关闭时目录同步主循环已失败，且目录同步仍拥有在途读取
- **THEN** 目录同步 owner 排空这些读取并报告原失败，Gateway 继续关闭同阶段独立资源；客户端、registry 和存储在使用者退出后才释放

#### Scenario: Gateway 进入正式启动阶段前失败
- **WHEN** Gateway 已取得 registry、状态库或 HTTP 客户端，随后在注册监听回调前启动失败
- **THEN** 已取得的本地资源按实际依赖排空；清理中另有失败时，启动原因和释放错误均可核对

#### Scenario: Gateway 正常停止时 Backend 正在收尾
- **WHEN** Gateway 收到正常停止请求，受管 Backend 退出前仍需通过 Gateway 调用插件
- **THEN** 监听、代理及相应插件继续服务到原 Backend owner 完成收尾，随后排空其余本地句柄；无法完成时报告实际未完成阶段

#### Scenario: Gateway 开始监听后立即停止
- **WHEN** Gateway 已开始监听，启动回调尚未完成插件或工作区运行时恢复，此时收到停止请求
- **THEN** 在途启动沿原 owner 结算，已关闭准入的资源不会被重新启动，关闭按实际获取的资源推进

#### Scenario: Gateway 换代关闭旧进程本地资源
- **WHEN** 旧代 Gateway 按换代合同让出 listener，或候选在借用旧代实例后启动失败
- **THEN** 退出进程排空自身后台任务和不再使用的本地句柄，待接管、已接管或仍由活跃代持有的实例与连接由原换代 owner 处理
