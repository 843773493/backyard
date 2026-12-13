## Context

`app/gateway/runtime/service_plugins/runtime.py` 持有绑定、启动回执、运行代际与实例失效。调试发现和代理仍直接读取 `slots`，Channels 虽已使用 `PluginRuntimeView`，仍从中取得进程 URL、令牌和可变停止事件，通过运行管理组件的 HTTP client 自行登记、订阅和发送。运行钩子以 `previous=None` 表达接管后补应用，难以区分启动、接管和参数变更。

Workspace 的 Terminal／Browser client 已复用 `GatewayTransportConnection`，各自又构造插件代理路径、受信任身份头和服务引用。两个 attach 页面也各解释一遍目标 Gateway、连接和服务版本。Browser 页面从 socket 引用推导会话文件的 HTTP 路由。Browser 二进制帧由插件写、attach 页面读。Python SDK 已有具名命令路由和观察路由，MCP stdio 又注册基础管理端点并核验日志去向。

未知命令名在 Gateway 读取声明时会抛出 `StopIteration`。Python 插件只装 SDK 命令路由时，注册成功，但执行即使收到 `X-Request-ID` 仍缺产品中间件设置的请求上下文。一个无关插件的 `channels` 参数能够让 Gateway 通道账号读失败。通道弹窗通过整份快照的差异推断本次注册流程，注册的后续动作和发送的每个分段又各自解析当前实例，可能把原操作交给替换实例。

## Goals / Non-Goals

让每个消费者取得其操作所需的已核实实例、服务或注册身份、原请求上下文和业务回执。范围覆盖 Gateway 运行接线、跨宿主 SDK、通道账号及注册接入、终端／浏览器产品接线与插件装配中的重复能力。生命周期恢复、权限、未知结果、业务消息协议和持久化布局沿现行合同。

## Decisions

### 1. 实例查询和调用由现有 Gateway 运行管理组件提供

| 模块 | 需要知道 | 应由其他 owner 提供 | 使用方式 |
| --- | --- | --- | --- |
| 目标 Gateway 插件运行管理 | 实际进程、冻结绑定、ready 回执、精确实例及已发布的服务、失效 | 请求是否获业务授权、贡献是否可用由各入口及贡献 owner 判定 | 代理和业务桥读取可用服务结果，或经它访问同一实例的具名内部端点 |
| 服务代理和调试接线 | 当前请求、显式连接、业务授权、请求涉及的观察或 DAP 服务 | 进程是否就绪、原实例是否仍有效 | 先核对访问，再从运行管理组件取得原实例服务结果。调试仍保留原生 Workspace 准入、控制流和 DAP 合同 |
| 具名命令路由 | 请求、命令所需能力、参数和有序回执、剩余期限 | 已核实的实例、命令声明与精确注册、实例失效 | 注册查询、执行和取消经同一运行管理入口，路由负责鉴权、传输及流结算 |
| Channels | provider 声明和登记、账号配置、会话、发送结果及未知结果 | 进程 URL、令牌、共享 HTTP client、可变停止事件 | 用精确实例调用由运行管理组件支持的通道端点，订阅自己的事件并消费实例失效信号 |

复用原实例解析、ready 回执和关闭机制。入口 Gateway 继续核定显式联邦连接并持有路由租约，目标 Gateway 负责原生工作区或 Gateway scope 的本机实例解析。调用所需的 `instance_id`、版本、工作区和服务来自目标端权威结果。贡献自身的校验仍在其 owner。有界请求和流沿原路由直至结束或失效，代理继续执行原授权复核和失效清理。跨代回复按原代际结算，结果未知的发送、注册和调试操作沿既有规则处理。

把启动、接管后的首次对账、同实例账号参数变化写成明确的生命周期语义，消除 `requires_reconcile` 用空前值编码接管状态的约定。保持原装配关系和已有钩子，按确实需要的输入调整命名，无需新的贡献总线。有关的代理和调试发现移除对 `slots`、进程句柄和 `ready` 条件的重复读取。

具名命令先执行原路由和基础访问检查，再从目标 Gateway 已核实的原实例匹配命令及 `registration_id`。查询沿现有授权返回该实例的注册。已获基础访问的请求若指向未知命令、过期注册或退役实例，按现有冲突回执拒绝，且不发送给处理者。调用和取消从核实后的声明取得命令所需能力，调用再应用原参数与结果校验器。SDK 继续以 `call_id` 关联在途调用，取消只作用于同命令、同注册的原调用。保留联邦授权复核、剩余期限和未知结果语义。

### 2. SDK 收录被真实消费者共享的 wire 和管理合同

