## Context

[插件发行](../../../docs/architecture/runtime-distribution.md#随运行时交付的插件)已有按目标装配、版本跟随和进程托管。[MCP 安装与工具合同](../../specs/mcp-installation-management/spec.md)由工作区维护工具目录、调用资格和结果。现有 stdio 插件按工作区运行。在 Windows 和 Linux 上为每个工作区分别启动裸 `cua-driver mcp` 会得到多个独立运行时，绕过上游的进程内协调。

## Goals / Non-Goals

- 用一条跨平台链路完成发现、操作、截图和错误回传。项目决定调用归属，上游决定如何操作桌面。
- 首版覆盖原生应用。保留现有浏览器工具，不重复发布浏览器控制、录像、模型扩展、驱动更新或宿主管理工具。
- 不开发远程桌面、虚拟屏幕产品功能、窗口锁或 Thread 调度器，不承诺整段任务独占桌面。

## Decisions

### 接入顺序与职责

| 环节 | 沿用的入口 | 本次补齐 |
| --- | --- | --- |
| 装配、安装、启停 | [内置制品](../../../packaging/runtime/bundled-plugin-builds.json)、[安装服务](../../../app/gateway/plugins/packages.py)、[插件运行时](../../../app/gateway/runtime/service_plugins/runtime.py) | Gateway 级插件及原生程序的可执行交付 |
| 服务登记与目录 | [注册](../../../app/services/infrastructure/mcp/registrations.py)、[连接监督](../../../app/services/infrastructure/mcp/catalog_owner.py) | 来源工作区绑定精确的目标 Gateway 服务 |
| 工具准入 | [冻结目录调用](../../../app/agents/tools/extension_invocation.py)、[调用租约](../../../app/services/infrastructure/mcp/execution_handles.py) | 从真实调用保留归属和操作身份，不在插件重新推导 |
| 选路与转发 | [后端公共请求入口](../unify-gateway-connection-recovery/specs/cross-end-state-sync/spec.md)、[服务代理](../../../app/gateway/server/service_plugin_proxy.py) | 绑定实际连接，分清调用者与服务所在范围 |
| 实际操作 | 目标插件、官方 MCP 与共享驱动 | 插件核验设置并分配上游会话，驱动处理平台输入 |
| 结果和历史 | [MCP 适配](../../../app/services/infrastructure/mcp/tool_adapter.py)、[消息编码](../../../app/services/infrastructure/rollout_context/checkpoint/message_codec.py) | 保真交付上游已知结果，跟踪未确认副作用 |

### 安装、登记与工具发现

1. 在 `plugins/` 下按包维护清单、锁、上游制品和配套说明。按现有默认内置制品发布到 Home，使用 Gateway 范围的 `services`、`configuration` 和 `skills` 贡献。随包安装不等于启用。Gateway 插件开关只控制这台电脑的服务，不写入工作区默认插件列表。
2. 复用工作区 MCP 管理及 `connections.manage` 的服务选择、预览与提交。由目标已安装声明填入 `transport=plugin` 的精确服务引用，无需用户输入命令、网址或手工配置驱动。沿用原授权、预检和临时／持久选择，注册默认不等待用户审批，已绑定后不逐次询问。安装、普通搜索、调用工具均不暗中注册。服务已启动但工作区未绑定时指向现有连接入口。只有连接就绪并完整发布目录后才可调用。
3. 由工作区 `McpCatalogOwner` 在原注册、刷新、连接变更边界发布。管理页、`search_tools` 和 `invoke_extension_tool` 使用同一来源，执行仍读原冻结目录。新连接只对允许采用新目录的执行生效。沿用注册时分配的 Server ID，修改显示名不改变身份，同名冲突显式报错。配套 Skill 经[原来源](../../../docs/architecture/agent-skills.md)按需读取，说明如何查找真实工具，不硬编码 Server ID。若声明工具关联，按[原核对规则](../../../app/services/infrastructure/mcp/tool_definitions.py)验证来源、版本、摘要、服务和 schema，不能把来源端同名 Skill 当作远端授权。
4. 现有 `McpCatalogOwner.start` 遇到未分类的连接异常会撤销整个目录。恢复已提交的桌面绑定时，沿原连接状态与目标服务的结构化结果区分目标离线、插件关闭、驱动不可用及无交互桌面。仅将对应 Server 标为不可用并给出原因，保留绑定和其他就绪服务。沿原连接恢复或显式刷新重新核验并完整发布，不另起轮询。配置错误、协议错误和未知异常不归入该分支，首次注册或替换也不能跳过候选验证。

开发目录和发行 ZIP 复用包内装配，接入[开发准备](../../../scripts/launch/development/bundled-plugins.mjs)与[发行归档](../../../packaging/runtime/bundled-plugins.mjs)。现有[归档器](../../../scripts/plugins/artifact-directory.mjs)固定普通文件权限，安装只复制字节。在原 `PluginPackageManifest` 增加可选的包根相对程序路径清单 `executables`，参与制品身份。复用路径、目标和文件校验，在安装暂存区为所列普通文件补足目标所需最小执行权限，再原子发布。无声明的既有包保持原序列化和摘要。仅对原生程序生效，不能借此新增安装钩子或任意入口。

### 目标与授权

默认由可信执行上下文解析运行 Thread 的主机。客户端、活动工作区、用户数据源及 SSH 入口均不替代执行主机。仅有 SSH 后端且不能证明有同机服务时报告不可用，不取第一个远端工具代替。显式跨端先选择目标 Gateway 对应的已授权服务，再使用该服务的精确工具。没有绑定时沿原登记入口办理，禁止把目标地址塞入 Cua 参数。

- **来源与目的地**。注册请求的 `target` 始终是使用服务的工作区。`service.gateway_id` 指向被操作电脑，Gateway 级服务的 `service.workspace_id` 缺省。现有注册校验只接受同 Gateway，代理还会用目标 Gateway 查找来源工作区。仅对已登记且允许跨端的 Gateway 服务，改由来源核实工作区，目标按原生插件实例、确切版本、包摘要和服务登记验收。不伪造目标工作区，不放开工作区实例及 stdio 的本地约束。
- **路由与传输**。依赖公共入口登记服务发现与受管调用，统一核验原请求、连接租约、授权、期限及结果披露。MCP 握手、流式响应、通知与取消仍由[原会话传输](../../../app/services/infrastructure/mcp/session_runtime.py)经 Gateway 的 Streamable HTTP 交付，不转成第二次普通 RPC。显式连接选择属于本次路由，随逻辑连接固定，不写入稳定服务引用。恢复时无法确认原选路或存在歧义则停止，不改投。正向和中继仍按[原合同](../../../docs/architecture/cross-end-routing.md)。
- **反向桌面**。A 拨号到 B 后，B 的选路目录只展示已协商桌面流的原通道。用户选定 A 才按原反向许可查询绑定，固定连接、通道代际、登记和实例。B 的 Gateway 核实原工作区执行来源，沿已有 WebSocket 转发桌面 MCP 的握手、通知、请求和取消。A 只将请求交回本机桌面服务代理，逐块核验许可并等待读取确认。通道更换或许可撤销时终止该流，未确认的操作沿原连接结算。
- **逐次交接**。复用 `McpResourceUse` 中的 Session、Thread、模型调用及操作身份。由 `reserve_model_call` 在继承原执行资格时保留其 `execution_id`，兑现操作时连同可信来源和原请求关联交付。缺少执行归属则拒绝桌面调用，不根据 Thread 当前活动反查。现有 `call_tool` 仅传业务参数，改用 SDK 的逐请求元数据，不能依赖共享 HTTP 头或接收任务的隐式上下文。服务代理只接受原工作区执行入口及经认证的联邦交接，核验服务、当前实例、来源与本次调用匹配后再交插件。普通页面直调、自报元数据或原生控制令牌本身均不能证明 Thread 归属。清除宿主私有信息后才交给驱动。握手和列目录仅用连接身份，不虚构 Thread。
- **协议**。公开字段和版本化调用上下文分别沿[插件协议](../../../proto/backyard/gateway/v2/service_plugin.proto)及[工作区协议](../../../proto/backyard/workspace/v2/public.proto)维护。复用已有服务引用，按真实缺口补字段并同步生成与运行时校验。共享编解码与受管请求验证使用公开 SDK，插件不导入宿主源码，私有 Cua 参数和平台逻辑不进入 SDK。

### 用户控制前台输入

Gateway 级电脑操作插件在 `plugin.jsonc` 的 `contributes.configuration.properties` 声明一个布尔参数 `allow_foreground_control`，默认值为 `false`。设置页与插件详情共用[插件参数编辑入口](../../../src/clients/workbench/src/settings/AGENTS.md)，展示目标 Gateway、开关「允许控制系统鼠标及前台窗口」和说明「允许 Agent 移动系统鼠标、切换前台窗口及使用全局键盘输入，可能干扰你正在进行的操作。」关闭插件时查看设置不拉起进程。

参数由被操作电脑的 Gateway 按现有插件配置来源、预检、版本校验和应用回执管理，所有工作区与 Thread 共用。不写入核心配置、客户端偏好或工作区模板。只有用户明确开启才可放宽限制。该字段不向 Agent 声明写权限，沿原设置写入边界拒绝 Agent 自行开启或代替用户确认。工具参数、Skill、插件启用、配置分享及反向许可均不构成开启决定。

| 目标当前生效值 | 允许的桌面操作 |
| --- | --- |
| 缺省或关闭 | 允许截图、读取控件、显示 Agent 光标和上游能保证不占用系统指针、全局键盘及前台焦点的定向后台操作，包括独立虚拟指针 |
| 用户开启且应用成功 | 额外允许明确请求系统指针、全局键盘或前台动作。普通请求仍走后台，后台失败不自动升级。插件、工具、系统和上游审批仍须满足 |

在目标插件向驱动交付前按现行配置核验实际动作。优先用上游严格后台模式与能力限制。仅检查 `delivery_mode` 会漏掉桌面级移动，例如 `scope:"desktop"` 的 `click` 即使 `button:"none"` 也会移动用户指针。窗口置前、全局按键、拖拽、临时借用焦点等按实际副作用判定。无法保证后台执行时拒绝该动作并说明原因，不通过其他工具重试。单步和批量共用这一限制。

沿现有插件参数变更流程，首版复用原实例停止、核实退出和新实例启动，不增加专用热加载通道。设置预检展示影响目标与中断范围。目标接受关闭时先撤销原实例新准入，等待中的调用交付前复核。已交付的动作沿原取消和回执机制结算。若停止失败，不启动第二实例或继续向旧实例转发，界面显示未完成。只有启用期望、参数修订和实际就绪实例一致才放行前台输入。过期确认或配置冲突不能写入；查看、分享、导入模板及普通插件升级不授予新权限。

### 最小插件与上游分工

- 构建时按目标固定官方 CLI 精简制品、辅助程序、许可和 Skill 的版本与摘要。使用现有插件 SDK、官方 MCP 库和项目进程托管的 [spawn_owned_process](../../../packages/process-runtime/bindings/python/backyard_process_runtime.py)，不导入兄弟插件或复刻其桥接器，不增加新的运行时类型。安装与启动不调用上游安装器，不补装依赖。
- [Gateway 运行时](../../../app/gateway/runtime/service_plugins/AGENTS.md)持有插件进程。已运行插件在原 MCP 服务准备边界按需托管一个 `cua-driver serve`，每代使用独立私有端点。[官方 MCP 代理](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/libs/cua-driver/rust/crates/cua-driver/src/main.rs#L781)显式指定同一端点，按实际公布的工具集接入，不假定具有裸命令的紧凑工具集。驱动死亡时撤销对应服务资格并关闭相关连接，经原生命周期恢复后必须取得新代。工作区断开只释放自己的使用，不能停止兄弟工作区或用户独立进程。
- 上游 0.86.0 的[默认流代理](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/libs/cua-driver/rust/crates/cua-driver/src/proxy/stream.rs#L216)可能把驱动断开返回为通用 `-32603` 并在后续请求重连，原 MCP 适配会把该错误视为已确认。首选在受管服务和代理同时开启 [CUA_DRIVER_MCP_ENVELOPES=1](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/libs/cua-driver/rust/crates/cua-driver/src/mcp_envelope.rs#L388)，核验握手能力，沿普通 MCP 列目录和调用，利用断开即结束的传输保留结果未知。此开关仅用于插件内部，不暴露扩展命令。固定制品须通过断开实测，不能区分时不发布写操作，不按错误文案或通用错误码猜测。
- 以 [LifetimeScope](../../../sdk/python/src/backyard_plugin_sdk/lifecycle.py) 和原进程监督机制托管驱动、代理、等待和清理。只给子进程交付必要的交互环境及上游禁用遥测与更新检查的开关，不传插件控制令牌、私有参数或联邦凭据。桌面环境由宿主提供，禁止探测邻居用户、猜测显示编号或回退到默认桌面。平台差异局限在装配和启动边界。
- 每个工作区对每个 Server 保留一条[受监督逻辑连接](../../specs/mcp-connection-supervision/spec.md)。插件内用已验证的来源、工作区、Session、Thread、执行与目标代次隔离上游会话。同一执行的多次模型调用复用上下文，不能让同名标签、Fork 或重连继承旧控制权。现有执行资格的 `LifetimeScope` 回调只释放本地引用，须在同一边界补齐向原实例释放该执行上下文的交接。插件按精确归属关闭代理，迟到释放不影响新执行。异常断开按连接关闭和有限空闲期回收，不轮询桌面。
- 发布桌面所需工具子集。上游能保证每一步、末尾观察及前台行为符合原策略时才发布批量入口，禁止环境或 `foreground_fallback` 自动切到前台。上游限制不足时保留允许的单步入口，不在本地再解释执行批次。随包说明只保留适用的操作指导，不指导模型直接启动 CLI、升级或改权限。

### 协调与故障

官方 0.86.0 在超过隐式会话声明的空闲期限后仍可能接受原控件点击。插件在取得窗口观察时，向同一上游代理读取一次 `get_session`，以请求发出时的单调时钟和响应的 `expires_in_seconds` 限定该观察的最长使用时间。没有有效期限、会话未激活或等待审批时超过该期限均拒绝使用旧控件。交付输入前不探测续期，不替换已批准的目标。再次观察才能取得新的期限与控件引用。

[上游输入仲裁](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/libs/cua-driver/rust/crates/cua-driver-core/src/tool.rs#L126)约束单次动作。[会话说明](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/libs/cua-driver/rust/Skills/cua-driver/RUNTIME.md)明确焦点与单实例应用仍然共享。使用上游控件标识和观察版本，版本只能反映已经观察到的变化。

[原执行资格](../../../app/services/infrastructure/mcp/execution_handles.py)约束封存调用、截止时间和操作占用。连接、授权或设置失效时先停止新准入，交付结果前复核披露资格。不能证明只读的动作按写入处理。插件不得自行重试或创建第二份执行账本。

| 证据 | 处理 |
| --- | --- |
| 可靠证据表明未交付，或驱动明确拒绝 | 交回原拒绝与阶段。保留输入忙、观察过期、无法后台操作等原因 |
| 已收到驱动的业务结果，包括明确的部分失败 | 保留已完成步骤、失败位置、原工具调用 ID 和媒体。按已确认结果结算，不补做剩余步骤 |
| 交给驱动后响应丢失，或取消时无法证明效果 | 插件沿原 MCP 的请求超时／连接丢失语义传递，不包装成普通 `isError`。复用 [McpInvocationReceipt](../../../app/schemas/internal_v2/mcp.py) 与原待核实租约。不能因取消已送达、代理返回 HTTP 200 或后来观察到界面变化就结清。明确的普通协议错误仍按原合同确认，不按错误文案猜测 |

截图和控件文本沿标准 MCP 内容块进入原结果、Activity、历史及模型能力选择。Activity 仅展示原合同允许的摘要与进度，日志不复制输入、截图或控件正文。无视觉模型仍可读取文本，插件不留第二份长期截图。对[受保护的浏览器填充](../../../app/gateway/routes/website_fill.py)，沿原隔离入口确认桌面观察不能旁读。无法保证隔离时拒绝进入填充，不将受保护内容交给驱动或模型。虽然持久浏览器使用独立显示，RFB 仍可能在桌面显示登录页。Gateway 用电脑操作插件的原进程槽锁串行处理该插件启停与网站填充的隔离和交付。进程未退出时拒绝交付。启用前向本机各运行浏览器查询是否仍有独占登录，仅接收布尔结论，由浏览器保持隔离至原 Context 关闭；不能核实时拒绝启动。

### 验收边界

首版默认由 Linux 测试装具创建独立 Xvfb、会话总线、AT-SPI 和窗口管理器，参考[上游 Linux CI](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/.github/workflows/e2e-rust-linux.yml)。使用隔离 Home、工作区、端口和可核验状态的真实 GUI 应用。将图形环境仅交给对应测试进程树，不借用宿主真实桌面。跨端用两个可区分的显示环境，核对两侧应用状态。依赖缺失明确报告阻塞，模拟驱动不算 GUI 验收。

Xvfb 同样默认关闭前台控制。用一个保持焦点的窗口代表用户，另一个窗口接收后台操作。复用现有测试工具持续记录核心指针、前台焦点和按键事件，区分独立指针与用户指针，覆盖动作结束后位置已恢复的情况。经用户设置入口明确开启后，在同一显示环境验证真实输入正例，再关闭并重试。

目录暖读沿用[完整交互预算](../../specs/interactive-latency-budgets/spec.md)，从发起至完整响应计入排队、鉴权、内部请求、校验、重试及序列化。插件安装服务在安装或制品变化时核验，目录按绑定和连接代次失效，普通暖读不重新散列制品、启动驱动或抓屏。驱动冷启动和真实动作耗时单列。

### 最终验收用真实 WebRTC 通话操作桌面

基础桌面用例通过后，沿[公共测试录放入口](../unify-test-upstream-replay/design.md)为该场景显式选择 `--upstream=record`。此一次真实运行同时完成现场验收与录制。复用[语音工作台验收](../../../docs/architecture/testing-and-verification.md#语音工作台验收)和 [live_voice_upstream](../../../tests/support/voice_live_upstream.py) 从仓库根 `.env` 读取真实 `OPENAI_API_KEY` 和代理变量，仅临时注入隔离 Home。由原 Workspace 凭据入口解析。仅在测试工作区选择可用的 GPT-Live 和支持工具调用的真实 OpenAI 对话模型，沿既有代理验证服务端 HTTPS、WSS 出口与本机回环。只拨一次验收通话，不纳入暖读采样或自动重拨。缺凭据、模型权限、代理或媒体依赖时报告阻塞。

1. 复用[现有真实语音用例](../../../tests/e2e/clients/web/test_live_voice.py)的 Chromium 虚拟麦克风和播放核对，去掉本用例的编程模型回放。通过工作台原通话按钮建立真实 WebRTC，用短句要求在指定测试窗口输入指定文本、点击提交并读回结果。仅使用隔离显示器上的合成测试数据。
2. 按[通话委派](../add-composer-voice/specs/thread-voice-session/spec.md)由 [Workspace](../../../app/services/orchestration/voice_delegation.py) 消费真实 `session.delegation.created`，经 `start_or_steer_turn` 交给拨号时的 Thread。沿原 Agent、显式配置的审批策略和 MCP 工具执行。语音服务不能直接调用驱动、批准工具或开启前台控制。只开放任务所需工具，禁止以文件、Shell、浏览器自动化或测试接口代替桌面操作。
3. 测试应用仅在收到正确输入并提交后生成随机短语，只在结果窗口显示。短语不预填入语音、提示词或工具参数。用测试侧独立观测核实实际提交一次、Cua 再观察取得短语、原 Thread 的公开结果与同一通话播放轨道离线识别均匹配。分别核对委派、operation、执行和工具调用的关联，不能只凭建连成功、字幕或提交播报的回执通过。
4. 挂断后核实媒体轨道与服务端附接释放，成功和失败均清理临时凭据及音频。长期密钥不进客户端、插件和驱动。语音证据只保留脱敏关联、阶段、耗时及核验结论，不记录密钥、SDP、原音或未提交转写。可复用资产由公共装具完成校验和发布，插件不持有测试缓存。

### 同一用例的日常回归

真实录制后在无凭据的新进程重跑同一场景。本次测试先独立确定任务、目标和允许的工具，核实为装具实际创建的隔离 Gateway、Xvfb 和应用。缓存不能选择显示器或远端连接。仅在任务与装具定义匹配后复用随机种子，保留真实工作台业务流程、Thread、MCP、驱动和应用。按原协议回放合成语音委派与模型响应，复核本次应用提交、观察、公开结果及发送给语音服务的内容。只有现场测试才核验真实媒体协商和实际播报。

[上游控件令牌](https://github.com/trycua/cua/blob/cua-driver-rs-v0.86.0/libs/cua-driver/rust/Skills/cua-driver/WORKFLOW.md#L58)绑定观察会话、窗口和具体快照，行号不能跨读取沿用。测试装具沿当前执行的真实观察核对应用实例、窗口范围、控件角色、状态、位置及相关画面。在对应控件唯一且仍有效时，将录制中工具参数的动态引用绑定到当次观察返回的完整引用。不拼接新快照号和旧行号，不把同名窗口、相同像素或树差异为空作为充分依据。无法证明对应关系的动作在录制验收中明确报告为不可回放。

引用替换只在[测试回放入口](../unify-test-upstream-replay/specs/model-stream-chunk-mock-service/spec.md)交付模型响应前进行，保留原始录制。后续封存、展示、审批和驱动使用同一份当次参数。显式启用审批后的等待、重新观察或实例更替后沿原资格和上游令牌有效性核验，禁止在审批后换目标。用测试窗口的独立观测检查位置、焦点与实际输入，避免为校验再发一次会改变快照的驱动读取。失效时停止，不能沿旧坐标操作、注入历史工具结果或自动访问付费上游。缺失录制时明确报告，显式重录才可更新缓存。

## Risks / Trade-offs

- 不同 Thread 的动作仍可交错。验收检查操作归属、上游拒绝与实际副作用，不承诺多步原子性。若上游存在缺口，先复现并核对可用版本，避免叠加第二套调度。
- Xvfb 仅覆盖 Linux X11 虚拟桌面。Windows 交互会话、原生控件与焦点行为暂未验证，不作为首版通过条件。Wayland、其他平台及物理桌面也不由该结果推断。
