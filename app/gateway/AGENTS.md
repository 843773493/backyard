# 目录用途

`app/gateway/` 存放独立的本地 Gateway 服务。入口 Gateway 按请求指定的目标及连接解析路由，并校验其归属、可用性和授权。未指定连接时由 Gateway 判定能否唯一解析。详见[跨端路由与资源归属](../../docs/architecture/cross-end-routing.md)。

登记连接恢复和重连由 registry 按连接合并。路由提交显式选择，使用原有租约及重连结果，不遍历其它连接探测。入口认证拒绝证明只由本机认证边界写入；代理不透传下游同名字段。

新增跨端数据时，在所属模块写清谁持有和修改原件、默认向哪里读写，以及切换[共享来源](../../docs/architecture/cross-end-routing.md#用户数据来源)会影响哪些操作。仅参加共享的个人数据使用 [GatewayUserData.resolve](user_data.py)。凭据、连接登记、工作区数据和独立配置继续走各自入口。

## 职责树

```text
app/gateway/
├── main.py + lifespan.py + route_registry.py   应用装配、启动恢复、路由注册
├── routes/                                      Gateway 自有 HTTP API，按资源分组
├── server/                                      启动装配、工作区透明代理、页面实时复用
├── protocol/                                    Gateway 控制面协议与代理元数据转换
├── registry/                                    工作区目标注册、持久化、路由租约和投影
├── runtime/                                     本机/SSH 工作区进程、端口和生命周期
├── control/                                     Gateway 全局状态、配置应用和控制面 API
│   ├── gateway_state/                           全局状态库及配置应用账本
│   ├── gateway_registry/                        全局工作区目录账本
│   ├── gateway_config_source/                   配置来源和版本账本
│   ├── gateway_config_events/                   配置事件投递账本
│   └── gateway_runtime_generation/              运行配置代次和健康证明
├── federation/                                  Gateway 间身份、授权、通道与 RPC
├── search/                                      联邦搜索范围、跨目标查询编排及稳定归属
├── config/                                      Gateway 配置读取、校验和热重载
├── theme/                                       Gateway 图片资源和壁纸来源
└── 根层模块                                     鉴权、凭据、SSH、设备连接、代理等横切能力
```

按数据归属和调用方向选目录：新增 Gateway 自有 URL 放 `routes/` 并由 `route_registry.py` 登记；
工作区业务请求的透明转发放 `server/`；工作区身份、来源、目标和路由租约
归 `registry/`；启动、停止和监视运行进程归 `runtime/`；Gateway 全局配置与账本归 `control/`；
跨 Gateway 的身份与 RPC 归 `federation/`。根层文件只保留跨这些边界复用的能力，不在代理层复制工作区业务规则。

根层模块索引：`auth.py` 校验本地与联邦访问凭据；`credentials.py` 管理 Gateway 联邦凭据和身份；
`federation_pairing.py` 提供凭据签发命令；`managed_workspaces.py` 和 `remote_gateway.py` 协调直接及远端
工作区目标；`ssh_command.py`、`ssh_config.py`、`ssh_connections.py` 解析 SSH 配置并生成连接参数；
`server/attach_assets.py` 发布 Gateway 管理的 Browser/Terminal attach 静态资源，插件业务服务由 `server/service_plugin_proxy.py` 统一代理；`proxy_upstream.py` 转发上游 Gateway 请求；
`device_connections.py` 管理设备连接 API；`diagnostics.py` 汇集 Gateway 诊断信息；`runtime_proof.py`
负责运行配置应用与健康证明；`service_types.py` 定义共享服务类型；工作区 UUID 由既有 `app/core/workspace_identity.py` 管理。浏览器展示偏好由客户端现有存储管理，图片仍归 `theme/`。不要仅因文件变长就按语法类型拆分；应先找出独立的数据 owner 和调用边界。

# 可修改内容

- Gateway FastAPI 入口
- 工作区目标注册、激活状态、完整重连来源信息的持久化和状态检查
- 本机后端进程与 SSH 隧道进程管理
- HTTP 透明代理和页面实时订阅的 WebSocket／NDJSON 转发

# 不可修改内容

- 不要在 Gateway 中实现 Agent 业务逻辑。
- 不要把具体会话、消息、工具执行规则复制到 Gateway。
- 不要让 Gateway 直接读写被代理工作区的 `.bkyd` 业务数据。
- 不要把 Gateway 注册表、激活状态、SSH 隧道日志或 Web 展示状态存入默认工作区。

# 规范

- Gateway 负责路由、目标生命周期、透明转发及联邦搜索的范围／跨目标查询编排；领域匹配和索引仍归工作区原 owner。
- Gateway 自有控制面持久化数据位于 `${BACKYARD_HOME:-~/.backyard}/state/gateway/`；产品诊断日志按共享合同归 `${BACKYARD_HOME:-~/.backyard}/state/logs/`。
- 诊断入口在事件循环取得工作区来源快照；目录枚举、日志元数据和选中正文读取复用 `run_sync_shielded` 交给 worker，避免旧实例文件累积时阻塞其他 Gateway 请求。
- 旧实例日志维护由 lifespan 持有唯一后台任务，启动后及每小时从当前配置读取预算，在受保护 worker 中执行；失败立即记录，关闭等待正在执行的维护结算。空间维护不进入普通请求。
- 运行中的 Gateway 通过 [Gateway 状态库](control/gateway_state/AGENTS.md)持久化注册表。重启后的 SSH 重连沿用登记的主机、端口、用户、远端路径和私钥路径等来源参数，临时 `backend_url` 仅用于当前代连接。私钥内容保留在原凭据文件。
- 恢复目标失败时应保留明确的 `connection_error` 供 API 和前端观察，不得伪装为已连接。
- 失败时直接抛出明确错误，不要静默切换到其它工作区。
- 连接配置与运行事实分开：配置来源连接沿原配置 writer 提交，手工来源连接由 registry 保存参数及启用状态；SSH 参数解析只接收 active 配置快照。`remote_gateway.py` 编排原注册、重连和停用，registry 负责来源、修订和路由引用约束，隧道与联邦 channel 仍各自拥有释放职责；HTTP 不复制生命周期编排。
- SSH 配置主文件、Include 读取、路径展开及 `ssh -G` 非零退出在原来源层共用诊断出口；普通错误保留阶段、类别与适用系统码／进程退出码，完整进程输出及日志次错留原 cause，不把失败当作空连接清单。
- 联邦凭据消费者共用`credentials.py`的原读取链；失败只公开artifact、阶段、类别与系统错误码，保留直接cause，位置只留诊断。解码/字段异常可能含凭据正文，不写入日志；仅打开时缺文件表示未配置，不把后续权限或缺件失败变为空清单。
- 联邦凭据读写共用同一错误出口；原发布链只管理本次临时文件与fd，fdopen成功才转交关闭责任，发布前失败保留原授权。发布和收尾同时失败保留全部原异常及因果；取消身份不改写，不扫描清理其它尝试，完成原子替换后不再删除已不存在的临时文件。
- 新增子目录必须补充自己的 `AGENTS.md`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
