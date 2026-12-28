## 1. 先验证上游与安装路径

- [x] 1.1 用受保护的 Linux Xvfb 装具验证候选官方 CLI 的私有共享服务、两个独立 MCP 会话、版本协商、实际工具清单和调用结果。核验上游无自动重连传输与普通工具调用共存。实测窗口后台输入、控件与截图。无法可靠限制的动作和批量入口不发布，缺失必验输入或无法辨别回执丢失时报告阻塞。
  - `out/tests/temp/2026/12/26/cua_probe/artifacts/{structured.log,0f3566f0/}` 记录 0.86.0 两个 MCP 会话协商 2025-06-18、envelopes v1、后台提交及读回。服务退出后两个代理均退出。`cua_runtime/artifacts/pack1.log` 记录发行装配后仅开放 5 个单步工具，点击生效后断开返回 -32000，插件退出码 3。
- [x] 1.2 在原包清单声明 `executables`，同步插件协议、校验和安装暂存流程。覆盖普通归档权限、恶意路径、链接、失败不发布、无声明包摘要不变，以及同一制品开发目录与 ZIP 两条路径的直接启动。
  - `run-2ec32feb92b6` 通过 139 项插件单测和 3 项集成，含目录及 ZIP 安装、直接启动、换版和重启。`service_plugin.proto` 相对 `5caafe2f8` 的 Buf 校验通过。
- [x] 1.3 按现有包内装配入口锁定官方制品、SDK、依赖、目标、摘要、辅助程序、许可及 Skill。核对开发目录和默认内置 ZIP 的接线，脱离源码树离线安装，在 PATH 无用户预装 Cua 的环境核实实际启动的是 Home 安装目录内的程序，核对版本与摘要，验证内置不隐式启用。
  - `run-7854da7394ef` 两项通过。Linux x64 隔离 Home 内实启 0.86.0，目录与 ZIP 的版本及摘要一致，默认未启用。另核对其余五个目标的官方归档，未在这些目标实启。

## 2. Gateway 插件与用户设置

- [x] 2.1 沿原插件运行时、公开 SDK、进程监督和 LifetimeScope 装配共享驱动。核对并发初始化、关闭、异常退出、切版及私有端点失效。验证隔离图形环境，子进程不得继承控制令牌、私有参数及其他服务凭据。
  - 矩阵 `run-b360181f35cb` 通过真实插件装配、启闭换代、旧进程退出与私有套接字释放。包内测试验证环境白名单，真实驱动未继承 BACKYARD_*。共享工作区并发见 4.4。`plugin5.log` 核实两个并发准备只创建一个驱动、只取一次目录。`run-89cd33cd450c` 实测只强杀 serve 后插件退出、套接字释放、原连接资格撤回；另一 HTTP MCP 保持就绪。修复受管桌面断开错误影响整个目录的问题。快照见 `cua_verify_sections/artifacts/hard3-result/`。
- [x] 2.2 用官方开关关闭受管进程对外遥测与更新检查。在非 CI 默认条件下核实启动、调用和退出时的联网尝试，排除 CI 自动关闭与断网造成的假通过。
  - `out/tests/temp/2026/12/26/cua_runtime/artifacts/net2.{trace,log,status}` 记录非 CI、允许联网的隔离 Xvfb 实测。用 strace 跟踪进程树的 socket、connect 和 execve，开启官方禁用开关后只连接回环，进程退出码 0。故障注入阶段有会话关闭失败，进程回收按 2.1 单验。
- [x] 2.3 在 Gateway 插件清单贡献 `allow_foreground_control`，默认关闭。复用参数预检、提交、实例替换与回执。验证两个设置窗口、冲突、停止失败、用户启闭和重启保持，核实 Agent 及模板不能自行开启。
  - `run-2a84b106af08` 通过 Gateway 配置预检、开启、关闭和旧修订提交 409，复核两次实际进程参数、旧实例退出及旧私有套接字释放。`run-6ea480648ee6` 另核实 Gateway 重启后新进程保持用户开启值，随后关闭成功。`stop2.log` 中用真实插件清单、原 Gateway 运行时和进程替身模拟提交关闭后旧进程停止失败，旧端点失效，无并启、无自动重发，显式恢复仍按关闭值运行。核对 Agent 可写字段、工作台设置、工作区默认绑定、分享模板均不能授予该许可。`assist1.log` 另核对既有 Agent 设置工具授权。
  - `integration-gateway-cua-settings` 矩阵 `run-bf115d0a9baf` 两项通过。两个独立 Chromium 上下文分别打开同一个 Gateway 的真实插件参数。旧窗口先预检开启，另一个窗口依次提交开启、关闭，旧窗口再确认返回 409，显示 CAS 基线已改变、请重新读取，运行进程实际参数仍为关闭。见 `settings-conflict.json` 与 `stale-setting.png`。
- [x] 2.4 交付动作前落实目标当前生效值和上游严格后台模式。覆盖无按键桌面移动、临时焦点、全局键盘、拖拽、批量动作与回退请求，区分关闭前已交付和尚未交付的动作。
  - `cua_verify_sections/artifacts/plugin4.log` 四项通过，含拒绝全局移动、按键、拖拽、强制前台、坐标、桌面和批量回退，断言上游零调用。真实后台输入监测见 4.3。`plugin6.log` 六项通过，含拒绝临时置前和单动作回退。在关闭屏障两侧验证已交付调用正常收尾、后续调用拒绝、上游只收到一次。

