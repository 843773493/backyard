# 跨端路由与资源归属

用户在工作台选择连接时，操作和后续观察都沿该选择送到入口 Gateway。以同一远端 Gateway 经两条连接导入为例，用户选择第二条后，打开资源、补读、订阅和续页都应继续使用第二条。首次选择的界面仍可展示多个连接的状态。

## 身份和职责

| 层 | 职责 | 源码入口 |
| --- | --- | --- |
| Workbench／客户端 | 记录界面选择、在操作发起时捕获目标，交给共享传输入口 | [工作区请求身份](../../src/clients/web/src/api/workspaceIdentity.ts)、[Workspace HTTP 入口](../../src/clients/web/src/api/http.ts) |
| 入口 Gateway | 解析目标、验证连接与目标的关联、校验授权并持有转发租约。用户未指定连接时由入口 Gateway 决定是否能唯一解析 | [工作区连接登记](../../app/gateway/registry/remote.py)、[工作区代理](../../app/gateway/server/workspace_proxy.py)、[Gateway 管理路由](../../app/gateway/server/management_routes.py) |
| 目标 Gateway／Workspace | 在来源端执行领域操作并产生回执和事件。目标 Gateway 处理其自有管理业务，Workspace 后端处理工作区业务 | [Gateway 路由登记](../../app/gateway/route_registry.py)、[工作区 API](../../app/api) |

工作区的稳定身份是 `(gateway_id, workspace_id)`。会话、文件和其他资源引用在此基础上使用所属领域的身份。`gateway_connection_id` 是入口 Gateway 本次操作的路由选择，保留在请求和本地运行状态中。URI、持久业务引用以及服务端业务主键继续使用稳定身份。

## 端到端接线

- 传入明确选择的入口保留该连接。面板、搜索、设置等入口各自使用所属界面的选择；后续异步回调沿原操作的目标，不因焦点变化转向活动工作区。
- Workspace HTTP 和业务实时订阅复用同一组路由头。浏览器原生 WebSocket 或页面导航无法设置业务请求头时，用对应端点已有的查询参数或由 Gateway 建立的交接记录。入口 Gateway 消费连接选择，转发时保留稳定业务身份和原 `request_id`。
- 路由归属、可用性、授权和多连接歧义由入口 Gateway 判断。对显式选择的连接，界面可展示投影状态，但仍须交原路由入口处理。入口拒绝时呈现原错误，已断开的显式连接也不改投同一目标的另一条连接。
- 多条认证连接可以指向同一 Gateway。联邦 RPC 按对端及连接区分 channel，替换或关闭一条连接只影响对应 channel。透明代理、实时观察和签名 RPC 各沿原有传输与授权入口。
- 正向使用目标 Gateway 经 SSH 签发的入站凭据，Gateway 及 Workspace 分别按自身的原 owner 规则处理请求。[凭据签发](../../app/gateway/federation_pairing.py)
- 外部设备使用配发信息中的联邦清单和工作区目录，设备凭据与 Gateway SSH 配对凭据分别校验。
- 反向使用拨号端登记的连接授权，通知和连接页共享同一允许与撤销决定。只有通过本机访问第三台时需要额外的显式中继授权。[联邦准入](../../app/gateway/federation/rpc.py) · [连接授权](../../app/gateway/registry/remote.py)

## 连接恢复与准入

[管理目录](../../src/clients/web/src/api/gateway/connectionDirectory.ts)按入口实例和序号合并事件、列表和管理回执。配置修订只用于配置并发控制。管理页、选择器和状态栏共用这个观察。工作区 URI 仍只表示归属；同一目标有两条连接时，观察、等待和撤销按实际连接区分。工作区后端故障按原工作区处理，RPC 单独断开不阻断可用的 HTTP。

[共享实时入口](../../src/shared/realtime.js)负责页面物理连接的退避、握手限流和取消。逻辑观察保留各自的游标和重试次数。Gateway 在入口就绪后恢复登记连接，复用有效隧道和凭据。手动重连唤醒原连接的工作，不另起拨号。状态栏以一次持续中断为界提示，短时断线不逐视图告警。

已知选路不可用时，普通写请求直接反馈。只有入口认证阶段提供与请求身份匹配的未转发证据、凭据仍是原代且请求体可重放时，客户端才刷新凭据后重发一次。转发后丢失回执由原业务按操作身份核对。

