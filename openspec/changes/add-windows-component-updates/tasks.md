## 1. 组件清单与发布

- [x] 1.1 从各目标的最终组装目录统一生成组件清单与独立归档。将随版本更新的 SDK 归到应用组件，核对同平台的 Python、Node、Chromium 的相同内容跨构建仍命中摘要。
- [x] 1.2 从同一固定候选在原生 Windows x64 和 Linux x64 GNU 构建各自的产物及内置 MCP stdio 插件。Windows 生成完整离线 EXE、增量产物和后台 npm 平台包，Linux 生成 npm 组件及平台包。实现显式签名、不可覆盖的固定对象与安全发布重试，按组件、固定版本清单、原子渠道对象或 npm 包的顺序公布。该版本的两个 npm 平台包可取得后公布唯一主包，沿用发布准入与引用保留规则。固定候选使用隔离签名渠道验证发布顺序。
- [x] 1.3 核对在线更新协议与实际持久数据的启动预检。Windows 渠道按目标签发，旧提交用于验收记录。为可在线更新的完整离线包登记执行器协议和受保护的组件记录。
- [x] 1.4 沿现有打包和签名发布入口提供本地静态验收源。打包只接受 Ed25519 SPKI 公钥，发布端私钥与源目录隔离。用固定测试候选证明正确公钥可验签，错误签名和损坏归档均在停机前被拒绝。
  - 打包入口的 SPKI 校验、真实归档与签名、回环静态源验签、错钥拒绝、损坏归档拒绝及修复后重试均通过（`windows-signed-source-current.log`，11 通过）。错误候选在校验或暂存阶段被拒绝。经原生工作台菜单调用实际 Windows 停机与安装仍由 5.8 验收。
- [x] 1.5 从现有构建锁定值把 Node.js 版本、ABI 和 Chromium 修订号写入签名组件清单。核对相同来源版本但重新构建后内容变化时，目标清单会引用新的完整归档。
  - `component-release.test.mjs` 使用实际归档、签名和 HTTP 下载链核对清单元数据、同 Node 版本与 ABI 的新归档，以及未变化 Chromium 归档的复用。
- [x] 1.6 独立打包 Windows 桌面应用与 Electron 运行时。核对桌面应用更新复用两份 Chromium，并验证旧合并组件首次升级的下载计划。
  - 在本地签名渠道分别只变更桌面应用或 Electron 运行时，确认只下载变化组件和执行器。旧 `desktop` 记录首次进入拆分版时选择两份桌面组件。真实 NSIS 在隔离 Wine 事务中核对原 Electron 文件复用、拒绝、回滚和提交。定向测试 14 项通过（`electron-component-split/artifacts/final-regression.log`）。
  - 用同一官方 Windows x64 Electron 45.1.0 打包两个测试应用版本。逐文件核对 Electron 运行时摘要完全一致，桌面 ASAR 摘要随应用变化。两版可执行文件均在隔离 Wine 启动并由 `app.getVersion()` 返回各自版本（`electron-component-split/artifacts/real-electron-digests.json` 和 `wine-app-version-*.txt`）。

## 2. 在线计划和安装事务

- [x] 2.1 从受信且适用的清单计算下载计划，按实际组件大小展示预算。保存已接受渠道的最高发布序号，覆盖旧索引重放、同序号不同内容、暂存计划过期和不完整下载。
- [x] 2.2 让共享 Windows 安装事务接收完整包和暂存组件两种输入。事务在替换范围外的受保护位置执行。切换前核对安装代次、目标和峰值空间，校验并消费受保护的暂存副本，拒绝安装路径重定向，复用安装记录可验证的现有资源。
- [x] 2.3 沿原安装互斥、Restart Manager 和 Launcher 停止入口实现切换。试启动绑定安装事务、目标进程和原用户 Home，限制试运行期间的业务写入并核对真实就绪。就绪前保留旧程序和安装登记，失败先停止目标进程再恢复。覆盖原应用恢复、无关回执、未知中断和离线静默安装。
- [x] 2.4 沿现有下载计划和安装事务，在提交后清理本次下载缓存和已释放暂存，并在下次更新清理已结算的残留。验证切换目标会清理旧更新下载缓存、同一计划的失败重试可复用完整组件、待恢复事务和用户自行下载的离线包仍保留。
  - 签名下载、计划切换及同一计划重试由 `local-component-source.log` 覆盖。提交后的释放与待恢复保留由真实 NSIS/Wine 和安装 worker 装具覆盖，见 `windows-update-cache-transaction.log`。隔离原生 Windows 的在线升级仍按 5.8 验收。