## 3. 工作区 MCP 与跨端接入

- [x] 3.1 先走本机服务选择、原注册预览与提交、连接和完整目录发布。验证临时与持久登记、不同工作区、断开、修改显示名、版本切换、Skill 覆盖和工具策略。重启时验证持久绑定的桌面不可用不阻塞普通会话和其他 Server，恢复须重新核验，区分配置和协议错误。不得启动第二目录、绕过冻结调用或在普通工具搜索时探测网络。
  - `test_cua_driver_runtime/run-2a84b106af08` 通过本机发行 ZIP 启用、工作台持久登记、临时登记、五项工具发布和真实 Thread 读取随机窗口标题。手写模型回放的后续请求保留原调用 ID。已修复发行版本号中的加号在查询串中被解析为空格而导致握手 422。
  - `run-371e93d66f67` 通过已保存桌面绑定与独立 HTTP MCP 并存、撤掉 DISPLAY 后冷启及恢复后再次冷启。修复 SDK 日志控制入口缺失导致的 Gateway 启动 404 和桌面握手 503 阻断整个工作区的问题。无桌面时保留明确原因、无工具准入，可创建普通会话，另一服务就绪。恢复后五项工具定义一致、连接身份更换。证据另存于 `cua_verify_sections/artifacts/cold4-result/`。
  - `run-be20d93f6379` 验证桌面改名后原登记身份和工具保持不变，详见 3.4。`run-e01f5f606cae` 另以两个工作区共享一个 Gateway 级 stdio 插件，核对独立会话、原 Skill 来源、工具历史与单侧断开后另一侧继续可用。证据见 `workspace-plugins1.log`。`ssh-unit2.log` 覆盖 Skill 同名遮蔽、来源和 schema 不匹配的拒绝。
  - `run-bf115d0a9baf` 由正式打包入口将桌面插件从 0.1.0 切至测试版本 0.1.0-test.2，均使用同一锁定的上游 0.86.0。旧进程与连接失效，未自行拉起新驱动，显式绑定新版后工具定义不变且前台控制仍关闭。切换前后真实 Thread 的精确工具搜索均对点击返回禁用、对输入返回模型隐藏，不泄露 schema，窗口列表仍可发现。见 `versions.json`。
- [x] 3.2 从原执行资格和调用占用交接可信归属，沿原协议与 SDK 绑定单次请求、取消和精确释放。测试同连接并发逆序、伪造归属、直调、Fork、执行切换、上游到期及迟到释放，外部 MCP 无宿主私有字段。
  - `run-4f0983bc250c` 复现 0.86.0 等待 305 秒后仍接受旧点击。修复后仅在取得窗口观察时读取同一代理的隐式会话剩余期限，过期时不探测续期。`run-f1f445d27082` 核验原审批参数，等待 305.1 秒后接受审批，原 Job 明确报告控件观察过期，GTK 零提交，焦点和 XInput 未变。见 `cua_verify_sections/artifacts/expiry.json`。`expiryunit2.log` 41 项通过，含按非默认的 17 秒上游期限在边界拒绝和缺失期限拒绝。
  - `unit-cross2.log` 记录 180 项 MCP 和插件单测通过（未包含 test_catalog_activation.py）。覆盖并发逆序、跨 Thread/执行拒绝、原归属精确释放、上游不携带宿主元数据。交叉提交另一执行的控件令牌被拒绝。`mcp-after-loss.log` 的 227 项通过，含 API 回归。原有工作区受 owner 标记保护，只将 TestRunContext 输出隔离至本次临时工作区，`activation_isolated.log` 24 项通过，`managed_isolated.log` 两项通过。真实 HTTP 两段经 Gateway 交付、并发逆序、取消、原资格十秒到期自动释放、迟到关闭不重发，均未改变原用户目录。
  - `stop2.log` 的内存 MCP 用例接收上游另一窗口返回的失效快照列表，旧快照点击未送出，重复迟到释放后同连接的另一执行继续成功。
  - `run-94add4908003` 经真实 Thread 观察 GTK 窗口后，调用公开的 fork-source-point 与 fork-context 完整复制上下文。子 Thread 与原 Thread 下一次执行的模型请求均含原令牌。两个真实点击调用均按“控件不属于本次执行的最新观察”拒绝，GTK 零提交。见 `cua_verify_sections/artifacts/fork.json`。
