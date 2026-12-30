# 目录用途

存放跨测试层复用的测试基础设施，包括路径、端口、隔离工作区、进程生命周期、协议桩、API 等待器和断言辅助函数；本目录不放测试用例。

`workbench/` 供真实工作台 Integration／E2E 复用原设置操作及搜索网络观察；不含故障注入或替代页面。

## 按职责查找

下面是职责知识树，叶节点使用相对本目录的实际文件名；按“准备环境 → 持有资源 → 构造前提 → 驱动与观察”查找。`resource_owners/`中的模块有自己的[目录指南](resource_owners/AGENTS.md)。

```text
测试辅助职责
├── 环境、路径与输入
│   ├── paths.py / ports.py                正式输出根、测试运行端口租约
│   ├── workspaces.py                      从只读模板准备独立工作区
│   ├── gateway_config.py                  源码测试 Home 的配置与默认插件前提
│   ├── developer_tools.py                 开发工具包构建、播种和 Workspace 绑定准备
│   └── custom_tool_test_workspace.py      工具历史装具准备与阶段计时
├── 进程、连接与存储生命周期
│   ├── processes/scope.py                    进程句柄登记及作用域释放
│   ├── processes/workspace.py                Workspace 后端、日志、端口预检、HTTP 就绪与 server_pid 监听进程核对
│   ├── processes/gateway.py                  Gateway进程、私有控制凭据、配置、就绪及受现场owner保护的Home重置
│   ├── http_server.py                      本地HTTP测试服务的socket与线程生命周期
│   ├── gateway_managed_backends.py        Gateway托管后端的显式进程替身
│   └── session_catalog_owner.py           测试catalog连接的登记与释放
├── 会话与历史数据前提（`rollout/skill_catalog.py` 构造局部冻结输入，经正式 load 激活）
│   ├── trace_storage.py                 SQLite Trace 故障注入及原始证据读取
│   ├── canonical_id_at.py / graph_binding.py  确定性身份与图绑定
│   ├── catalog_session_bundle.py          catalog、物理节点和会话控制数据的统一播种
│   ├── job_thread_fixture.py              Job测试的Thread与执行绑定
│   └── rollout/                            canonical 历史、视图和留存请求观察装具
│       ├── context_registry.py             正式Session、执行准入和registry数据库fixture
│       ├── workspace.py / execution.py    rollout 工作区、Runner 执行准入与持久状态观察
│       ├── itemized_projection.py         投影 fixture、历史快照和结果观察
│       ├── fixture_output.py               通过正式owner提交静态fixture输出
│       ├── compaction_application.py        真实候选冻结、摘要生成和原子采用
│       ├── view_mutations.py                隔离注入view成员索引损坏
│       └── web_boundary_seeding.py           Web历史边界场景数据
├── 业务owner装配与显式替身
│   ├── diagnostic_sink.py               跨进程日志故障开关、原错审计和真实OS写入拒绝
│   ├── tool_test_faults.py               工具测试原异常身份与运行时注入的最小故障夹具
│   ├── resource_owners/sessions.py        Terminal/Browser共享Session与Thread前提
│   ├── resource_owners/terminal.py        Terminal owner及传输替身
│   ├── resource_owners/browser.py         Browser owner及传输替身
│   ├── resource_owners/workspace_lifespan.py 双工作区挂载和关闭顺序观察
│   ├── resource_owners/operation_fixtures.py 共享资源 owner 和单调时钟
│   ├── target_gateway_network.py          双 Gateway／Backend、loopback SSH 与请求观察
│   ├── service_plugin_probe.py           真实插件探针、隔离 Gateway、安装来源和 attach 帧观察
│   ├── service_plugin_command_probe.py   命令与运行观测共用的 Python／Node 探针包
│   ├── gateway_realtime.py              Gateway 实时连接、事件读取与消费确认
│   ├── service_plugin_stream_probe.py    插件流探针与安装
│   ├── browser_plugin_runtime.py        真实 Browser 插件运行时与 owner 装配
│   ├── terminal_runtime/                 真实 Terminal 进程、诊断及状态观察装具
│   ├── workspace_plugin_probe.py         双 Workspace 插件配置、探针包和生命周期
│   ├── packaged_plugin_runtime.py        使用实际发行物的 Launcher／Gateway 装具
│   ├── channel_gateway.py                真实通道插件与受控消息回放
│   ├── skill_sources/                   跨后端与 Workbench 的 HTTP／插件 Skill 来源装具
│   ├── federated_search.py                多 Workspace 搜索网络和输入
│   ├── workspace_tool_runtime.py          工具运行时准入和多资源释放
│   ├── message_service.py                 绑定权威main thread解析器的MessageService
│   ├── node_debug_dependencies.py         Node调试的会话准入替身
│   └── background_work.py                 可控后台任务handler与注册装配
├── 跨进程控制与场景入口
│   ├── e2e_control/harness.py                pytest控制端口、可控时钟、phase barrier和租约
│   ├── e2e_control/browser_client.mjs        JS控制客户端、fork期限状态机与外置watchdog
│   ├── fork_deadline.py                   Python进程身份、进程树回收与fork期限watchdog
│   ├── e2e_control/runtime_ports.py          无应用副作用的显式受控端口
│   ├── e2e_control/derived_write_backend_app.py  观察派生与主历史交错写入
│   ├── e2e_control/backend_app.py            注入测试控制入口的Workspace ASGI
│   ├── e2e_control/fork_transfer_backend_app.py   指定 Fork 分块响应中途断流的真实 Backend 组合
│   ├── e2e_control/tool_timing_backend_app.py / media_timing_backend_app.py / tool_timing.py  工具业务区间观察与续跑计量
│   ├── e2e_control/warm_turn_timing.py         热续聊模型实收检查及分位数判定
│   ├── e2e_control/warm_turn_seed.py           热续聊诊断的长历史停机快照与独立恢复
│   ├── e2e_control/tool_observations.py      真实 canonical 工具结果接纳观测
│   ├── e2e_control/communication_backend_app.py  同一受控Backend的通信故障观测组合
│   ├── e2e_control/voice_backend_app.py     独立语音用例进程的协议装配
│   ├── voice_live_upstream.py / voice_exchange.py  语音授权、出口、合成输入录放及收据
│   ├── e2e_control/mcp_stdio_server.py       受控外部 MCP 目录、通知及调用屏障
│   └── e2e_control/gateway_app.py            将托管后端绑定到测试ASGI的Gateway入口
├── model_stream/                          流式模型回放与故障执行
│   ├── config.py                           provider配置、回放生命周期与运行参数
│   ├── frozen_provider.py                  冻结请求构造和检查点读取观测
│   ├── compaction_model.py                 真实候选测试用固定摘要模型流
│   ├── developer_tools.py                  调试及 MCP 结果用例共用的 Gateway 与模型回放
│   └── crash_worker.py                     独立模型流故障执行入口
├── mcp/                                    MCP测试配置和协议替身
│   ├── configuration.py                    MCP配置文件准备
│   ├── gateway_scope.py                    Gateway 级 MCP 探针包及配置绑定
│   ├── web_authorization.py                本地与联邦共用的浏览器授权场景
│   ├── frozen_catalog.py                   隔离工作区与真实Provider上下文封存fixture
│   ├── tool_discovery.py                   工具发现的发布目录、结果存储与调用上下文fixture
│   └── session_doubles.py                  MCP会话及工厂替身
├── 通信目标与故障
│   └── communication/
│       ├── probe.py                       send/read/wait显式返回值probe
│       ├── cases.py                       单端与联邦产品测试共用装具
│       ├── federation.py                  联邦节点与独立 localhost SSH 装配、指定隧道断连，重启后按节点回收当前进程
│       ├── workspace.py                   通信与联邦的工作区配置
│       ├── fault_backend.py               通信故障注入后端
│       └── legacy_gateway_app.py          省略新能力声明的隔离 Gateway 握手
└── API等待、观察与断言
    ├── sealed_request_audit.py           普通请求按来源与选集核对实收输入和工具，精确重放另核对完整请求与摘要
    ├── api_helpers.py / api_waiters.py    HTTP建会话、checkpoint样板与Job等待
    ├── goal_control.py                   顺序Goal场景读取控制版本并冻结一次HTTP操作身份
    ├── session_navigation/
    │   ├── http_operations.py             真实HTTP导航operation提交及终态等待
    │   └── catalog_intents.py             直接调用catalog owner的intent准备与提交
    ├── gateway_skill_sources.py          Skill发布与接受的显式装配
    ├── skill_gateway_observations.py     Skill Gateway请求、响应观察
    └── messages.py / text.py / trace.py   消息、文本和 Trace NDJSON 读取、匹配与断言
```