- [x] 2.5 验证 Windows 可直接从使用新检查规则的较早安装准备兼容协议的目标，签名索引省略旧提交名单。覆盖正式／Insiders 镜像和不兼容协议的完整包提示。原生升级按 5.8 验收。

## 3. Windows 桌面交互

- [x] 3.1 接入本机检查更新、开始更新、取消下载或重试和重启。复用同一进度与结果，已有托盘入口时沿同一动作。对当前、可用、准备完成、失败和需要离线维护显示明确反馈。
- [x] 3.2 核对下载未阻塞普通工作台，用户取消或提升被拒时旧实例继续可用，确认安装后可在桌面看到目标结果。
- [x] 3.3 按 `reference_repo/vscode` 的帮助菜单、标题栏和 `IUpdateService` 接线，将受管桌面接入原生更新入口。托盘、主工作台和其它工作台窗口共用本机更新状态。核对真实下载字节、取消、重试、应用反馈和普通 Web 的能力边界。
  - 真实 Workbench／Gateway 复用 Electron 更新桥接口验证了帮助菜单、标题栏先显示预算再下载、进度、取消、安装反馈和普通 Web 无更新入口。明暗浮层各检查 10 项文字对比度，均无告警（`workbench-update-probe-r8.log`）。桌面更新控制器复用真实签名 HTTP 源，同时观察托盘和两位订阅者，核对真实字节、错钥、取消和重试（`windows-component-controller-r1.log`）。原生 Windows 的跨窗口升级操作和实际安装由 5.8 验收。

- [x] 3.4 拆分后台准备和重启切换，验签、解包及只读预检完成后才发布就绪。签名组件测试覆盖准备失败、旧程序保持可用和重启交接失败，NSIS 装具覆盖桌面拒绝退出及失败回执。
- [ ] 3.5 在原生 Windows 核对帮助菜单、管理菜单、标题栏和托盘。覆盖后台查到最新版、手动检查只在发起入口提示且重开窗口不重放、准备好后无需弹窗即可从更新入口重启。完成更新并读取既有会话，覆盖旧系统级安装的离线提示。

## 4. Linux x64 GNU npm 安装与启用

- [x] 4.1 接入 Linux x64 GNU 的原生 npm 构建、平台选择及精确版本依赖，发布 Windows x64 的后台 npm 组件及平台包。核对首批发布的主包平台元数据和依赖只包含这两个目标，并用真实 npm 验证正确选择及不匹配平台的报错。
- [x] 4.2 将 Linux 的 npm 整包 `postinstall` 和包目录运行时定位迁移到按组件准备、原子发布运行时代的入口。覆盖常规 npm、共享或提升安装、禁用脚本、缺失平台包及失败重试，确保同一个精确版本清单控制准备和启动。
- [x] 4.3 让常驻 Launcher 和服务固定从已发布的完整代运行。沿同 Home 实例归属实现 `start`、显式 `restart` 的预检、就绪和可回滚恢复。诊断显示 npm 所选、已准备及当前运行版本。核对两个 npm prefix 的精确目标，以及停旧至启动期间的并发入口、进程中断和回收保护。
- [x] 4.4 接入安装范围内的有界回收，保护准备中、在用及回滚所需的代和组件。验证 npm 移除包后仍能按文档停止和清理 Backyard 安装资源，保留 Home 和业务数据。记录首个组件化版本及旧 Linux 整包版的停止和覆盖边界。

## 5. 真实验收