- **Node SDK `browser-protocol`** 共享 Browser 画面帧的编码与解码。用两端均可用的字节类型表达现有四字节大端元数据长度、UTF-8 JSON 和 JPEG 布局。协议负责帧字段和长度，插件负责帧缓存、流控和会话操作，页面负责字节统计、`Blob` 和绘制。普通收帧沿现有传输，保持同一帧跨连接复用，避免增加图像拷贝和网络往返。
- **Python SDK 基础运行管理** 从现有命令路由提取实例身份、status／ready 回执、shutdown 受理、诊断应用及观察的公共装配，保留各包实际声明的能力和现有端点。日志去向的解析和验证复用 SDK 已有能力，保留 MCP 对实际日志描述符和原文件身份的核验。MCP bridge 保有 MCP 生命周期、stdio 子进程收尾和 Uvicorn 关闭回调。`accepted` 仅代表受理，Gateway 继续确认实际进程退出。
- **Python 受管请求上下文** SDK 在专用受管执行入口通过本机和实例凭据认证后，使用 Gateway 传入的 `X-Request-ID` 设置本次请求状态，并复用已有 `request_context`。沿用现有请求 ID 的非空文本合同，绑定覆盖处理者、完整事件流及关联诊断，结束或取消时释放。缺失或无效的 ID 在处理者运行前明确拒绝。应用级 `TraceMiddleware` 仍归产品宿主，管理探测继续沿原请求合同。命令验收包通过公开 SDK 接入，用真实 Gateway 核对并发请求 ID 和事件流。
- 插件的页面绘制、主题素材、Workspace 配置和授权、通道平台适配及各插件进程的收尾策略分别留在当前 owner。Alpine Lake 继续声明主题和素材，Gateway 交付声明的资产，Workbench 解析有效设置并渲染。

### 3. 两个运行面共用产品内部接线

- 在 Workspace 现有 Gateway transport 周边收敛路径、目标和版本参数、身份头及回复到服务引用的读取。各领域继续确定自己的绑定、业务参数、事件、超时和错误回执。Debug 保留专用控制协议，只消费适用且语义相同的公共接线。
- 在产品的共享 attach 层集中消费精确服务身份及打开时选择的 Gateway 连接。WebSocket 保留原 socket 服务和附加授权；Browser 在已有附加结果中另取经 Gateway 核实、与 socket 属于同一实例的 HTTP 下载服务引用，HTTP 请求仍使用原读取授权。任一服务及连接不匹配时拒绝对应操作。该引用随现有响应交付，页面无需额外请求或保存第二份路由。
- 会话内 `/downloads` 文件仍由 Browser 实例服务提供。已发布截图和录制继续通过 Workspace 浏览器产物 owner 的 `browser-captures` URI 和原文件交付入口操作。用从插件生成到 Workspace 解析、列举、下载、删除的合同验收锁住标识和相对布局，继续识别既有已发布产物。公开标识和 URI 规则沿原资源身份合同维护。`.boxteam/browser-manager/captures` 和 `.pending` 是实现所需的本地约定，路径编码、暂存和发布留在产物接入链。

### 4. 命名随实际接线迁移

将 `developer_tools_entries.py` 移入 `app/gateway/server/` 并以 `developer_tools_proxy_policy.py` 命名，规则类型称 `PluginServiceProxyPolicy`。它描述 Terminal／Browser 服务入口的方法、授权及流式属性。开发工具插件中承担进程装配的 `backend.js` 随对应切片统一为包内的 `entry.js`，并迁齐清单、构建和测试。Browser 大入口触及 HTTP／WebSocket 分发时，沿包内已有 `transport/` 下沉相应分发逻辑。Workspace client 随接线迁移命名为 Browser／Terminal 插件 client，避免与实际 Node Manager 混淆。

`BundledPackageRetention` 随现有后台清理与卸载接线移至 `app/gateway/plugins/`，继续复用原引用核对和卸载临界区。纯 Skill 文法移至 `app/domain/skill_frontmatter.py`，供 Gateway 安装校验、贡献发布、Agent 工具与 Workspace 读取共同引用。沿用 BoxTeam 和 Codex 来源的各自文法、错误码及原正文偏移。来源发现、覆盖优先级及 activation 留在各自的 owner。