先区分真实进程、真实业务owner与外部依赖替身，再沿对应前提找到消费者。真实辅助服务的启动和日志移交见[Python harness](../harness/python/AGENTS.md)；装具自身的故障注入见[单元测试](../unit/harness/AGENTS.md)，真实进程与传输组合见[集成测试](../integration/harness/AGENTS.md)。不要让Browser为了共享身份导入Terminal装具，也不要把启动成功、替身返回值和真实用户流程作为同一种证据。

新增helper先找实际持有资源或业务前提的分支，只有多个测试确实共用时才提升到此目录；新增职责不应继续叠到`processes/workspace.py`、`e2e_control/harness.py`或名称宽泛的文件中。物理拆分需要连同全部直接与间接导入一起迁移，按真实依赖实施。

## 控制端口与协议边界

控制状态归 pytest 的 Python harness；JS driver 通过单行 JSON 请求观察或操作已登记的装具。客户端只在当前 UTF-8 分块内找换行，收齐第一条回执后拼接并解析一次，不重复扫描累计前缀；仍须保存完整回执，不能据此声称内存与响应大小无关。控制端口传输与独立 fork watchdog 是不同生命周期，本地传输优化不得改动 fork 的60秒期限。

控制装具的 JSON 租约、事件和模型回放文件统一显式使用 UTF-8，不能依赖宿主默认编码。回放文件读取、临时写入与发布共用此合同；损坏编码直接报错，不尝试本地代码页或替换字符。网络仍传输 UTF-8 字节；文件编码与平台进程身份是不同边界，租约进程身份由 `psutil.Process.create_time()` 独立提供跨平台标记。