- [x] 3.3 复用原工具结果、消息流、历史及模型能力选择。对比已确认失败、部分执行、驱动失联和取消，核对原调用 ID、Activity、占用账本及重启后不重放。验证受保护的浏览器填充不会被另一 Thread 旁读。
  - `run-386be992c093` 在真实 GTK 输入框限制为两个字符。正式 Thread 经插件设置完整随机文本后，原 `input` 调用向模型返回 `Read back 'Cu'` 与 `effect: suspected_noop`，和下一次观察、GTK 唯一一条写入相符。原连接无未结算占用，重启后无补写或提交，焦点与 XInput 无变化。见 `cua_verify_sections/artifacts/partial.json`。驱动的实际回执与下述合成的部分失败回执分别验证。
  - `invocation-real.log` 10 项通过，覆盖 HTTP、stdio、同连接精确取消、受理失败、断线结果未知、期限、原调用占用与 Activity。MCP 单测覆盖冷启动不重新发放未知操作。`partial1.log` 7 项插件测试通过。通过内存 MCP 装具传入带已写入字符数的部分失败，保留上游错误、结构化结果和 effect，只执行一次后台输入。
  - `run-94add4908003` 在 GTK 实际收到点击后分别终止 serve、终止 mcp、切断目标 Gateway 的点击回执传输。三例均在来源 Gateway 和 Backend 重启前后核对提交一次，原调用返回不可重试的 `mcp_outcome_unknown`。同一连接的原 lease 与 operation 保持 `reconcile_required`。原绑定要求重选，无工具准入，目标未收到额外派发。见 `cua_verify_sections/artifacts/unknown-{serve,mcp,transport}.json`。
  - `run-7935fb47d83a` 发现点击后驱动退出时，执行结束的释放请求也可能在途断开。原连接已确认关闭时保留诊断和未知结果，其余释放错误仍抛出。`shutdown2.log` 中 4 项真实 SDK 单测通过，含释放等待中关闭和已缓冲协议错误。
  - 网站账号确认和桌面启动共用原插件槽锁。原进程未退出拒绝填充；原浏览器独占登录期间拒绝启动桌面插件。`guardfull2.log` 60 项通过，含两方向并发与停止失败。`fill-real.log`、`run-9f8bf719e180` 以独立 NSS、Secret Service、Xtigervnc、Chromium 和随机测试账号核验隔离状态、旁读拒绝与关闭释放。同场实测 `run-ffad4be570ed`、`native4.{source,log,status}` 用测试槽接入此 Chromium 的真实 Browser HTTP 与临时令牌，在三个阶段分别创建 GatewayPluginRuntime 并安装同一 ZIP。独占前后真实桌面插件进程 1102265、1105237 均就绪、拒绝交付账号，关闭后可再次交付。独占中启用被拒绝且无桌面进程。测试槽代替 Browser 插件进程装配，未走完整工作台。
- [x] 3.4 公共跨端入口可用后，沿原注册、会话传输和插件服务代理区分来源工作区、目标 Gateway 和本次连接。覆盖预览／提交／重连一致性、目标无来源工作区或同 ID 冲突、仅 SSH 后端、多连接、撤权、同名工具和旧代失效。回归工作区实例、外部 HTTP 与 stdio 的既有边界。
  - 双 Gateway 实测 `run-5c786cc6d0c3` 通过。仅配对命令和 SSH 隧道使用本机回环。目标没有工作区；同一目标两条登记中明确选第二条，缺选路和错登记均被拒绝。真实 Thread 在目标输入、点击一次并读回随机回执与 PNG。断开后原路重连更换连接身份，删除第二条后旧路失败且工具清空，明确再选第一条才恢复。证据另存于 `cua_verify_sections/artifacts/cross3-result/`。工作台选路 `run-0efce857058b` 同流程通过，复核预览与提交的路由完全一致。明暗主题警告均为零，1440 和 710 宽度已目检，91 项 Workbench 测试、构建及实际类型检查通过。
  - `run-91bfbc478df7` 与 `run-94add4908003` 用真实回环 sshd 和仅供测试的本地转发连接独立 Backend，经现有外接 Backend 配置启动，入口 Gateway 已启用桌面插件。SSH 认证通过，远端无 Gateway，旧注册接口返回 410。修复外接 Backend 缺少托管 Gateway 身份时因 KeyError 无法启动的问题。持久桌面绑定保留不可用原因，连接为空、无可用工具、入口驱动未启动，工作区健康且可创建普通会话。证据见 `cua_verify_sections/artifacts/ssh-only.json` 和 `ssh-unit2.log` 的 229 项回归。
  - 真实 localhost SSH 三节点探针 `cua_verify_sections/artifacts/reverse-857b3959/artifacts/report.json` 复现旧入口阻塞。新增原通道的反向桌面流后，`reverse-76d5e398/artifacts/report.json` 记录 B 到 A 的正向管理登记数仍为零，反向授权后的 MCP 注册预览 200，撤销后拒绝 409。发现与预览均未启动驱动。
  - `run-9bbe2e69b317`、`run-c0aa2928d196` 实测 A 单向拨号至 B，B 在 Chromium 工作台选择 A，预览和提交同一绑定，错通道、错登记与错实例均拒绝。Thread 经原 MCP 在 A 提交一次并读回 PNG 和 GTK 回执。后续在 A 产生 PNG 后由原反向许可入口撤权，待写流取消，模型只得到不可重试的未知回执，后续点击因原连接失效被拒绝，A 零新增派发，B 无驱动。两端的独立工作区 UUID 相同且均健康，A 的本地 MCP 目录仍为空。明暗主题 1440 和 710 宽度已目检，对比度检查无警告。`revunit2.log` 记录联邦、MCP、插件与 API 单测 733 项通过。`rev-guard3.log` 记录 Gateway 凭据、服务代理、控制面与请求 ID 58 项通过。完整构建与实际类型检查见 `rev-build3.log`、`rev-type4.log`。
  - `run-be20d93f6379` 双 Gateway 同时启用同版桌面插件。通过原注册预检、提交修改显示名，原 Server ID、注册身份及工具定义不变。目标在点击模型回复就绪时重启，原调用 `submit` 以原连接失效拒绝，两个 Gateway 的新旧目标均未提交。明确重新选择新实例后，连接换代，工具目录一致，新 Thread 只提交一次并读回回执。见 `cua_verify_sections/artifacts/replaced.json`。
  - `run-e01f5f606cae` 通过原 Workspace 级 stdio 插件显式重启、旧实例路由拒绝、同名同定义重新连接及冷启动零重放。外部 HTTP 与 stdio 精确取消和结果未知另见 3.3 的 `invocation-real.log`。