## Workspace 发起的 Gateway 请求

[工作区容器](../../app/container.py)装配 [GatewayRequests](../../app/services/infrastructure/gateway_client_common.py)，领域客户端选择目标、方法和正文。派发语义由[原路由声明](../../app/protocol/http_operations.py)，通过 `bun run gen:openapi` 从实际挂载的路由生成前后端索引。隐藏操作和工作区别名也参加 `bun run check:protocol:application`。纯查询、回执和观察可在派发前等待原连接。写入、计费、执行和冻结不能排队重放。联邦 Relay 与插件专用协议由协议 owner 核验具体分支。保留本次 `request_id`，单次调用的认证、排队、发送和读取共用截止时间。未声明业务期限时采用 Gateway 连接配置。恢复由实际选路的 Gateway 处理，已派发的写入丢失回执后由原业务按操作身份核实。原连接重启可复核登记，同名重建不能继承原操作。见[连接恢复合同](../../openspec/changes/unify-gateway-connection-recovery/design.md)。

| 领域入口 | 目标和语义 | 期限、回执或专用协议 |
| --- | --- | --- |
| [上下文和历史证据](../../app/services/infrastructure/gateway_session_context_client.py) | URI 确定来源，按角色绑定 Gateway、工作区和所选连接。联邦 relay 的取材和搜索是查询 | 核验响应身份和目标。历史变更走独立长观察，按流停滞期限释放 |
| [记忆操作](../../app/services/infrastructure/gateway_session_context_client.py) | 个人库走管理路由，项目库走工作区代理。读取、写入、发布和撤回分别登记 | 沿原库、登记、操作和贡献身份核实。查回执不补交，核验沿上层剩余期限 |
| [Thread 通信](../../app/services/infrastructure/gateway_communication_client.py) | 固定全局 Thread 地址。读、等待和活动查询与发信、回复、引导和撤回分开 | 等待使用原联邦等待期限及交付余量。启动就绪共用一次预算。发送后断线保留未确认状态 |
| [通道消息](../../app/services/infrastructure/gateway_channel_client.py) | 所属 Gateway 按发起工作区、会话与 Thread 查询绑定。发送和释放来源均为写入 | 发送受工具和连接较短期限约束，核对原绑定与操作身份。拒绝回执必须对应本次请求和原 Thread |
| [联邦搜索](../../app/services/infrastructure/gateway_search/client.py) | 只提交一次有限查询。[Quick Access 调度](../../app/gateway/search/scheduler.py)先冻结完整范围，再按分支核对登记。显式连接不用镜像替代 | 共用原期限和配额，校验序号、分支结果和汇总终态。断流不重放。显式续页携原范围、分支和游标重新核验 |
| [Fork 与工作区复制](../../app/services/infrastructure/gateway_session_context_client.py) | 核对发起方、源和目标角色。取意图、文件及分块为查询，创建和发布为写入。复制沿已绑定的双端路由 | 等待 owner 的操作沿专用响应上限。回执校验动作和目标，复制捕获校验目录修订，单次分块受原配额约束 |
| [文件导航](../../app/services/infrastructure/resource_platform/sources/gateway_resource_navigation.py)和[文本修改](../../app/services/infrastructure/workspace_files/gateway_text_mutation.py) | 导航是只读 POST，修改走固定 URI 的 file_write relay。同步工具从工作线程提交到原服务循环 | 原导航时间和响应字节上限，逐路径核对修改回执。缺回执保留效果未知。原生根绑定仅限同机，文件传输分片由[文件 owner](../../app/services/infrastructure/workspace_files/AGENTS.md)管理 |
| [Skill](../../app/services/infrastructure/resource_platform/sources/gateway_skill_sources.py)和[个人资源观察](../../app/services/infrastructure/resource_platform/sources/personal_sources.py) | Skill 元数据及导航用普通读，发布等待、条件快照与个人来源观察按原 owner 共享 | 观察连接独立于普通请求，按原发布游标、受众、修订和心跳判定。独立观察由入口分配请求身份 |
| [宿主插件](../../app/services/infrastructure/gateway_plugin_transport.py)、[配置绑定](../../app/services/infrastructure/config_service/config_workspace_plugins.py)和[凭据](../../app/services/infrastructure/gateway_secrets/client.py) | 核对目标工作区、包版本、服务实例或原凭据用途。命令、应用配置和创建凭据按写入处理 | 普通控制请求受所属协议期限约束，应用回执按原候选核对。终端字节、DAP、浏览器画面、外部 MCP 和模型 Provider 由各协议管理 |