`app/gateway/server/attach_assets.py` 从产品发行目录读取 Terminal／Browser attach 页面及协议资产，handler 用 `serve_attach_asset()` 和 `serve_attach_protocol_asset()`。保留 `/api/gateway/attach/*`、原资产范围和路径校验；联邦 manifest 的能力字符串 `auxiliary_proxy` 继续沿现有协议。[静态资产入口](../../../app/gateway/server/attach_assets.py) · [联邦能力](../../../app/gateway/routes/federation.py#L93)

### 5. 通道配置归属与注册回执

通道配置 owner 消费插件目录已有的安装声明，以确切的 `package_id/plugin_id/provider_id` 通道贡献确定待解析的配置。当前已交付的 QQ 和飞书在包缺失时，仍按原稳定贡献身份识别原配置来源中的既存账号，包为 `boxteam.gateway-channels`、插件为 `channels`、provider 为 `channels.qq` 或 `channels.feishu`。这覆盖从未绑定聊天或没有私有输入引用的账号，且只支持查看和清理。运行仍要求当前有效声明及登记。其它插件的同名字段交其自身 schema 解释。管理快照和运行协调共享同一账号解析规则，普通快照只消费允许公开的配置事实，实际秘密在原 Gateway 凭据交付边界解析。

注册入口的操作回执携带本次 `flow_id` 及现有同步快照，`begin` 返回 Gateway 已核实并登记的流程，后续动作回执交付同一 ID。联邦代理核对原请求和目标 Gateway，再经原选定连接返回回执。页面凭该 ID 及打开时的目标选择注册面板，沿原快照／实时订阅按 ID 接续最新状态。先到的实时终态或更新后的状态不能被迟到的操作回执覆盖。该 ID 只在操作回执中标记本次流程，快照和事件保持原业务形状。Gateway 路由、联邦代理、Workbench 和生成协议同批迁移。

一次注册在现有内存流程中冻结 Gateway、包版本、实例和 provider 登记；poll、cancel、confirm 及候选清理沿同一身份。实例换版或 provider 重新登记时，结清原流程并呈现明确终态。保存继续由配置 owner 按原候选、授权和配置 revision 结算，已提交的保存保留其结果。正常 Gateway 接管恢复 provider 登记和已保存账号的观察，未结清扫码沿其原内存生命周期，不恢复未知操作。一次多段发送同样冻结原运行目标，后续段开始前沿原规则复核有效性，保留已确认段及原失败或 unknown 结果。

手工注册由 provider 声明所需字段及秘密属性。Workbench 复用通道注册表单按声明渲染，Gateway 按本次核实的声明检查字段并沿既有私有输入保存和注入，SDK 复用同一提交及脱敏合同。迁齐写入、候选回执、账号状态投影和运行注入中的固定字段假设。QQ 和飞书仍使用原 `app_id` 和 `app_secret`，原配置及秘密引用沿用。扫码继续按 provider 已声明的方法提供。

为 Telegram Bot API 预留只含一个必填秘密字段 `bot_token` 的手工注册形状。用测试 provider 经正式 Workbench、Gateway 和 SDK 验证，平台边界使用本地替身，生产界面只显示实际安装并已发布的 provider。正式 Telegram 适配接入时可用 `getMe` 验证 token，从返回的 bot ID 取得账号身份；脱敏应覆盖 Bot API URL 路径中携带的 token。正式适配还需明确卸载后可核实的账号归属来源。真实 Telegram 收发和账号验收留待正式接入。

### 6. 共享 Bun 构建准备

Developer Tools 和 Gateway Channels 共用一个显式声明、在导出包目录中可独立取得的构建期依赖。各包保留自身装配入口与源码锁；共享入口只在暂存目录置入 SDK tarball、更新暂存锁并执行冻结安装，继续隔离凭据、禁用安装 hook 并使用正常 Bun 缓存。共享实现进入现有依赖缓存的实际输入，缓存只复用已完整发布的准备结果。Developer Tools 继续负责目标 Node ABI 的受控 `node-pty` 原生构建。Gateway 按原规则独立校验完整制品，运行制品及运行 SDK 只携带运行依赖。

## Risks / Trade-offs

- 实例换代可能发生在查询返回与使用之间。沿原精确身份执行，观察原实例失效，保留迟到回执与正在运行实例的代际归属。
- SDK 收敛可能改变关闭回执或视频帧字节表现。用同一输入比较帧格式，走真实托管启动／停止，检查 MCP stdio 和命令型 Python 插件仍按自身资源所有权结算。
- 接线共用可能误传凭据或增加往返。本机身份、联邦授权、会话下载与附加分别走已有边界。普通交互满足 `interactive-latency-budgets`，计至完整响应或页面上真实可用的读取／输入，包含重试、内部请求及序列化。版本、归属和授权沿 owner 实际使用边界校验，验证事实随绑定版本、实例或权限失效。

## Migration Plan

先复用 `decouple-workspace-and-gateway-owners` 的代理策略和 Browser 已发布产物入口，再迁移实例解析、SDK 和各生产消费者。通道回执及 Browser 附加结果按各自纵向链路更新协议、联邦、UI 和测试。联邦合同版本和发布升级沿仓库已有规则评估。缺少所需字段的回执明确报告不兼容，注册操作结果未知时维持原结算规则。各切片同步移除被替代的入口，通道快照、插件运行线协议、包身份、持久目录和产物字节沿原合同。