socket 回调不在创建 Promise 时的同步异常边界内：回执解析或读取结果字段失败时，客户端必须关闭自己持有的连接，并用原始异常拒绝该请求，保留错误类型与栈。不能把回调抛错留给进程的未捕获异常处理，也不能用空结果伪装成功；正常远端错误回执仍按原消息拒绝。

## 可修改内容

- 无业务语义的确定性测试资源管理与断言辅助代码。
- 被多个 E2E 文件或多个测试层复用的 fake、stub 和 fixture 实现。

## 不可修改内容

- 不放 `test_*.py` 测试用例或产品业务实现。
- 不把客户端、Gateway 或 Agent 特有业务规则伪装成通用 helper。
- 不在本目录写入运行产物或修改 `asset/` 模板。

## 规范

### 职责与产物归属

- helper 必须按单一职责命名，禁止重新形成 `utils.py` 杂物箱。
- 正式测试产物路径由调用测试决定并镜像 `tests/` 路径，本目录不得改变其规则。
- 进程和外部资源必须由创建者明确清理，失败时暴露完整错误。
- 函数级单测工作区统一使用 `TestRunContext.runtime_root_for_node(nodeid)/workspace`；模块共享工作区仍使用固定 `workspace_root`。清理副本前放开权限时必须同时跳过 symlink 和 Windows junction，不得修改链接目标。

### 工作区路径与模板准备