## 用户数据来源

[用户数据设置](../../src/clients/workbench/src/settings/management/userDataSettings.tsx)编辑被配置 Gateway 的 `settings.gateway.user_data.shared_source`。父子层整体替换 Gateway 与连接身份，显式切回本机将两者都设为 `null`，恢复继承则移除当前层的覆盖。状态协议 `GatewayUserDataStatusDTO.source` 报告实际生效选择。候选尚未生效时，草稿和运行状态可以不同。

| 数据 | 原件归属与默认读写目标 | 切换共享来源的影响 |
| --- | --- | --- |
| 个人记忆、用户级 Skill 和用户级 AGENTS.md | `shared`，由[消费端](../../app/gateway/user_data.py)选择一个 Gateway，默认自身。来源端只提供自有数据 | 三项一起切换，分别判断开关、可读性和写权限。未结算操作按原目标对账 |
| 凭据和 SSH 连接登记 | `local`，正在配置的 Gateway | 无，保留原授权和用途 |
| 项目记忆、项目 Skill、项目指令和会话历史 | `workspace`，所属工作区后端 | 无，工具执行位置和插件受众也保持原归属 |
| 模型与 Provider、模型方案 | 各自的后端默认配置及工作区显式父链 | 无，沿原分类选择范围并保留草稿 |

表中的策略名称描述默认行为。新增数据沿所属模块明确读写边界，无需增加配置枚举。[指令与记忆观察](../../app/gateway/runtime/user_data_observation.py)及 [Skill 发布](../../app/gateway/federation/skill_sources.py)在设置关闭后继续按各自合同运行。

从 C 配置 A 时，配置请求只选择 A 及到达 A 的连接。A 自己解析到来源 B 的登记。[管理和导入](../../app/gateway/control/user_data.py)逐次核验调用方、有效来源和授权。可修改 A 的设置并不授予经 A 访问 B 正文的权限。切换来源保留两端原件。导入预览不向 B 上传候选正文，逐项确认绑定原目标和版本，冲突另行确认，未结清项沿原操作和登记核验。详见[用户数据合同](../../openspec/changes/unify-user-data-source/specs/user-data-source/spec.md)。

## 个人记忆与工作区记忆

[个人记忆](../../app/gateway/routes/agent_memory.py)由目标 Gateway 直接提供，只需 Gateway 身份和选定连接。[项目记忆](../../app/api/agent_memory.py)经工作区代理到对应 Workspace。两者使用[独立的库](../../app/services/infrastructure/agent_memory/AGENTS.md)。单条操作携带原库和条目身份，发起工作区与目标工作区各自核验。在记忆域，切换用户数据来源改变默认个人库，未结算操作继续沿原连接向原库核验。

[发起工作区](../../app/services/business/agent_memory_service.py)沿取材连接复核历史，跨库发布和撤回只向接收方提供本次发布内的贡献引用。模型组装从[同一 Backend 共享的个人快照](../../app/services/infrastructure/resource_platform/sources/personal_sources.py)和项目发布视图取值。个人快照失效时保留可用的项目记忆。详见[记忆合同](../../openspec/changes/add-history-backed-agent-memory/specs/agent-memory/spec.md)。

## Provider 用量与费用归属

[工作区计量服务](../../app/services/infrastructure/provider_usage/service.py)按所属 Gateway 分区保存真实发送尝试及 UTC 日汇总。共享 Backend 中各工作区独立装配。候选切换和 SDK 重试按实际 HTTP 发送计数，目录发现、本地回放及无发送的预检不入账。采集不依赖请求日志、进程采样或上下文预算。会话删除不级联删除计量明细和汇总。

[工作区交接](../../app/services/infrastructure/provider_usage/store.py)沿受管 Backend 的认证通道批量交付已变化的日分组绝对值。只有所属 [Gateway 账本](../../app/gateway/control/provider_usage/__init__.py)持久确认才推进已同步修订。年度查询在所选 Gateway 读取，近期请求详情须再按目标工作区权限路由。跨端转发不复制账目，结清状态与用量缺报、金额缺报分别判断。