- [x] 5.1 复用安装器和归档装具验证离线首装、同版修复、签名或组件损坏、下载重试、文件占用、并发与回滚。用明确的失败阶段和真实结果断言替换及数据保留。
- [x] 5.2 在隔离 Windows 使用两个正式入口生成的固定候选验证无网络首装及原生在线更新。至少验证一次 UI 小改的实际传输与解包、应用升级前后打开既有会话、一次停机或就绪失败后的恢复，并核对未变环境仍是原安装内容。
- [x] 5.3 使用真实 npm CLI 和由发布入口生成的固定候选，在 Linux x64 GNU 验证干净安装、工作台小改更新、精确版本选择、运行中更新、显式重启和一次就绪失败恢复。验证实际 Gateway、目标工作区、工作台与 Browser Manager，核对更新前后既有会话可用，未变环境没有重新传输或解包。以安装脚本禁用、权限不同和损坏组件的定向验证覆盖准备边界。
- [x] 5.4 记录完整包、更新有效传输和新增写盘字节，以及准备与停机至工作台可用的原始时长、p95/max、可关联的请求 ID 或安装事务标识。外网、磁盘准备、停机和重启分开报告。沿已有进程外保护和交互预算执行。
- [x] 5.5 更新现有发行与安装文档，说明 Windows 离线首装和修复、npm 安装和更新、何时启用新版、npm 卸载后如何清理、发布信任根与需要数据维护的来源。公开各目标之前完成对应原生验收。
- [x] 5.6 在 `hyf_win` 的实际交互用户下验收正式打包入口产出的 Windows 安装包及在线更新。先核对当前系统安装的来源、组件记录、Home 和目标工作区。旧安装缺少首版组件协议时，先经完整 EXE 建立基线，再由真实桌面更新入口增量升至下一固定候选。用客户端与下载源证据核对实际获取的组件和传输字节，确认相同环境没有下载和重解包，目标版本已在原 Home 打开既有会话。真实安装前先在隔离环境验证失败和恢复路径；发现缺陷时修复、重新打包并复验受影响路径，保留两端候选、安装日志、当前版本与数据核验结果。

- [x] 5.7 在原生 Windows 从仍驻留托盘的旧版执行交互式离线升级，核对用户确认、桌面与后台自动退出，以及拒绝关闭时可重试或取消并保留旧安装。
  - `hyf_win` 已从驻留托盘的 0.0.46 交互升级到 0.0.47。确认前两个旧进程存活，确认后均退出，安装器返回 0，登记和 Gateway 已切换。使用相同 0.0.47 候选复验拒绝关闭：实际 Workbench 触发 `beforeunload`，原桌面、Gateway 及安装登记保留。解除拒绝后从原生对话框点「重试」，原服务组退出，新安装登记提交，安装器返回 0，新 Gateway 就绪。原件为 `out/tests/temp/2026/12/05/openspec_completion/artifacts/` 中的 `windows-offline-interactive-047-native-01.log` 和 `windows-offline-retry-complete-047-01.log`。
- [x] 5.8 在隔离的原生 Windows 安装两个带测试公钥的候选。通过实际「帮助 → 检查更新」触发检查，核对标题栏真实进度、错钥拒绝及正确签名后退出安装。记录旧服务实际释放、新版就绪、原会话可读和已结算更新缓存回收。不覆盖用户在用安装。
  - 隔离 Windows VM 中，真实桌面拒绝错钥，随后从签名渠道发现 0.0.83 并显示传输进度。完成原生确认后，安装器已启动 0.0.83 替换事务，后台停止返回 1，回滚并重新启动 0.0.82。未达到新版就绪以及缓存回收的条件。原始证据见 `windows-native-confirm-install-r19.png` 和 `windows-native-install-log-r29.txt`。
  - 修复后从同一隔离安装的 0.0.82 在线升至 0.0.84，候选提交 `1bc0bea5a9dbfca46d1e64ec48d746e14759851a`。从「帮助 → 检查更新」触发并观察标题栏进度，点击退出并安装，完成原生确认。事务 `9fcb5dae-7d0e-48d6-b7c3-34213ba85db1` 提交并显示成功。原有 16 个安装进程均已退出，新 Launcher 为 0.0.84，Gateway 重新就绪，原会话在同一 Home 打开，下载缓存为空。证据见 `windows-native-online-084/` 中的 `download.log`、`transaction-trial.log`、`after-install.json` 和 `retained-session.png`。
- [x] 5.9 用本地签名渠道覆盖 Chromium 或 Node.js 单项升级。核对实际传输和解包清单、未变化组件仍为原安装内容，以及实际运行时加载的版本与目标签名清单一致。用定向用例补齐另一项及版本相同但内容变化的选择判断。
  - 同次原生升级将 Node.js 从 22.17.0 换为 22.17.1，ABI 127。新 Launcher 进程使用该已安装 Node，二进制摘要匹配签名归档。Chromium 1228、Python 和 Python 依赖沿用旧安装。前后记录的保留组件摘要一致，保留的 Chromium 和 Python 可执行文件摘要与签名归档一致。HTTP 源只传输了应用、桌面、Node、Workbench 和执行器，共 407687029 字节。证据见 `windows-native-origin-084.log` 和 `windows-native-online-084/manifest-compare.json`。
  - 本地签名渠道分别验证 Node 和 Chromium 同版本、内容变更时只传输目标运行时组件与执行器，下载归档可按清单解包，原安装字节与未变化组件的归档保持一致。组件渠道和安装事务定向批次 3 通过（`windows-single-runtime.log`）。