- `processes/workspace.py::resolve_workspace_python_executable`按当前宿主平台选择`.venv`文件：Windows为`Scripts/python.exe`，Linux/macOS为`bin/python`。两个布局并存时不以存在顺序猜平台；当前布局缺失或只是目录时明确报告平台与预期路径，不回退到其他平台残留，也不使用全局Python。
- `paths.py::output_root_for_test`以显式`project_root`解析相对测试文件和相对`tests_root`，未传项目根时才使用当前工作目录；两者不能分别归属不同的根。绝对路径保持原目标，自定义绝对测试根仍可位于项目外；函数只计算镜像路径，不创建目录或要求测试文件已存在。
- 工作区造数与Provider准备统一使用`tests.harness.performance.record.stage`，性能查询入口见`tests/harness/performance/AGENTS.md`；不另建专用计时器，不因采集重建业务事实或重复消费结果。

### 进程、端口与HTTP就绪

- `ports.py` 是 integration/e2e 服务端口的统一申请入口；允许范围为 8800–65535 和 1024–7999，排除特权端口、8000–8799 开发服务段及 WHATWG Fetch 禁用端口（如 10080）；连续池也不能夹入禁用端口。每次运行从范围内随机起点有界扫描，服务独立分配，不能用一个空闲基准端口加偏移推导其他服务。只跳过原生锁冲突或 EADDRINUSE，权限与租约记录错误立即传播；池耗尽明确失败，不重跑业务测试或终止未知占用者。
- `integration_ports_for_file`／`e2e_ports_for_file` 返回本进程本文件共享的 `TestFilePorts`；`port(key)` 的整数或字符串仅是服务标识，同 key 返回同一实际端口，不表达端口差。只有 SSH 隧道池等连续需求使用 `port_range(key, count=...)`。同仓库 worktree 共用主 worktree 下的原生端口锁与既有 `E2EProcessLease`，锁及 Linux 非监听绑定在发布地址前取得，服务关闭后统一释放；各场景不得另写扫描、bind(0) 后释放或第二份租约。模块结束先清理进程再归还本文件端口，跨文件 fixture 的剩余租约在 session 结束结清。
- `ensure_local_port_available`按显式`host`瞬时检查监听地址，缺省仍为IPv4回环；主机名逐一检查系统解析的地址，IPv6按Node默认双栈语义绑定。不预留端口或声明长期租约。Windows使用独占地址选项，避免REUSEADDR把重复绑定误报为空闲；Linux/macOS保留REUSEADDR处理已关闭连接。探针成功或冲突都关闭自己的socket，不能终止原监听者。
- Workspace和Gateway启动装具在创建进程前持有日志文件，任何文件打开或创建进程失败都要立即关闭已打开的文件；创建成功后由返回的进程句柄接管，关闭进程时一并关闭日志。
- 关闭进程和各日志是独立释放动作；一个释放失败或中断时仍尝试其余动作，再用BaseExceptionGroup保留全部原始错误。全部释放成功后再注销进程句柄。
- `processes/scope.py` 按句柄身份登记进程归属，嵌套 scope 退出后恢复外层归属；即使某个回收动作抛出中断，也先尝试回收其余已登记进程，再汇总原始错误。带标签的通用测试资源由 `tests/harness/` 的运行上下文管理。
- 只检查 HTTP 200 的就绪等待统一由 `processes/workspace.py::wait_for_http_ok` 提供，Gateway探针通过它透传本地认证头；先观察持有 PID 已在目标地址监听，避免提前连接产生TCP自连接。监听、连接与重试间隔共用剩余预算；HTTP 非200及进程提前退出直接暴露。需要校验工作区身份、响应正文的后端探针保留专用合同，并复用同一监听原语。
- 就绪等待发现进程退出后，错误以已观察的退出码和目标为主；输出采集只使用剩余预算，采集超时保留已捕获内容及原始 cause，不能掩盖退出事实。就绪探针不越权终止仍持有管道的其他进程，清理由创建者负责。
- `wait_for_backend_ready` 先核持有 PID 在目标回环地址的真实监听，再请求并核对响应正文的工作区 UUID，监听、连接和重试共用剩余预算；HTTP拒绝保留有界诊断正文并关闭响应，不把身份不符或异常状态轮询至超时。不能在 uvicorn lifespan 阶段反复连接尚未监听的端口，避免 TCP 自连接留下 TIME_WAIT。