- [x] 3.5 对本次公开协议改动沿仓库入口执行生成一致性、Buf 格式、依赖及有基线的 breaking 检查，验收独立 SDK 制品及实际消费者。核对新增接线只补原入口缺口，无自建授权、调度、连接重试、截图存储或操作账本。
  - `cua_live_resume/artifacts/{sdkbuild,cross}.log` 记录原构建入口生成的 Python wheel 和 Node tgz（均为 0.0.61）。两端从独立包公开入口完成 13 组双向 protobuf 字节与 JSON 字段核验，含 12 字段调用身份、可执行文件、反向发现和绑定、登记及连接的嵌套路由与缺省字段。实际桌面插件使用 Python SDK，工作台消费原 MCP 和 Gateway 接口。核对原工具策略、执行释放、插件监督和工具结果回传，未增加授权、调度、重试、截图存储或操作账本。本项只结算桌面协议范围，全仓 breaking 仍失败。
  - 根目录重验见 `out/tests/temp/2026/12/27/open-spec-check/artifacts/`。相对 `5caafe2f8` 的 Gateway v2 Buf breaking 退出 0（`gateway.log`）。全仓正式检查仍退出 1（`root.log`），仅报告 `optimize-agent-tool-continuation` 2.12 单列的四处 Workspace `content_hash` 退役，无桌面协议破坏，未改全仓规则。`all.log` 记录 OpenSpec 全 86 项通过。
  - `cua738` 通过真实 GTK、Gateway 和两个工作台路由的 2 个场景（`run-44a392e5e1a7`，254.72 秒）。使用隔离的 openbox/xinput，明暗主题文字检查均无告警，目检了两条路由在 710 和 1440 宽度的截图。`check744`、`fmt749`、`deps750`、`app766` 通过。`breaking751` 相对 1.0.23 仍报告原 5 处字段删除，未扩大豁免。现用基线的结论见本项首两条。
  - `out/tests/temp/2026/12/27/cua_breaking_recheck/artifacts/` 中 Buf 格式、依赖、lint、应用协议、子线程 6 项、MCP HTTP 36 项及 Web、Workbench 类型检查和构建通过。1.0.23 Insiders 对比 1.0.26 已有 `ChildThreadSummaryDTO.status` 删除，工作树另有四处 `content_hash` 删除。两次 breaking 均退出 100，保留规则和已退役字段编号。反向桌面请求现显式指定入口 Gateway。
  - `sdkoffline1.log` 中独立 Python SDK 与真实离线 MCP bridge 两项通过。`collect2.log` 对比原运行时测试文件与矩阵的五组入口，16 个用例逐项相同且无重复，每组保留 960000 毫秒与 4194304 KiB 上限。
  - `cua_verify_sections/artifacts/` 内 `protocol3`、`buf-format`、`buf-public`、`buf-dep`、`proto-cua` 通过。新增反向桌面协议后，`continuation-client-gaps/artifacts/protocol-212/` 的格式、构建、生成与应用一致性均通过。全仓 Buf breaking 对比 `5caafe2f8` 和 `f4ea4320f` 各报告四个 `content_hash` 删除，对比 `d35ea6a01` 另有 `ChildThreadSummaryDTO.status` 删除，均不属于桌面协议变动。
  - `gateway-sdk1.log` 通过 144 项 Gateway 与 Python SDK 单测、合同测试。`sdk-cua1.log` 从原 SDK 构建入口生成独立 wheel，并随真实桌面 ZIP 解包。在隔离解释器禁用产品导入和网络连接，导入包内 bridge、driver、SDK，验证全部 12 个 McpInvocation 字段的 protobuf 往返、调用、取消和释放身份。`protocol-current.log` 生成一致，`protocol-new2.log` 对比 `5caafe2f8` 仍报告前述 4 处删除。

## 4. Linux Xvfb 首版验收

矩阵将同一运行文件分成 `integration-gateway-cua-runtime`、`integration-gateway-cua-settings`、`integration-gateway-cua-federation`、`integration-gateway-cua-recovery` 和 `integration-gateway-cua-approval`。每组保留 960 秒与 4 GiB 保护。`collect1.log` 对照 pytest 整文件与各组选择，15 项均恰好出现一次。

- [x] 4.1 复用测试矩阵及进程外保护。两个隔离目标分别启动独立显示、窗口管理器、会话总线、AT-SPI、Home 及工作区。验证成功、失败、取消和超时后的进程退出及另一实例健康，依赖缺失时明确报告阻塞。
  - 4.5 所列双显示探针的两组各 12 个进程均退出，断开侧提交后返回结果未知，另一侧独立完成输入、提交和截图。`cua_verify_sections/artifacts/external.log` 与 `79db64bd/` 另记录三组隔离显示、总线、AT-SPI 及 Home。取消返回 -2、进程外超时返回 124，第三组仍完成一次提交与读回，三组各 13 个受观察进程全部退出。多显示故障验证使用真实插件和驱动，完整本机链路由下项矩阵覆盖。