## 6. Linux 与 Windows 后台自动更新

- [x] 6.1 复用签名组件发布入口为 Linux x64 GNU 建立可独立推进的渠道索引和平台包信任配置。沿原组件准备、实例准入、试启动和回滚实现定时更新，记录每 Home 与 npm 入口已启用的完整代，并使固定启动入口重启后继续选择该代。验证显式版本、关闭自动以及同一目标的显式更新动作。
  - Linux 平台包的固定版本和签名渠道验证通过，同一调度逻辑由真实 Launcher 使用。`start` 与 `restart` 均沿原 npm 入口选择已启用代，npm 清单切换仍由显式重启处理。真实签名包的重启和启用验收见 6.4。
  - 显式安装 0.0.80 后，原实例继续运行，显式重启才切换。关闭自动更新的 0.0.80 已运行 315.198 秒且未访问渠道，随后显式 `bkyd update` 实际访问同一签名渠道一次并返回 `current`。两次探针均通过，证据在 6.4 同目录的 `linux-explicit-version-evidence.json` 和 `verify-disabled-update.log`。
- [x] 6.2 用 Windows 共用安装事务实现按用户首次安装和更新。默认程序位置为 `%LOCALAPPDATA%\Programs\Backyard`，支持选择其他可写目录，折叠高级设置提供独立 Home。核对实际权限、当前位置登记、快捷方式和卸载。下载进 Home，解包和临时执行器放在实际安装盘；用原位替换、就绪及失败恢复完成免 UAC 安装。
  - 仅按用户安装的回归覆盖默认位置、Q 盘原位升级、系统目录及旧系统级登记拒绝，以及 Home 保留。真实 NSIS 模板通过编译，隔离 Wine 事务 322 条断言通过，提升令牌由测试替身提供。本次原生验证待 3.5。
  - 真实 NSIS 安装器在隔离 Wine 中通过 227 条断言（`windows-user-directories.RGTG6w.log`）。覆盖默认位置、带空格和中文的自定义程序目录与独立 Home、不可写目录、当前用户快捷方式与卸载、同版修复、空闲应用、忙时保留和事务回退。Restart Manager 和应用就绪由装具提供，Windows 实际权限及 UAC 边界仍需 6.5 验收。
  - Windows 隔离虚拟机的标准账户用原生 0.0.85（`8cecb535a`）完成默认目录首装及卸载。核对当前用户卸载登记、桌面与开始菜单快捷方式、默认 Home 和卸载后 Home 保留。向不可写的系统目录安装时以退出码 2 拒绝，目录和安装登记均未生成。见 `windows-native-user-qa/guest-default-result.json` 与 `run-unwritable.log`。自定义盘与原位更新留待 6.5。
  - 在线执行器在复制到实际安装盘的私有暂存时校验签名清单绑定的字节数及 SHA-256。归档校验完成后才交付解包或执行，消除复制后的一次整包重读。Node 和 Chromium 的签名渠道回归覆盖缓存中等长损坏与正确归档，组件发布和安装生命周期共 20 项通过（`windows-archive-transfer.I4yLSd.log`），Electron 类型检查通过（`windows-archive-typecheck.8I6VlB.log`）。
  - 原生标准账户从自定义 Q 盘原位更新成功，工作台仍使用独立的 C 盘 Home 和原会话，重新创建同位置的用户快捷方式。见 6.5 的成功事务。该验收使用当前用户登记。
- [x] 6.3 Windows 本机更新 owner 和 Linux Launcher 分别接入启动五分钟后及此后每小时的单次调度。后台准备和手动操作共用所有者。验证主动任务或文件占用时的等待、正常退出或允许切换后的应用、失败反馈与关闭自动更新。计时规则用受控时钟覆盖，原生验收至少观察一次真实定时触发。
  - 受控时钟核对首查五分钟、检查结算后一小时和停止期间不再重新调度。Launcher、组件和 Windows 维护批次 68 项通过（`component-schedule-stop.naqjJ6.log`）。真实 Gateway 双挂载验收覆盖忙时继续接单、所有 Backend 空闲后退出及释放旧实例（`update-idle-gateway.g8dBtN.log`）。Windows 签名刷新和安装预检 5 项通过（`windows-refresh-signed.xC5GaN.log`）。标准账户上已观察到真实定时准备和托盘退出后的成功应用，见 6.5。