### 业务装具的资源释放

- 本地 HTTP 服务统一使用 `http_server.py::running_http_server` 接管已绑定的 server；线程构造和启动失败也关闭 socket，成功后依次 shutdown、join 并确认退出、关闭 socket。响应协议、请求记录、屏障释放和诊断保存仍归场景，不能再复制一套线程启停代码。
- `session_catalog_owner.py` 只管理测试 catalog 的连接生命周期；登记和定向释放使用同一绝对路径，避免相对路径与绝对路径形成两个 owner。关闭发生中断时仍尝试释放全部选中组件，再汇总原始异常；生产 catalog 装配不依赖此替身。
- `workspace_tool_runtime.py` 通过真实消息准入一次性冻结canonical输入和执行队列，领取并启动精确Thread的holder后才执行工具。装具只验证资源工具，不伪造模型完成；准入成功后即登记自身执行的结算责任，准备失败也取消已准入执行，结算未成功须明确报错；退出清理在原 admission 内依次重置调用/作用域绑定、关闭执行作用域、释放浏览器与终端、取消自身执行，最后释放holder。任一步骤失败或取消仍尝试剩余动作。退出应用 lifespan 后分别关闭活动库和 catalog；准备失败也走该外层清理，多个原始错误由标准退出栈的异常链保留，不另建业务关闭入口。

### 跨进程控制与端口租约

- `e2e_control/harness.py` 的控制端口从构造时归 harness 持有，绑定后立即登记关闭；启动准备失败也要释放，不能对未启动线程调用 shutdown。只有目录创建成功后才保存事件，线程启动成功后才登记停机与 join；close 先释放两类 barrier，再执行完整清理，一个动作失败仍尝试其余动作。控制时钟和事件用于观测，不写业务状态或延长业务期限。
- 控制端口的 `read_directory` 只查询已登记 trace 根下的显式目标；检查叶名称时用有关闭作用域的 scandir，命中即结束，不构造父目录名称全集。缺失叶仍返回 null，父目录缺失、断链、文件和越界仍明确失败；真正返回目录内容时继续完整读取并排序。存在性查找与目录内容返回是两种成本，不维护路径缓存或改变注册根归属。
- `E2EProcessLease`的JSON文件声明pytest当前进程使用的服务端口；Linux 还持有 REUSEADDR 的非监听绑定，防止自动客户端抢占尚未启动或已退出的服务端口，不使用 REUSEPORT 或代替真实服务监听。获取失败和退出失败也释放本次绑定，已有监听冲突仍明确失败；其它平台的绑定移交语义尚未验证。`start_time`来自`psutil.Process(pid).create_time()`，用于识别PID复用；release用PID、创建时间、随机token共同校验持有者，端口分配仍统一归`ports.py`，不改宿主临时端口范围。
- Browser driver fork deadline 由 `e2e_control/browser_client.mjs` 维护单调时钟状态；身份和回收委托给 `fork_deadline.py`：Linux 使用 `/proc`，macOS 使用 `psutil` 加 POSIX process group，Windows 使用 `psutil` 进程树。POSIX driver 必须由 owner 用独立 session 启动，Windows 必须仍属于 matrix runner 进程树。
- 新租约文件独占创建成功后立即登记失败回收，写入和关闭均成功才保留；写入中断后可显式重试，不留下半截JSON或尚未取得的租约。独占创建碰到竞争文件时不回收他人的记录；已有损坏记录仍明确报错，不能把新建失败回收变成通用清除。回收自身也失败时保留原始写入异常链。

### 导航操作的等待边界

- `session_navigation/http_operations.py` 的30秒等待覆盖实际HTTP请求、轮询间隔和可选的删除settlement；期限只属于本次观察，不取消后端导航操作。传输层异常和调用方取消原样传播，不能翻译为operation超时；提交入口返回的是operation ID，等待入口返回终态回执。