- [x] 4.2 从工作台选择已安装插件并完成工作区接入。通过真实 Thread 读取窗口、输入唯一文本、点击和再观察。核实目标应用状态、实际提交次数、工具文本、历史预览及视觉与非视觉模型的实际请求内容。
  - `integration-gateway-cua-runtime` 矩阵 `run-2a84b106af08` 两项通过。Chromium 工作台选择发行包服务并持久登记，另一项通过 API 临时登记。真实 Thread 读取 GTK 表单、输入、点击一次并复读随机回执。视觉模型请求带 PNG，非视觉模型请求只带文本。重开工作台历史工具预览可见同一回执。模型响应为手写回放。截图和回执另存于 `cua_verify_sections/artifacts/run-2a84b106af08/`。
- [x] 4.3 经真实设置入口验证默认关闭、明确开启、再次关闭。全过程监测核心指针、焦点与按键，确认独立指针不被误判，后台不临时接管。以状态不同的两个 Gateway 验证反向调用服从目标设置。
  - `run-b360181f35cb` 通过真实工作台插件参数编辑、开启、关闭及旧修订冲突。`run-c0aa2928d196` 两项通过，反向场景中 B 明确开启前台控制，A 仍按默认关闭。后台 GTK 仅一次提交，回执 `Receipt-a1aae7361a6e`。独立 Thread 显式请求移动系统指针，A 拒绝并说明目标设置关闭。XInput 核心输入无事件，前台焦点和指针位置不变。随后再验证截图交付前撤权，见 3.4。
  - `run-2edbdffa907a` 通过真实非视觉 Thread 后台输入、提交、读回。独立前台 GTK 窗口未失焦、未收按键，XInput 核心指针经主动校准后无移动，前后位置相同。证据另存于 `cua_verify_sections/artifacts/background1-result/`。
- [x] 4.4 两工作区并发操作同一桌面，核实驱动进程和结果归属。分别在驱动与代理、代理与插件、跨端传输三处注入点击后回执丢失，核对每例点击一次、原操作待核实、代理未自动迁投。另测截图交付前撤权，核实不交付观察及新增输入零派发。
  - `cua_verify_sections/artifacts/siblings2.log` 两项通过，退出码 0。两工作区并发读取、输入、单击、读回不同 GTK 表单，回执不同，共用同一驱动 PID，另一项验证无桌面冷启与恢复。
  - `run-2c775634de7f` 三项通过，`loss2-result/` 按节点保存原连接、登记、实例、操作、Thread 与模型回执。真实 GTK 提交后分别强杀 serve、强杀 mcp、在目标 Gateway 收到点击确认后断开 HTTP。每例仅一次提交，原连接只有一个待核实占用，模型收到 `mcp_outcome_unknown` 且禁止重试。首轮跨端传输中断被 SDK 的 SSE 读取吞掉，已沿原受管桌面 session 失效入口结算。
  - `run-74b62cad5706` 一项通过。目标 Gateway 读到 PNG 后在写出前由原 FederationCredentialStore 撤掉该方向的入站凭据。目标未向来源送出 PNG，模型仅收到本次观察的不可重试未知回执。随后点击因原连接执行资格失效被拒绝，插件 HTTP 新增派发 0 次，GTK 无提交。见 `revoke1-result.json`。此处验证正向入站凭据，反向许可另见 3.4。
- [x] 4.5 记录命令、源码和制品身份、退出码、显示环境、截图和进程证据。普通目录首次读取单列，至少 20 次未筛选暖读计至完整正确响应，保留条数、响应字节、request_id、原始时长和 nearest-rank p50/p95/max。另列驱动冷启动与动作耗时，注明 Windows 实机、Wayland 和物理桌面未验证。
  - `out/tests/integration/gateway/test_cua_driver_package/runs/run-a2d4861713d2/nodes/*/artifacts/inventory.json` 两组各 20 次，首次及暖读 p50/p95/max 分别为 7.23、4.78/5.82/11.38 ms 和 11.39、6.59/19.92/19.94 ms。真实 Gateway 注册至冷启动及目录就绪 593 ms。
  - `out/tests/temp/2026/12/26/cua_verify_sections/artifacts/` 内 `dual.{source,log,status}`、`6f7de348/` 和 `4f2ea24f/` 保存独立 Xvfb、进程、点击后断开与另一端读回截图。插件 MCP 实测设置值 453 ms、点击 414 ms、再次观察 140 ms。Windows 实机、Wayland 和物理桌面未验证。

## 5. 最终验收用真实 WebRTC 语音控制 Thread 操作屏幕

正式实拨及两次无密钥回放的脱敏回执保存在 `out/tests/temp/2026/12/27/cua_live_resume/artifacts/` 各自的运行号目录中，原始录音、SDP 和临时凭据均不保留。下列历史失败仅记录其当时的结论。