- [x] 6.4 在隔离 Linux x64 GNU 用两个真实发行候选、npm 安装和独立签名渠道验收自动更新。仅推进渠道，观察后台请求、变化组件、试启动及自动启用。用原 npm 入口重新启动复核已启用代、实际 Gateway、工作台和原有会话，核实 npm 安装内容未变。另验收不适用签名与试启动失败时旧代保留。
  - 隔离容器从 npm 安装 0.0.79（`a5c7b2955`），签名渠道推进后自动启用 0.0.80（`b79603ad4`）。仅下载应用和 Workbench，共 122389067 字节，复用 Chromium、Node、Python 和 Python 依赖。原 npm 入口显式重启后仍运行 0.0.80，入口及平台包清单字节相同，原 Workspace 和会话可读。错误公钥在切换前被拒绝。单独 Home 注入 Workbench 就绪失败，显式更新返回失败并恢复 0.0.79，启用记录未提交；恢复页面文件后，关闭自动更新的实例仍可通过显式更新启用 0.0.80。完整运行退出 0，证据见 `out/tests/temp/2026/12/16/openspec_followthrough/artifacts/linux-fixed.0dUFot/` 下的 `linux-update-evidence.json` 和 `publish-and-verify-r3.log`。
- [x] 6.5 在原生 Windows 的非管理员账户用两个真实桌面候选及独立签名渠道验收默认首装和自定义盘静默更新。自定义程序和 Home 分开，从渠道自动下载，正常退出后无 UAC 原位应用；核对快捷方式、实际执行路径、原 Home、会话、下载与解包、原进程释放及新工作台就绪。覆盖不可写目录、可回退失败和 Home 保留，记录安装与事务日志。
  - 隔离 Windows 标准账户在 `Q:\Custom Programs\Backyard` 首装 0.0.85，并使用独立的 C 盘 Home。20:09:53 UTC 启动后，20:15:28 首次自动检查并下载 0.0.86，仅获取应用、桌面、Workbench 和执行器，共 374168443 字节。从托盘退出后，执行器在 Q 盘准备候选，未出现 UAC。旧 Backend 报告 ASGI 关闭完成，Gateway 仍未在 8 秒内等到整组退出。安装器中止替换并重启 0.0.85，原工作区和会话可读。证据见 `windows-native-user-qa/` 下的 `automatic-origin.log`、`guest-stop-trace.log`、`guest-trial-evidence.log` 和 `guest-recovered-session.json`。

  - 原生重试进入新版试启动。配置初始化失败后，候选桌面等待用户关闭错误弹窗，自动更新回滚也只等待其退出，Restart Manager 最终仍报告占用。见 `guest-trial-startup-error.mXzi1O.png` 和 `guest-trial-cutover.qugz33.ps1.log`。桌面现通过原事务回执报告试启动错误并退出，回滚复用安装退出请求。Electron 类型检查及安装装具 17 项通过，含实际 NSIS 编译和失败回执（`windows-trial-failure.mHSBOj.log`）。修复后升级仍待原生验证。

  - 试启动原始错误为旧 Gateway 代次仍在运行。Windows 现场记录的 PID 已由 `svchost.exe` 复用，其启动时间晚于原代次登记。启动预检与离线提交共用代次存活判定，保留对实际存活旧代的阻断。27 项定向测试通过（`gateway-reused-pid-r2.7Sv2hq.log`）。修复随隔离候选 0.0.87（`bd268ef8d`）构建，原生在线更新验收待完成。

  - 标准账户从 0.0.85 自动检查并下载签名候选 0.0.87，共 374170475 字节。从真实托盘退出后，事务 `38a6a844-63cd-4b44-b03a-b8975b97dfb3` 在 Q 盘解包，采样未见 UAC。Backend 在 22:16:19 UTC 记录 ASGI 完成，Gateway 仍在 8 秒整组退出期限内未收到确切退出，安装事务恢复 0.0.85。原 Home、快捷方式、工作区和既有会话经 Gateway 复验可读。证据见 `windows-native-user-qa/` 下的 `automatic-r87-origin.log`、`r87-gateway-shutdown-trace.log`、`r87-user-final-proof.json` 和 `guest-r87-runtime-restored.json`。

  - 原生复验沿用前次自动下载的签名归档。托盘退出后，事务 `94b83049-183b-44de-a188-ea7d42f69ec0` 在原 Q 盘安装目录提交 0.0.87，停写后旧 Backend 和监督进程均退出且返回 0。保留 Chromium、Node、Python 和 Python 依赖，下载缓存清空。新版工作区就绪请求为 `01a28113-0703-7fa1-8027-cd1cdff3cdd6`，原会话经 Gateway 读取并在真实工作台打开。证据见 `windows-native-user-qa/` 下的 `r87-resume-cutover.*.log`、`r87-native-committed-read.OKZXE8.ps1.log`、`r87-resume-final-verification.tGuxUr.json` 和 `r87-postcommit-second-taskbar.png`。
  - 自动安装成功后只写原事务日志，显式安装保留完成提示。真实 NSIS 编译及 Wine 事务回归通过 226 条断言（`windows-no-auto-success-dialog.1mVB2a.log`）。在隔离源码中恢复无条件完成提示后，同一用例在自动安装已提交时因触发旧提示而失败（`windows-auto-success-dialog-mutation.8hPNFb.log`）。这处提示改动的复验范围为 NSIS 和 Wine。原生机器级 0.0.82→0.0.84 的实际安装、就绪与组件复用另见 `out/tests/temp/2026/12/15/eligible-openspec/artifacts/windows-native-online-084/`。

