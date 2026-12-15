## 1. 建立统一进程入口

- [x] 1.1 盘点产品 Python、Node、Launcher、Electron 和自有插件的原生启动入口。记录各入口真实 owner、运行范围、I/O 模式、正常退出和现有交接边界。按链路列出要删除的重复实现，标出外部程序启动和纯构建工具等独立职责。
  - 已按真实创建点、管道／PTY／日志与终止权记录在 [现有启动点和归属](design.md#现有启动点和归属)。
- [x] 1.2 建立 `packages/process-runtime/` 的公开调用边界、平台目录和 Python／Node 调用入口。提供真实身份、管道或 PTY、关闭请求、强制终止和退出确认。接入原生组件打包与安装清单，验证目标机无需依赖开发机 PATH。
  - 后台发行装配交付各平台监督器及两种绑定，构建指纹覆盖原生源码并忽略 editable 安装产物。POSIX npm、Windows npm 及便携版验收在搬迁后用空 PATH 执行同一验证。发行装配、下载及验收回归 63 项通过（`installed-process-runtime-build-tests-01.log`）。
  - Linux x64、hyf_win Windows x64、macOS arm64 均用搬迁后的发行解释器、当前监督器及空 PATH 实测 Python 管道、Node PTY 和实际退出码 37。原件为 `installed-process-runtime-linux-final.log`、`windows-relocation.FEBRJ2/probe-final.log` 和 `macos-relocation.cWres2/probe-final.log`。Windows 验收复用既有发行解释器，完整新版安装与升级仍归 3.3／4.3。
- [x] 1.3 迁入 Windows Job Object 原语，覆盖原子入组、Job 句柄非继承、外层 Job、启动中断和正常退出。用真实 Windows 子进程核实强杀 owner 后整组退出、原端口可重绑，以及未归属该 Job 的进程仍运行。
  - 在 hyf_win 的外层测试 Job 内执行真实子进程及后代。正常返回 37，缺少程序返回 WinError 2，Node 管道往返通过。强杀原 owner 后实际进程退出并释放原端口，无关进程存活。启动回执尚未读取时强杀 owner，实际进程及后代退出，同一端口 24.22 ms 后可重绑，并核对 stdout/stderr 写入同一继承日志。
- [x] 1.4 在 Linux 和 macOS 实现 owner 死亡事件、会话及进程组的回收。在每个平台验证管道与 PTY、shell 前后台作业、启动竞态、描述符关闭，以及真实平台能力不足时的拒绝。Linux 强隔离用例仅在具备委派的专属 cgroup v2 中运行，按实际覆盖记录结果。
  - Linux pidfd 和 macOS kqueue 核实 owner 强杀后实际根及后代退出、原端口可重绑、无关进程存活。两平台的实际 PTY 覆盖输入、UTF-8、尺寸、退出码 37 和三个不同前后台作业组。启动回执未读取时强杀 owner，真实根、后代、监督器均退出，子命令未继承控制或回执描述符。原件为 `pty-native-linux-02.log`、`process-tree-and-pty-macos-03.log` 及 `posix-start-race-{linux,macos}-01.log`。
  - 本机没有委派的专属 cgroup v2。Linux 和 macOS 的两种绑定明确在命令执行前拒绝强隔离，Windows 真实 Job 允许该请求。原件为 `process-tree-required-{linux,node-linux}-01.log`、`process-tree-and-pty-macos-03.log` 和 `ssh-win-path-probe-01.log`。
- [x] 1.5 为两种语言入口验证启动失败、等待和停止并发、快速退出、PID 复用保护、所有权管道或 Job 句柄不会被后代继承。异常退出用例强杀真实 owner，确认未执行应用回调且托管组仍能回收。
  - 接入监督器退出回执。Python 与 Node 都须收到原生组回收确认才交付退出结果。Linux 定向验证区分命令实际返回 125 与监督器未确认退出（`confirmed-close-bindings-linux-01.log`）；hyf_win 复跑真实 Job、启动回执前中断和 Node 标准流（`confirmed-close-hyf-win-01.log`）。
  - Linux 对两种绑定各执行 12 次快速退出及并发停止／等待。替换公开 PID 字段后的停止仍只操作原范围，无关进程继续运行。该对照未强制内核复用 PID。实际 exec 后仅持有标准流 0、1、2（`native-binding-confirmation-linux-01.log`、`native-pipe-inheritance-linux-01.log`）。
  - hyf_win 保持两种语言的调用进程存活，分别强杀各自的原生监督器。真实根和后代随最后一个 Job 句柄关闭退出，原端口分别在 22.66 ms 和 15.95 ms 可重新绑定。两种绑定都报告未取得退出回执（`native-job-handle-hyf-win-02.log`）。

## 2. 迁齐 Gateway SSH 转发和普通终端命令

- [x] 2.1 将 Gateway SSH 端口转发各启动点接到公共模块并绑定实际 Gateway。保留规则、认证、诊断、重试、端口和日志归属。回收确认后沿原规则恢复，删除该链路原有直接创建或独立平台回收代码。
  - 联邦隧道及显式端口规则共用同一启动边界。真实 Linux Gateway 换代与强杀用例通过（`confirmed-close-ssh-e2e-01.log`），SSH 参数、日志及进程定向回归 79 通过、8 跳过。普通 SSH 配置展开和有界诊断命令归 4.2。
- [x] 2.2 用隔离 Gateway 和真实 SSH 跑正常关闭、强杀后用同一规则和端口恢复、受控换代与候选失败、禁用规则保持停止、无关进程占用端口等场景。覆盖 hyf_win 已出现的活动日志写入者拒绝重开，核实原 PID、后代、可用端口、新日志 owner 和目标连通性。
  - Linux 真实 Gateway 和 OpenSSH 定向通过。覆盖强杀恢复、无效候选保留旧监听和日志、健康候选等待旧实例退出、接手旧实例最后提交的规则、正常退出释放端口、禁用规则不启动，以及无关监听占用时保留原进程及错误状态。最新 SSH 回归 69 项通过（`ssh-quoted-path-linux-01.log`）。
  - hyf_win 上普通 Win32-OpenSSH 10.4 直连也停在版本交换。真实本机 sshd 与经中继的 Linux sshd 均复现，Linux 服务端已接受 TCP 但未收到客户端版本（`windows-ssh-owner/ssh-owner-relay-03.log`）。
  - hyf_win 使用 Git 自带的 OpenSSH 走 Gateway 正式转发及日志启动函数。真实远端目标可读，活动 writer 拒绝重开，同规则恢复取得新日志 owner，并在强杀和正常关闭后分别于 15 ms 和 63 ms 重新绑定原端口（`windows-ssh-owner/ssh-owner-relay-git-03.log`）。Windows 的完整 Gateway 换代仍归 4.3。
- [x] 2.3 将普通 `exec_command` 真正创建 PTY 的入口迁到公共模块，迁齐终端 Worker 及原有停止逻辑。通过正式工具调度验证默认参数、`retention_scope=workspace`、续读、输入、输出限制、完成释放与取消，以及宿主被强杀时 shell 和管道后代真实退出。
  - 最新包通过 28 项 Workspace 工具与真实 Node 终端集成测试，另有 4 项真实终端进程 E2E 通过，核实强杀宿主、并发停止、shell 退出及后代释放（`pty-tool-regressions-05.log`、`pty-latest-owner-e2e-01.log`）。Windows ConPTY 原生验证覆盖真实 cmd 和 PowerShell 输入、调整尺寸、退出码与强杀回收（`pty-native-windows-cmd-02.log`、`pty-native-win-powershell-02.log`）。

## 3. 交付可跨重启的独立后台命令

- [x] 3.1 在现有终端 owner 接收和校验 `lifetime`。独立模式移交给独立 owner，在原工作区资源记录中发布稳定资源 ID 与恢复所需事实。复用已有授权、输出与停止路径。按迁移约定核对发布基线及必要的存储变更。
  - Linux 由 systemd 254 或更新版本的用户管理器持有 transient service。沿现有终端 SQLite 记录保存 v1 独立执行事实和读取游标，复用原表结构。`refs/boxteam/releases/` 无已验收基线，没有需要导入的独立执行记录。
- [x] 3.2 接通工作区资源和工具入口的权威状态、输出续读与显式停止。验证默认托管模式、独立模式的范围和输入约束、未派发与结果未知的区别，以及候选失败无重复启动。
  - 真实 Gateway 和 Workspace 工具确认插件重启后沿原资源 ID 续读同一个实际进程，非空输入和错误范围在派发前拒绝，显式停止核实原进程及后代退出。另在真实启动后扣留回复，使用原资源获取退出码 37 和输出并结清原 lease。命令实际执行一次。两项通过（`independent-terminal-gateway-03.log`），终端工具单测 41 项通过（`independent-terminal-tool-unit-02.log`）。
- [x] 3.3 在支持的平台通过发行入口验收真实软件升级。启动独立命令，重启 Launcher、Gateway 与 Workspace 后以同一资源 ID 核实同一运行实例和输出，随后显式停止并核实实际退出。用普通托管进程作对照，并核对 Windows 安装目录占用与原控制入口兼容。
  - Linux 通过源码 Launcher 完整停机重启。原 Gateway、Backend 和普通托管命令均退出，独立命令在同一 PID 只启动一次。重启后以原资源 ID 关联 Thread 并经正式 `write_stdin` 读取新输出，再经公开停止接口核实实际退出。原件为 `independent-full-launcher-13.log` 和 `test_independent_command_cold_restart/runs/run-f4f979e1bc5a` 的 `independent-full-launcher.json`。当前无已验收发布基线，这次覆盖源码冷重启。
  - Linux 首次发行候选 0.0.76 完成签名测试组件的 npm 安装、迁址和实际运行时验收。使用安装代内的 Launcher、Backend、Node 和插件复跑独立命令冷重启，1 项通过，147.93 秒。两轮验收各在隔离网络命名空间运行，复用安装版固定端口。证据为 `linux-installed-runtime-namespace-01.log`、`linux-installed-independent-command-02.log`。跨已验收版本的数据升级缺少发布来源。
  - 使用含稳定 Launcher 进程归属的 0.0.76 开发候选复验。签名测试组件安装、迁址和 Backend 重启通过。安装代完整停机后，普通命令结束，独立命令以原 PID 和资源 ID 续读并通过公开入口确认退出，1 项通过，128.12 秒。候选在删除无消费者的 pywin32 启动函数之前构建，指纹 `9d3f55220e947cb503b35c1a1a11f8670b7396c62e385840b015f71d56231197`。证据为 `linux-installed-runtime-stable-owner-verify-02.log` 和 `linux-installed-runtime-stable-owner-cold-restart.json`。
  - Linux 在同一隔离 npm 前缀和 Home 中先后安装两个不同构建的签名 0.0.76 候选，再执行正式 `boxteam restart --no-open`。实测 Launcher、Gateway、Backend 全部换代，普通命令退出，独立命令以原 PID、原资源 ID 续读，启动次数为 1，公开停止返回已核实退出。1 项通过，261.85 秒。证据为 `npm-generation-switch-02.log`、`npm-generation-switch-02-launcher.log` 和 `npm-generation-switch-02-result.json`。这两代是开发候选，版本号相同。
  - Linux 按首次发布边界完成 0.0.76 → 0.0.77 跨版本验收。0.0.77 仅在测试目录重新封装含稳定 Launcher owner 的开发构建，使用独立签名和回环组件源。npm 替换 Launcher 与运行时两个包，正式 `boxteam restart --no-open` 启用新代。核对三层进程换代、普通进程退出、原独立命令只启动一次、同 PID 和同资源 ID 续读，以及公开停止后真实退出。1 项通过，290.67 秒，证据为 `npm-version-upgrade-01.log`、`npm-version-upgrade-01-launcher.log` 和 `npm-version-upgrade-01-result.json`。已验收发布登记为空，跨已验收版本的数据迁移留待存在正式来源后执行。
  - hyf_win 快照 `4954edcd4457ed15d6acafa1bb0b4061c97bf497` 使用隔离程序目录及真实 NSIS 停机入口。使用便携发行包 0.0.76 自带 Node 和 Python 启动 Launcher、Gateway 和 Backend 时，Windows Restart Manager 返回 234、报告 4 个占用。通过现有安装生命周期脚本正常停止后，占用变为 0，原进程全部退出，端口 53953 可重绑，程序目录改名成功。证据为 `windows-package-files-release-06.log`。本轮采用源码 manifest 和独立端口，未覆盖实际桌面关闭及 Setup 替换事务。
  - 隔离 Wine prefix 中执行真实 NSIS 安装事务，使用 Restart Manager 替身验证组件复用、同版修复和升级失败处置。安装维护身份和桌面退出回执用例一并通过，合计 15 项（`windows-installer-transaction-final.log`）。本轮实际 Windows 覆盖的是上一条的占用和停机链路。

## 4. 迁移其余入口并复审

- [x] 4.1 迁 Launcher、受管 Backend、扩展及插件宿主和它们的产品辅助进程。复用现有接管验证和终止权，覆盖 Gateway 换代、候选失败、稳定 owner 崩溃及完整停机。
  - Launcher 配置初始化、配对令牌签发和 `doctor` 的 Node 版本探测经公共监督器执行。Linux 真实 Launcher 验证了配置初始化、诊断和令牌签发，随后在受管 Backend 冷启动期间停止整组，Launcher 退出码 0（`launcher-runtime-commands-linux-04.log`）。hyf_win 隔离配置初始化覆盖只读预检、非法参数与实际写入（`launcher-config-hyf-win-02.log`）。
  - 旧 Gateway 先停止接收新插件交接，等已受理交接完成再关闭通道观察。共享 HTTP runner 在加载应用期间收到退出请求时跳过尚未开始的挂载；启动生命周期已运行时仍经过原关闭流程。相关定向验证 40 项通过，真实 Launcher 换代保留插件实例且完整停机回收通过（`http-stop-during-startup-unit-02.log`、`launcher-managed-plugin-handoff-02.log`）。
  - 候选 Gateway 失败时仅释放从原代接管的 Backend／插件句柄，并关闭候选新建的实例。归属与关闭定向验证 172 项通过，真实 Launcher 换代 3 项通过；共享 Backend 另有 2 项真实回归通过，覆盖候选失败和单成员根目录缺失恢复（`managed-backend-handoff-ownership-03.log`、`launcher-full-owner-handoff-05.log`、`shared-backend-recovery-real-06.log`）。共享 runner 在应用导入期间收到 EOF 时以 0 退出且不进入 lifespan，实际启动／关闭故障仍返回非零；共享 runner 集成和单元回归 23 项通过（`launcher-eof-http-regression-03.log`）。
  - 受管 Backend 突然退出后，Gateway 按原 owner 回收仍存活的进程组再启动。活服务的认证关闭失败继续返回原原因。进程生命周期定向 33 项、真实 Backend 强杀后重新启动回归 2 项通过（`backend-dead-root-unit-02.log`、`native-mcp-gateway-lifecycle-02.log`）。
  - Launcher 通过原生监督器创建实际 Gateway，以 stdin EOF 请求有序关闭，强制终止及退出确认由监督器交付。Linux Launcher 定向 91 项通过，完整 Gateway 换代与插件接管／停机 2 项通过（`launcher-native-supervisor-unit-02.log`、`launcher-native-handoff-linux-01.log`）。
  - hyf_win 使用源码快照 `8b92fe02e154ab8b185c36a1b901fc90eeec5eb2` 跑真实 Launcher。失败候选保留旧插件，成功换代保留 Backend 与插件身份，完整停机后核实退出，再启动并完成最终关闭。1 项通过，69.66 秒（`launcher-native-handoff-windows-11.log`）。
  - 受管 Backend 和插件由同一原生监督器启动。原 Gateway 明确释放控制后，监督器继续观察已核实的 Launcher 与实际服务。未移交即失去控制端则回收。Linux 与 hyf_win 快照 `971fcfc09522abf0bb2c8c9424f436a1c0956c5a` 各通过真实 Launcher 换代、候选失败、正常全停、冷启动和强杀 Launcher 的完整场景。强杀后原 Gateway、Backend 和两个插件退出，原端口分别在 75.15／47.00 ms 可重绑（`stable-owner-linux-lifecycle-03.json`、`stable-owner-windows-lifecycle-02.json`）。macOS arm64 实机编译并验证未移交即失联会释放原服务、显式移交后保持同一监听、Launcher 退出后允许原端口重绑。对照进程继续运行（`stable-owner-macos-02.log`）。
- [x] 4.2 迁盘点中的浏览器、调试、文件传输、原生命令保护及其它产品启动入口。公共测试进程保护使用公共平台原语，同时保留原时限和内存保护。按链路核对生产消费者和测试，清除旧启动及平台分支。
  - 文件上传接收进程已绑定实际 Gateway。真实本地／联邦传输、接收进程重启和发布回归 3 项通过（`gateway-owned-uploads-01.log`）。强杀目标 Gateway 后核实原接收进程实际退出、监听端口可重新绑定，入口 Gateway 仍运行。
  - 两处 `ssh -G`、SSH 监听扫描及 macOS 的 `lsof` 启动共用原生监督器。真实 OpenSSH、Linux `ss`、超时、1 MiB 输出上限与取消验证通过。取消后实际根及后代均退出，单次观察 1.90 ms。原件为 `ssh-config-capture-01.log`、`ssh-owned-scan-01.log` 和 `ssh-workbench-owner-refresh-01.log`。
  - 文件搜索从真正调用 ripgrep 的入口绑定实际 Gateway 或 Backend。沿原预算结算退出及两路输出，取消和提前结束须收到公共监督器的回收回执。POSIX 坏镜像保留原生启动错误，避免误启动 shell。真实 ripgrep、导航与 SSH 定向回归 206 项通过（`owned-ripgrep-02.log`）。
  - 服务器源 u2c 在源 Backend 内计算已打开文件的分片，经原 Gateway 转发和目标发布入口提交。真实 SSH 场景跨两个工作区核对目标字节一致，随后强杀目标 Gateway，原上传监听在 36.46 ms 后可重新绑定，来源 Gateway 仍运行（`owned-u2c-gateway-03.log` 和 `ssh-attachment.json`）。
  - 工作区 Git 的命令输入、有限输出及写超时循原合同结算。Git 定向 44 项和模型条件补丁经真实 Gateway／Backend 提交并读取当前 Diff 的集成用例通过（`owned-workspace-git-02.log`、`owned-git-agent-01.log`）。
  - Fork 的 SQLite 快照进程由源 Backend 托管。定向单测 11 项、含真实子进程故障和原件保留／重试的集成 16 项通过（`owned-sqlite-fork-01.log`、`owned-sqlite-fork-06.log`）。
  - Gateway 查询受管 Backend 工作区身份的单项与批量 CLI 使用同一监督器，保留真实批量 stdin 和原路径错误。进程定向 21 项和真实双挂载／重启测试 2 项通过（`owned-workspace-identity-unit-01.log`、`owned-workspace-identity-mounts-02.log`）。
  - 调试插件用公共监督器实际创建目标 Node，沿原 Inspector 与运行实例协议确认退出。Linux 真实调试矩阵 15 项通过，启动失败与强杀插件回归另有 2 项通过（`owned-debug-tools-01.log`、`owned-debug-crash-03.log`）。强杀后实际目标和占用端口的后代均退出，原端口 42.39 ms 后可重绑（`owner-crash.json`，请求 `debug-launch`）。
  - 插件安装及加载用同一监督器检查 Node/Python ABI，沿用 5 秒预算和结果缓存。真实离线包及联邦 DAP 回归 19 项通过（`owned-plugin-abi-02.log`）。
  - Linux 持久浏览器的私有显示由浏览器插件经同一监督器创建和回收，关闭仍先让 Chromium 结清。真实 Xtigervnc 与 Chromium 完成页面打开和 RFB 握手，Secret Service 探测使用隔离替身；正常关闭实际显示耗时 243.39 ms，强杀原 owner 后 pidfd 确认原显示在 32.23 ms 退出（`virtual-display/display-process-owner-01.log`）。调试回归 2 项通过；浏览器启动故障恢复 5 项通过（`owned-browser-startup-05.log`）。
  - 浏览器 Secret Service 与 macOS 内存探测使用公共有界标准流入口。Linux 真实 D-Bus 往返、59 项单测、真实 Xtigervnc／Chromium／RFB 集成通过。macOS 实测 `memory_pressure -Q` 可由原 Browser 内存观察入口读取（`browser-owned-unit-02.log`、`browser-owned-command-03.log`、`native-bounded-macos-03.log`）。
  - Backend 限时命令、Windows 矩阵及共享构建装具移除了旧平台启动模块。Linux Python、Git、等待预算定向 57 项，矩阵进程保护 3 项和持久任务失败场景 1 项通过（`native-bounded-consumers-02.log`、`native-bounded-watchdog-04.log`、`native-bounded-task-condition-02.log`）。hyf_win 验证标准流、真实退出码、内存限额、超时、取消和 owner 异常退出（`native-bounded-hyf-win-03.log`）。macOS arm64 的有限 `RLIMIT_DATA` 被内核拒绝，命令在执行前失败，管道模式和强杀回收另已通过（`native-bounded-macos-03.log`）。
  - 测试停止入口对 Windows 已捕获的进程树统一等待真实退出，普通停止和硬停止不再只等启动器的直接子进程。定向用例 19 项通过（`test-process-windows-wait-regression-01.log`）。hyf_win 隔离快照 `7b2d7fefb662` 使用真实 venv 启动器和 Uvicorn，正常停止及强杀后均立即重绑原端口。另从正式 runner 入口确认导入期间收到 EOF 以 0 退出，未进入 lifespan（`windows-process-verification-probe-06.log`）。这批复用现有 Python 依赖并交叉编译监督器；完整 Workbench bootstrap 超时，未执行原生发行构建。
  - MCP stdio ZIP 交付共享 Python 绑定并复用产品原生监督器。真实 Gateway 安装、调用、Backend 重启和卸载通过。另强杀实际 Backend 后核实原插件继续服务、原执行没有重放；强杀插件后核实原 Server 及不读 stdin 的后代均退出，显式重启与重连可用（`native-mcp-gateway-lifecycle-01.log` 中的正式安装用例、`native-mcp-gateway-lifecycle-02.log` 及该轮 `execution-loss.json`）。
  - 浏览器包锁定 Playwright 1.61.1 的启动补丁，私有 CDP 描述符保持 3／4。Linux 与 hyf_win 均用真实 Chromium 建立两个独立 Context，验证正常关闭和宿主强杀后实际原进程及后代退出。Linux 持久窗口与真实 Xtigervnc 也通过，含 RFB 握手及两种关闭顺序；其 Secret Service 使用隔离替身。浏览器启动失败回归 5 项通过（`native-chromium-ownership-{linux,windows}-01.log`、`native-chromium-persistent-linux-03.log`、`native-browser-assemble-linux-01.log`）。
  - 移除根依赖中退役的 `node-pty` 和 `node-gyp`、开发目标安装探针以及原 PTY 原型测试。开发目标与发行资产检查 56 项通过、1 项平台跳过，真实 PTY 回归 11 项通过（`retired-node-pty-tools-02.log`、`retired-node-pty-real-pty.log`）。
  - 删除只剩旧测试引用的 pywin32 Job 启动分支，路径转换继续供现行入口使用。hyf_win 快照 `4954edcd4457ed15d6acafa1bb0b4061c97bf497` 复验真实 Launcher 和 Windows 258／259／260／280 个 UTF-16 单元的原工作目录，5 项通过（`windows-retired-direct-process.log`）。Linux 定向 121 项通过、4 项 Windows 专用跳过（`retired-direct-process-linux-unit.log`）。
- [x] 4.3 完成 Linux、Windows、macOS 的定向原生验收与最小充分实现复审。核对唯一进程 owner、端口／日志／PTY 实际释放、缺失能力与无关进程对照。使用现有受外部限制的装具，以完整命令回执和可重新监听端口为相应终点，记录源码版本、实际样本、p95／max、适用时的请求 ID 和未验证范围。核对普通查询和空闲阶段无额外轮询或重复全量检查。
  - Linux x64、macOS arm64、Windows x64 各测 20 次真实子进程启动、监听、正常停止和同端口重绑。启动回执 p95／max 为 2.96／4.85、2.32／2.36、36.38／37.82 ms，正常停止至同端口可重绑为 8.80／9.12、4.64／4.66、26.84／30.07 ms。原件 `process-runtime-latency-{linux,macos,windows}-01.log` 记录源码基准 `20b8a459125d71f836cf74f7844ef8ce8176f08a`、原生二进制摘要及各次样本。这批覆盖原生部件。Windows Gateway 换代已另行通过 4.1 的真实 Launcher 验收。
  - Linux 最新实现经真实 Gateway、Backend、Agent 和 PTY，从提交消息到模型收到第一份工具结果共测 21 次。首个测量样本 5653.99 ms，20 次暖样本 p50／p95／max 为 6723.87／7959.74／8108.56 ms。暖样本中，请求准备 2425.03–4435.60 ms，终端工具本身 83.05–144.46 ms，两次模型请求之间的其它耗时 2725.33–4228.40 ms。模型使用回环重放，结果是完整 Agent 工具链路的延迟，普通 API 暖读预算适用范围另外保留。全部 request_id、响应大小和计时见 `terminal-command-receipts-02.json`，哈希及退出结果见 `terminal-complete-receipts-linux-02.log`。
  - 最小复审核对启动、显式移交和实际退出的控制句柄。监督器使用所有权通道与系统退出通知，接管续用原日志归属。普通查询只检查原实例，空闲无新增 HTTP 请求、主机扫描或全量账本复核。进程、接管及插件安装单测 569 项通过、8 项平台跳过（`stable-service-owner-unit-05.log`）。Windows 安装目录与真实已支持版本升级仍按 3.3 跟踪。