- [x] 5.1 接入[公共录放入口](../unify-test-upstream-replay/design.md)，复用真实语音装具、隔离 Home 和 Xvfb。显式选择 `--upstream=record`，由装具从仓库根 `.env` 临时注入真实 `OPENAI_API_KEY` 和代理配置。核实 GPT-Live 通话、服务端附接、真实 Thread 工具模型及代理出口，不使用编程模型回放。
  - 前次实拨 `run-e0b919b8624d` 记录 HTTPS、WSS 各一次，语音请求 200，真实工具模型 gpt-6-luna 八次请求均为 200。按 22:50:15 UTC 回查进程树 connect，连接指定代理 3 次，其他非回环连接 0 次。该轮工具模型使用 backup-3，后续工具模型改为官方 OpenAI Chat Completions 的 gpt-4.1-mini，与语音共用隔离凭据；配置与模板验证见 `config1.log`。
  - 本次授权下，`run-cbf8be2a2463` 在选中 Thread 前退出，外发为零。复用工作台选中入口后，`run-7346bdc511cb` 只拨一次，语音 200、HTTPS/WSS 各一步，真实 gpt-4.1-mini 完成一次模型流。按 04:20:32.133 UTC 启动浏览器前回查，指定代理 3 个连接，其余非回环 0。证据见 `out/tests/temp/2026/12/27/cua_live_resume/artifacts/record2-audit.json` 和本轮 `live-result.json`、`voice-receipt.json`、`model-stream/receipt.json`。
- [x] 5.2 从 Chromium 工作台拨号，以麦克风短句委派输入、点击与读回。串联真实委派、原 Thread 接纳、MCP 调用和应用状态，断言正确提交一次，核对提交后生成的随机短语同时出现在 Cua 观察、公开回复和本次通话的实际播放中。
  - `run-e18e17b64450` 单次实拨 219.14 秒通过。真实 WebRTC 委派给原 Thread，7 次串行模型调用，经桌面 MCP 真实输入、提交一次、随后读取回执。完整模型末帧与同一委派的公开回传、原 Thread 历史最终正文逐字相符，Chromium 字幕和实际播放轨道均命中正确短语。只对桌面场景使用固定 134 个等概率词，不输入答案选词，不接受跨分段拼词或相互冲突的候选。见 `record10.log`、`live-result.json`、`desktop.json` 和 `voice-receipt.json`。
  - GTK 仅收到一条 `lemon silver window`，公开回复在同一通话中确认。由原消息流与已提交的工具结果交叉核对，同一执行只输入一次、点击一次，第三次 get_window_state 返回该短语，见 `voice2-result/{tool-events,committed}.json`。未取得本次通话播放音频的校验结果。
  - `run-7346bdc511cb` 的模型把 search_tools 当作扩展工具名，产品返回纯文本错误，桌面校验又将它误作文本块数组，后续三次尝试都在外发前被拒绝。本次零提交，未播报。已明确顶层发现和扩展调用示例，离线校验保留错误正文且不产生控件引用。未重拨。
  - 新一轮显式录制 `run-ff4c724f1e12` 中模型三次请求完成，列出真实窗口后，第一次读取缺少 pid，第二次纠正并取得 GTK 树。校验器遇到参数错误时错误地丢弃了之前确认的窗口身份，下一步在发出前被拒绝。本轮未输入或提交，也未发布。修复后只保留仍由 X11 核实的窗口，控件须以新观察取得。用本轮三个模型响应和真实工具文本离线核对，第三步恢复两个窗口参数，随后正确识别新令牌与版本。见 `check3-input.log` 和 `offline5.log`（33 项通过）。
  - `run-b4101d4acdc4` 在欢迎页激活前打开 Thread，外发 0。沿仓库冷启动用例等待欢迎页后，`run-249a6c288b2d` 完成 4 个模型请求，已列出窗口并读取 GTK。模型跳过工具发现，将 set_value 的 value 字段误写为 set_value，真实插件参数校验拒绝，未输入、未提交。已补充占位参数示例，按原 GTK 的 search_tools 结果核对，原帧触发 required 与 additionalProperties，示例替换本次实测参数后通过，见 `schema5.log`。
  - `run-db49aa432ba3` 离线模型经 GTK 完成输入、点击及读回，`schema6.log` 逐一核对了 6 步提示与当次声明、观察和实际参数。此项后续的设置检查因版本提示遮住 Quick Pick 选项超时，已改为核实当前聚焦项再按 Enter。`run-bdd60ebd0672` 复验完整 vision 场景通过，耗时 123.38 秒，含设置开启与关闭，六步参数复核见 `schema7.log`。
  - `run-ca25361d40b2` 只拨一次，5 次模型请求完成。GTK 仅收到一行 `lemon orange apple`。后台输入确认后，模型点击同一最新快照的 Submit，驱动已执行，但测试校验器未保留该快照的按钮引用，拒绝后续读回。已沿实际令牌及同一调用的确认回执修正，离线重验当次工具参数、结果配对和模型帧通过，见 `check6-input.log`、`unit6.log`（27 项）。本轮没有公开结果、实际播放或整组资产，未重拨。
  - `run-4c24ff1a1512` 在工具发现、列窗及读取 GTK 后，模型一次并发给出两个缺少 tool_name 和 arguments 的调用。两项均被真实参数校验拒绝，未发生输入或提交。第四次模型流录制被拒，随后校验器读取缺失字段导致请求在外发前失败，联合资产未发布，未重拨。修正后沿原调用 ID 和原错误一一核实，不重建缺失参数，见 `invalid7.log`。定向测试 37 项通过，六步示例继续与本次 vision 真实工具定义相符，见 `unit8.log`、`schema8.log`。
  - 隔离模型方案沿原 request_options.parameters 设置 parallel_tool_calls=false。真实工作区与 Gateway 离线核对 HTTP 请求中的布尔值、流式模式与工具集，见 `serial1.log`。后续授权的单次实拨 `run-ff1032973a78` 的 8 次模型请求均显式串行，完成输入与单次点击，离线复核同一 Thread 的两项动作和一次含短语的后续观察。Chromium 公开回复包含短语，播放轨道 markerHeard=true。模型末条回复共 37 字符，其中 12 字符的短语出现一次，不满足回执的全文相等条件，未取得对应确认。见 `evidence8.log`。
  - `run-8ddc9a260c5c` 一次真实通话完成 8 次模型调用、GTK 单次提交和随后读回，模型末帧恰为两个词，同一委派的语音全文确认通过。浏览器在匹配整行词界时超时，未进入播放核验。改用最终正文区域后，合成离线诊断 `run-d6cfb7512a6d` 同页复现旧断言为 false，正文匹配及原 Thread 历史对账通过。见 `evidence9.log`、`staged2.log`。独立 Chromium 本地 WebRTC 回环用 4 段全合成声音核实实际播放采集和 FFmpeg 离线识别，其中 2 段正确、2 段未识别，均未命中错词，见 `loopback.log`。保留原播放门槛，不能用其它轮次的播放结果替代本轮。