[计价](../../app/runtime/provider_pricing.py)只在官方 OpenAI 端点、实际返回模型和本地 LiteLLM 目录条件可核实的情况下给出 USD 参考值。上游费用仅识别 OpenRouter 官方端点在原响应中报告的请求 USD 金额。兼容代理、缺失分项或未核实的其他计费协议不据此推算真实扣款。行为与验收见 [计量合同](../../openspec/changes/add-provider-usage-metering/specs/provider-usage-metering/spec.md)。

## 会话定位与查询

工作台复制的工作区、会话和会话分组 URI 都带来源 Gateway。会话移动、分组移动和绑定先核对资源类型与工作区归属。复制信息仅用于诊断。

[上下文工具](../../app/agents/tools/session_history.py)从 URI 推导稳定身份。单会话读只向指定工作区的目录查询主 Thread，发起端和中继不按裸 ID 遍历其它工作区。新观察将精确目标冻结，续页沿用原绑定。查不到或授权失效时结束本次操作。

[资源搜索](../../app/agents/tools/resource_search.py)在已选范围内按名称或正文查询，结果地址可直接交给后续工具。分支续查传回冻结范围、分支和游标。普通文件目录的 URI 确定工作区，Gateway 挂载目录另需指定执行查询的工作区 URI。

## 终端引用

[终端菜单](../../src/clients/web/src/components/panels/bottomPanel/terminalActions.ts)复制 `backyard://<gateway_id>/workspace/<workspace_id>/resources/terminal/<terminal_id>`。地址定位终端实例，不冻结复制时的画面，也不包含连接或授权凭据。面板与编辑器共用该地址，Workbench 内部的编辑器定位 URI 仅供窗口管理。

`read_file` 通过[只读导航](../../app/services/infrastructure/resource_platform/sources/resource_navigation.py)向[目标终端 owner](../../app/services/business/terminal_resources/owner.py)读取当前保留的纯文本输出。跨 Gateway 沿原授权路由，不推进任何 Thread 的续读位置或消费完成通知。已停止但保留的输出仍可读，删除后地址失效。[终端工具](../../app/agents/tools/terminal.py)的续读、输入和停止仍限当前工作区。

[浏览器工具](../../app/agents/tools/browser.py)分别使用实例地址 `backyard://<gateway_id>/workspace/<workspace_id>/resources/browser/<browser_id>` 和追加 `/tabs/<page_id>` 的标签页地址。发现实例和新建标签使用实例地址，操作已有页面时使用标签页地址。页面重建后旧地址失效，不改投当前焦点页。网页 URL、截图及录制产物继续按各自合同处理。

## Thread 通信

通用通信以同一 Session 的 Thread ID 或精确 Thread URI 寻址。Workspace 通信服务冻结发件方、收件方、操作身份和实际投递结果。跨 Gateway 时由联邦端点校验连接、原发件方及精确 Thread 归属，回执对账继续使用原收件事实。委派结果沿原发起 Thread 返回。[Workspace 通信服务](../../app/services/orchestration/communication/service.py) · [联邦 Workspace 端口](../../app/gateway/federation/workspace_port.py)

普通 Thread 依靠会话目录、执行准入和按 Thread 存放的信箱运行。团队贡献由 Workspace 从已核验的随附制品装配，负责成员资格、工作项和派发回执，向通用准入提交已核验的条件，并为具备资格的 Thread 发布 CSM 来源。[Workspace 生命周期](../../app/workspace_lifecycle.py) · [团队操作](../../plugins/team/service.py) · [Thread 通信合同](../../openspec/changes/decouple-team-and-unify-thread-messaging/specs/thread-collaboration/spec.md)

## 变更后的验收

沿实际用户入口验证两条连接都指向同一个远端工作区，选第二条后检查普通请求和后续订阅或交接调用。覆盖无显式选择的歧义、显式连接失效，以及同一资源的 URI 和归属保持稳定。涉及签名联邦操作时补验对应 channel；涉及界面交互时通过实际 Workbench 和入口 Gateway 观察请求与结果。对外行为与协议验收见 [Gateway 联邦 OpenSpec](../../openspec/specs/remote-gateway-federation/spec.md)。