## 后续公开发行

- 首批公开发布仍是独立授权的实际操作。核对构建矩阵、npm 主包声明和注册表产物目标一致，在受控任务中公布同候选的 GitHub 与 npm 产物。
- 补齐 Linux 独立桌面安装器，使用 Linux runner 构建和验证安装、启动、升级、卸载及数据保留。在该产物通过验收前，Linux 桌面归档如发布则按归档标注。
- macOS arm64 / x64 在后续版本分别完成原生打包、系统签名、重定位及与任务 5.3 等效的验收，再加入公开发布矩阵和该版本的 npm 平台依赖。这些任务独立于本次 Windows 和 Linux 的候选验收。

## 7. 正式更新源与内网镜像

- [x] 7.1 Windows 桌面本机设置可保存及恢复下载地址，保留原公钥、渠道和防降级记录。覆盖换源后的合法下载、旧序号拒绝和 Windows 下载期间的变更互斥。
- [x] 7.2 GitHub 发布为 Windows 桌面版准备签名索引及附件，经 Draft 完成后公开。验签后下载使用固定版本标签。
- [x] 7.3 固定 release 工作区提供 Windows 桌面内网镜像入口。隔离验证原签名字节、完整包切换和旧完整包清理。
- [ ] 7.4 首个带组件附件的正式 GitHub Release 发布后，通过实际地址运行镜像，并从正式 Windows 安装验证恢复默认地址、跨源检查和安装。当前 GitHub Latest 接口返回 404。

- [x] 7.5 两个平台的 npm 组件经 registry 分发。Linux 由内置 npm CLI 检查 `latest`，验证签名和序号并复用未变组件。使用隔离 registry 和真实 npm CLI 验证精确安装及准备，切换新版只取得变更组件。
- [ ] 7.6 从正式 Windows 原生候选复验 npm registry 首装和 `npm update` 后重启。

## 8. Insiders 与手动正式发布

- [x] 8.1 在同一打包入口生成独立 Insiders 安装身份、默认 Home、运行端口、npm 包和 Windows 更新信任。
- [x] 8.2 复用组件签名、npm 发布和镜像入口，核对同一候选的原生产物后准备 Insiders 源，显式选择时发布测试 npm 包。
- [x] 8.3 正式 GitHub 工作流从 `main` 按人工指定的 SHA 创建固定发布分支，两个原生构建和标签使用同一提交，沿受保护环境签发并发布。
- [ ] 8.4 使用实际 Windows Insiders 安装版、npm 测试包和内网镜像走完跨版本更新；从 GitHub 对已验收候选实际执行正式发布。
- [x] 8.5 正式工作流保留两平台打包产物，由托管 Ubuntu 签发。通过本地 Insiders 入口复验末尾桌面组件签发失败后保留原始包和原镜像，且可复用已构建产物完成签发。