- [x] 5.3 核对挂断、失败后的设备、连接、进程及临时凭据清理和证据脱敏。单列真实通话结果，缺前置条件或未实际完成时不得将最终验收标为通过。
  - `run-e18e17b64450` 挂断后麦克风 ended，9 个指定代理连接，其他非回环 0，225 个受跟踪进程与线程全部退出。独立 Home 和临时音频清除，未发现密钥。联合资产逐项核验仅保留已接收的 25 词合成委派、模型响应、语义摘要及必要身份，无原始媒体、SDP 或凭据。见 `record10-audit.json`、`cacheverify.log`。
  - 浏览器驱动返回 -6，无挂断成功回执。装具收尾后独立 Home 的临时 .env 已清除，未在本次 artifacts 和 Home 日志发现两项注入密钥的原文。以上证据另存于 `cua_verify_sections/artifacts/voice2-result/`。离线分别核验合成语音与挂断，`playback2.log` 记录 Chromium 实际播放采集 28608 字节、识别正确、轨道结束，`offline_voice.log` 记录 11 项通过，含真实 Gateway、原 Thread 和合成 Live 服务的挂断及清理。
  - `run-7346bdc511cb` 失败后原工作台挂断成功，麦克风 ended，跟踪的 170 个进程及线程均退出。独立 Home 凭据及临时音频均已清除，产物与 Home 日志未检出注入的密钥。成功通话播放后的清理仍待验收。
  - `run-ff4c724f1e12` 只拨一次，挂断成功，麦克风 ended，5 个连接经指定代理，其余非回环 0。209 个受跟踪进程和线程全部退出，临时凭据、音频已删除，产物和 Home 日志没有密钥原文。见 `record3-audit.json`。
  - `run-249a6c288b2d` 真实通话 200，挂断成功，麦克风 ended。6 个连接经指定代理，其余非回环 0；跟踪的 209 个进程及线程全部退出，凭据、音频已清除，未发现密钥原文。见 `record5-audit.json`。
  - `run-ca25361d40b2` 挂断成功，麦克风 ended，7 个代理连接，其余非回环 0。跟踪的 218 个进程及线程均已退出，临时凭据、音频已清除，产物和 Home 日志未发现密钥原文。见 `record6-audit.json`。
  - `run-4c24ff1a1512` 本轮一次通话，挂断成功，麦克风 ended，6 个指定代理连接，其他非回环 0。209 个受跟踪进程及线程均已退出，临时凭据及音频已清除，产物和 Home 日志未检出密钥原文。见 `record7-audit.json`。
  - `run-ff1032973a78` 挂断成功，麦克风 ended，10 个指定代理连接，其他非回环 0。224 个受跟踪进程及线程均退出，临时凭据和音频已清除，产物与 Home 日志未检出密钥原文。见 `record8-audit.json`。
  - `run-8ddc9a260c5c` 挂断成功、麦克风 ended，10 个指定代理连接，其他非回环 0。233 个受跟踪进程和线程全部退出，临时凭据和音频清除，产物及 Home 日志未发现密钥原文，见 `record9-audit.json`。
