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
## Provider 用量与费用归属

[工作区计量服务](../../app/services/infrastructure/provider_usage/service.py)按所属 Gateway 分区保存真实发送尝试及 UTC 日汇总。共享 Backend 中各工作区独立装配。候选切换和 SDK 重试按实际 HTTP 发送计数，目录发现、本地回放及无发送的预检不入账。采集不依赖请求日志、进程采样或上下文预算。会话删除不级联删除计量明细和汇总。

[工作区交接](../../app/services/infrastructure/provider_usage/store.py)沿受管 Backend 的认证通道批量交付已变化的日分组绝对值。只有所属 [Gateway 账本](../../app/gateway/control/provider_usage/__init__.py)持久确认才推进已同步修订。年度查询在所选 Gateway 读取，近期请求详情须再按目标工作区权限路由。跨端转发不复制账目，结清状态与用量缺报、金额缺报分别判断。

[计价](../../app/runtime/provider_pricing.py)只在官方 OpenAI 端点、实际返回模型和本地 LiteLLM 目录条件可核实的情况下给出 USD 参考值。上游费用仅识别 OpenRouter 官方端点在原响应中报告的请求 USD 金额。兼容代理、缺失分项或未核实的其他计费协议不据此推算真实扣款。行为与验收见 [计量合同](../../openspec/changes/add-provider-usage-metering/specs/provider-usage-metering/spec.md)。

## Thread 通信

通用通信以同一 Session 的 Thread ID 或精确 Thread URI 寻址。Workspace 通信服务冻结发件方、收件方、操作身份和实际投递结果。跨 Gateway 时由联邦端点校验连接、原发件方及精确 Thread 归属，回执对账继续使用原收件事实。委派结果沿原发起 Thread 返回。[Workspace 通信服务](../../app/services/orchestration/communication/service.py) · [联邦 Workspace 端口](../../app/gateway/federation/workspace_port.py)

普通 Thread 依靠会话目录、执行准入和按 Thread 存放的信箱运行。团队贡献由 Workspace 从已核验的随附制品装配，负责成员资格、工作项和派发回执，向通用准入提交已核验的条件，并为具备资格的 Thread 发布 CSM 来源。[Workspace 生命周期](../../app/workspace_lifecycle.py) · [团队操作](../../plugins/team/service.py) · [Thread 通信合同](../../openspec/changes/decouple-team-and-unify-thread-messaging/specs/thread-collaboration/spec.md)

## 变更后的验收

沿实际用户入口验证两条连接都指向同一个远端工作区，选第二条后检查普通请求和后续订阅或交接调用。覆盖无显式选择的歧义、显式连接失效，以及同一资源的 URI 和归属保持稳定。涉及签名联邦操作时补验对应 channel；涉及界面交互时通过实际 Workbench 和入口 Gateway 观察请求与结果。对外行为与协议验收见 [Gateway 联邦 OpenSpec](../../openspec/specs/remote-gateway-federation/spec.md)。