- [x] 5.4 核实整组录制自动发布。在无密钥的新进程默认重跑同一场景，核对命中本次发布的清单摘要、真实应用只提交一次、短语与回传匹配、付费出口零请求。再改变窗口、焦点和工具结果，验证失配后不误点、不联网、不覆盖有效录制。发布失败不得重拨或借旧版本通过。
  - `run-e18e17b64450` 自动发布 9 个资产，清单 `1ab4b93f2998a6db028efc4c2e02ebeb1a27a539b7469139e0819f8e624ae5a2`。无密钥新进程 `run-beacd886ab87` 默认回放 120.86 秒通过，命中同一清单，7 次模型请求摘要全部一致，模型和语音出口均 0，新工作区只提交一次，实际应用、随后观察、原 Thread 历史及同通话确认一致。Xvfb 焦点、窗口移动及显示消失均在动作前拒绝。改变本次读到的控件结果后，原回放匹配器拒绝后续请求，输入和点击步骤命中均 0，已发布对象未变。见 `replay10.log`、`watch10b.log`、`searchfocus.log` 和 `negative.log`。
  - 初轮语音回执 accepted=false，工具模型八次录制均被拒绝，未发布整组资产。未以旧录制替代本轮结果，未重拨。录制继续拒绝私有推理、凭据、音频等内容，失败回执未细分本轮拒绝项。`assets1.log` 的 57 项单测通过。
  - `run-249a6c288b2d` 工具模型 4 次录制已通过，语音回执和业务验收未通过，未发布联合资产，未重拨或借用旧录制。
  - `run-ff1032973a78` 的工具模型 8 个请求录制通过，语音回执缺少 confirmed 且 accepted=false。联合资产未发布，没有重拨或使用旧录制回放。
  - `run-8ddc9a260c5c` 业务断言未通过，未发布；两类回执通过仅代表协议层。独立合成联合录制测试 `joint3.log` 三项通过，覆盖实际 SDK、缺确认拒绝覆盖、发布后新进程默认重放零发送。离线诊断 `run-b04e6ae4698a` 在工具发现后因新工作区的激活快照与资源版本变化而中止，未输入。修复后核对本次原 Thread 的已提交回执，再映射激活及版本身份；工具描述、schema、策略、目录和就绪性继续核验。诊断始终禁止发布。
  - 合成诊断先用 `run-d6cfb7512a6d` 生成新隔离场景的请求摘要，再由 `run-6597a090d89f` 在另一进程沿原严格匹配器消费固定合成输入。后者 169.01 秒通过，8 次匹配、1 次提交、输入和点击 2 项动作、1 次含短语的后续观察，原 Thread 历史、模型与通话公开正文相符，语音及模型出口均 0，设备 ended。两个进程使用不同的工作区、会话和执行，未发布或读取正式清单。见 `staged3.log` 和 `stage-check.log`，不作为默认录制重跑验收。
- [x] 5.5 用不同的进程、窗口和快照编号重跑，验证当次引用从模型响应至封存、审批和执行保持一致。覆盖同名控件、审批等待中令牌失效及隔离显示退出，核实无错误输入、无宿主桌面读取、无自动重拨。
  - 无密钥离线回放 `run-a0ee8d82db81` 83.42 秒通过。仅隔离测试插件副本在首次获准读取同一窗口时用相同参数、独立临时 MCP 会话预读一次，官方驱动分配快照 1，原执行实际读取快照 2、3、4。PID、窗口号、控件令牌和树版本均变化，7 步归一化请求摘要与清单一致。封存的输入和点击分别使用紧邻观察中的 `s00000002:0` 和 `s00000003:1`，GTK 只提交一次，同一通话确认并挂断，双出口 0，原清单及 9 项资产摘要未变。见 `cua_live_resume/artifacts/{newdisplay5,watchnew5,audit5,finish5}.log`。
  - 先前在同一 MCP 会话额外读取的探针 `run-d7f4feaa6fd3` 被拒绝。上游返回了额外的旧快照失效提示，引用不在原执行的观察中。保留拒绝，改为报告明确的模型匹配错误，`inspect4.log`、`obsunit.log` 和 `obsruff.log` 记录现场、20 项单测及静态检查。
  - `run-bb406627c4bc` 在新隔离显示先建立三个只读 X11 连接，使用同一清单的原回放入口 132.60 秒通过。窗口号、PID、ui_tree_revision 全部变化，7 步封存请求归一化后与录制一致，真实 GTK 只提交一次，语音和模型外发均 0。上游仍从同一编号分配快照，完整 element_token 同号。见 `watchnew3.log`、`newdisplay3.log`、`finalreplay.log`。首次额外观察器误把 Xvfb 关闭时观察进程已退出视为失败；核实并归档现场后改为回收、等待退出并复验。
  - 审批失效单独由 3.2 的独立 Thread 和真实 GTK 验证。核实原审批参数后等待 305 秒再批准，旧动作零执行。语音录制和重跑维持原工具权限，未新增人工审批。
  - 隔离 Xvfb 验证了焦点和窗口位置变化、显示环境消失时拒绝继续。离线模型流验证了不同窗口、进程、快照和版本号下的嵌套引用映射、同名控件拒绝及原帧不变，见 `desktop4.log` 和 `unit3.log`。

- [x] 5.6 验证已授权服务的注册与调用默认不需审批，前台控制未开启时直接拒绝。5.5 中的审批过期用例单独显式启用人工确认，不能用于替代默认路径验收。
  - 根目录 `run-5fc549b0766b` 通过 Xvfb、GTK、真实 Gateway 和 Workspace 的三项回放。默认注册和双工作区调用没有等待审批，关闭前台控制后明确拒绝，Fork 不复用原令牌。显式策略等待 305 秒后批准，过期动作未执行。共享审批入口调整后默认场景另以 `run-bdb045efaa90` 复验通过。
