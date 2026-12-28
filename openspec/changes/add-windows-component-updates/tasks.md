> 第 1 至 8 节记录原交付范围和已执行验收。按用户要求，本轮跳过 7.4、7.6、8.4 的正式发布验收，保留隔离实测证据，跳过项不计入通过数。正式发布仍需另行授权。涉及 Windows 原位替换、NSIS 在线执行器、Web 入口限制、业务预检及就绪回执的已勾选项只代表当时的实现。新合同的实施和验收以第 9 至 14 节为准，历史证据不计入新验收。

> 本轮 Windows 更新仅验收 Insiders。近期没有普通版发行，按用户要求取消 15.6 的普通版线上验收，不计为通过，也不阻塞本变更归档。保留普通版的产品合同和已有隔离测试记录。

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

- [x] 1.7 复用现有 Windows Insiders 发行物和原平台装具。用自动化用例核对宿主合同不匹配时拒绝装配、SDK 摘要变化时准备缓存失效及未变化依赖复用。在隔离安装中补验重定位、切换和回退后实际加载的插件及 SDK 来源。无需为已核实的制品配套关系重新打包，不操作用户在用实例。
  - `hyf_win` 只读核对 Insiders 1.0.17 至 1.0.23 共七份版本目录。逐版比较开发工具归档中的 77 个 Node SDK JS 文件、MCP stdio 归档中的 57 个 Python SDK 及协议源码文件与同版应用，均无缺失或差异。两种 SDK 的包版本均为 0.0.61，制品按内容区分。1.0.20 和 1.0.21 的两种 SDK 及对应插件归档摘要分别相同，不能单凭摘要相同推断构建缓存命中。
  - 安装登记为 1.0.17 → 1.0.18，当前三个开发工具服务均从 `0.1.1+bundle.0a2a8627377991d11574d9172efceb09` 启动，已安装的 77 个 JS 文件与插件归档一致。1.0.19 至 1.0.23 只作制品对照，未计为已启用版本。未用静态比对替代回退后的运行验证。
  - 2026-12-26 在 `hyf_win` 用两版真实 SDK 按旧、旧、新、旧的顺序分别装配开发工具和 MCP stdio。两种缓存的目录数均为 1、1、2、2，重复装配与回退命中原缓存文件，切换摘要后另行准备，`ws`、`anyio` 抽查文件内容保持一致。插件安装、依赖与包管理单测 83 项通过。Launcher 与 SDK 回归 9 项通过，见 `launcher-sdk-final.log`。
  - 将包含两代清单、插件归档和解释器的隔离安装移到新路径，以 Launcher 安装选择和独立 Home 验证 1.0.17 → 1.0.18 → 1.0.17。用同代发行宿主安装插件，Team 合同 1 通过，改成 2 被拒且库存为空。逐次用新进程解析终端输入并加载 MCP bridge，Node 和 Python SDK 均来自所选插件目录，协议文件摘要随切换改变，回退后路径和摘要均恢复。MCP 为显式装入的随包归档。本项只验插件加载，未重装桌面或修改用户安装登记。见 `out/tests/temp/2026/12/26/insiders-plugin-acceptance/artifacts/` 下的 `plugins.log`、`win-cache.log`、`win-load-4.log`。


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
- [x] 3.5 在原生 Windows 核对帮助菜单、管理菜单、标题栏和托盘。覆盖后台查到最新版、手动检查只在发起入口提示且重开窗口不重放、准备好后无需弹窗即可从更新入口重启。完成更新并读取既有会话，覆盖旧系统级安装的离线提示。
  - `win-h-current.oDdS.log` 在两个原生工作台中仅操作窗口收到最新版提示。`win-h-reopen.wTWl.log` 确认新窗口未重放，准备后直接重启及会话复验见 11.1。
  - `win-tray-native.NqYj.log` 在 hyf_win 的交互用户下用随包 Electron 创建真实 Tray 与 Menu。用菜单项的 click 驱动真实控制器并拦截系统消息框。1.0.19 后台和手动检查均返回当前版本，两名观察者只收 checking/idle，托盘手动操作仅一次提示，晚订阅零重放。无用户安装登记的视图和托盘均提示先手动卸载旧程序。
  - `update-suite-post.lbz8.log` 275 通过，包含无用户安装记录时直接打开更新视图，提示系统级旧版从 Windows 设置卸载并保留 Home。`electron-legacy.pkZl.log` 类型检查通过。
  - `win-mirror-f.dxB2.log` 记录 05:59:35 UTC 的定时请求，`win-c-autostatus.piRE.log` 和 `win-c-preparing.yRiJ.log` 分别记录检查及标题栏准备状态，两个阶段均无打开的对话框。
  - `win-c-help.N8Vd.log` 与 `win-c-manage.WkR5.log` 已在 Windows 实际菜单确认检查入口。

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

  - 原生重试进入新版试启动。配置初始化失败后，候选桌面等待用户关闭错误弹窗，自动更新回滚也只等待其退出，Restart Manager 最终仍报告占用。见 `guest-trial-startup-error.mXzi1O.png` 和 `guest-trial-cutover.qugz33.ps1.log`。桌面现通过原事务回执报告试启动错误并退出，回滚复用安装退出请求。Electron 类型检查及安装装具 17 项通过，含实际 NSIS 编译和失败回执（`windows-trial-failure.mHSBOj.log`）。修复后的原生切换证据见 11.1。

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
- **7.4 本轮跳过**　首个带组件附件的正式 GitHub Release 发布后，通过实际地址运行镜像，并从正式 Windows 安装验证恢复默认地址、跨源检查和安装。
  - `candidate-gh.mEGQ.log` 复查 GitHub Latest 返回 HTTP 404，`candidate-list.jjS7.log` 的发布登记为空。尚无经用户验收并获准发布的固定候选。

- [x] 7.5 两个平台的 npm 组件经 registry 分发。Linux 由内置 npm CLI 检查 `latest`，验证签名和序号并复用未变组件。使用隔离 registry 和真实 npm CLI 验证精确安装及准备，切换新版只取得变更组件。
- **7.6 本轮跳过**　从正式 Windows 原生候选复验 npm registry 首装和 `npm update` 后重启。
  - `hyf_win` 非提权用户在独立 npm prefix、Home 和回环 registry 上安装 Insiders 1.0.11，在旧进程 40116 运行时执行 `npm update -g` 升至 1.0.15。`win-npm-b-pinned.x8lv.log` 记录选用新版、运行旧版，重启后 `win-npm-final-d.Fp2v.log` 为 1.0.15 ready，`win-npm-verify-d.7BgO.log` 中 PID 8976 读取原会话 `ses_01a2a172d6c17753b016576d6d47e9c3`。`win-npm-stop-d.ifVh.log` 退出 0。仍缺正式候选。

## 8. Insiders 与手动正式发布

- [x] 8.1 在同一打包入口生成独立 Insiders 安装身份、默认 Home、运行端口、npm 包和 Windows 更新信任。
- [x] 8.2 复用组件签名、npm 发布和镜像入口，核对同一候选的原生产物后准备 Insiders 源，显式选择时发布测试 npm 包。
- [x] 8.3 正式 GitHub 工作流从 `main` 按人工指定的 SHA 创建固定发布分支，两个原生构建和标签使用同一提交，沿受保护环境签发并发布。
- **8.4 本轮跳过正式发布**　保留 Windows Insiders 安装版、npm 测试包和内网镜像的跨版本更新证据，未从 GitHub 执行正式发布。
  - Windows 独立 QA 安装与 npm 测试包已分别跨版，见 11.1 和 7.6。测试签名仅用于隔离镜像，正式发布未获授权。
- [x] 8.5 正式工作流保留两平台打包产物，由托管 Ubuntu 签发。通过本地 Insiders 入口复验末尾桌面组件签发失败后保留原始包和原镜像，且可复用已构建产物完成签发。
  - `ci-release-check.i85K.log` 本地 5 文件 51 项通过，覆盖打包入口、缓存、发布资产、失败重试和镜像。GitHub 发布命令使用测试替身，未发布。

## 9. 稳定入口与共用版本切换

- [x] 9.1 核对已验收发布来源、候选提交、安装协议和签名清单。明确旧布局进入新布局的完整包路径、协议不匹配提示与失败恢复，在缺少基线时使用隔离候选记录实验结果。
  - `bun run release:policy list` 无已验收来源。隔离 Linux npm A/B/C 为 `739b1c8fc`、`bef9a4388`、`0b49f56a3`，仅实验签名。Windows 安装记录 protocol 2，npm 选择随组件协议 1。无已验证来源的旧布局不在线覆盖，保留程序与 Home，需用支持该来源的完整包或卸载旧程序后按用户安装。
- [x] 9.2 把已有 Launcher 的组件准备、版本选择、互斥、提交和中断恢复收敛为共享实现。按原安装协议登记版本选择格式及所属 owner，区分 Windows 桌面与 Linux npm 的就绪条件。
  - 两端均使用 `installation-selection.mjs` 提交选择和记录拒绝。Windows 由安装互斥与 Electron 试启动回执结算，Linux 由 Launcher 准入锁、试启动进程和原址只读维护页结算。`update-suite.cPmP.log` 共 275 通过，Linux 提交两侧真实中断见 13.3，Windows 选择记录恢复见 9.4。
- [x] 9.3 Windows 在实际安装盘组装独立版本，复用不可变组件。让启动器、CLI、快捷方式、通知、诊断及卸载统一定位本机安装和已提交代，覆盖自定义盘、独立 Home、正式版与 Insiders。
  - `win-native-real.254M.log` 复现 Windows PowerShell 默认代码页破坏中文路径。`win-nsis-diag.cQbl.log` 另复现 nsExec 退出码 0 但标准输出为空。路径查询改用 UTF-8，安装器从私有临时目录独占新建的 UTF-16LE 回执读取当前代摘要。`win-digest-negative.poR7.log` 在 hyf_win 的「测试 Launcher」目录核对真实进程 PID、C 和 Node 入口，编译运行模板中的升级、卸载共用宏，两者定位同一代，缺少目标 Node 或预置有效旧回执均拒绝。此轮只执行版本定位，完整安装包验收见 9.5 的在先构建。
  - `win-t-remove.MTE5.log` 实测卸载 QAST01，核对快捷方式、程序文件、版本、暂存和 HKCU 卸载记录移除，Home 保留。`win-t-unmap.B0bH.log` 复核盘符目标及专属标识后撤销 Q 映射。同期 Insiders 仍在独立事务中。
  - `win-t-full.Uzqb.log` 安装 1.0.24（`7776ff9b2627`），`win-t-toast-link.EeRc.log` 触发一次真实通知后复核 QAST01 的 AppID、CLSID、快捷方式与 COM 命令行，两条均指向 `Q:\Custom Programs\Backyard QAST01\Backyard.exe`，保留托盘与显示窗口参数。
  - `win-s-full.Fnss.log`、`win-s-links.UVie.log` 和 `win-s-doctor.SwGL.log` 在同一台 Windows 的独立 stable 测试环境验证 1.0.23，安装于 `Q:\Custom Programs\Backyard QAST01`，Home 为 `.bkyd-qast01`。Q 是测试子目录的临时逻辑盘，机器只有一块物理盘。`win-s-toast-link.XpSn.log`、`win-s-toast-reg.r5Oe.log` 暴露 Electron 异步注册覆盖了快捷方式和 COM 启动路径。
  - `win-g-links.VU2A.log` 在同版修复后实读用户桌面、开始菜单与 Doctor 的快捷方式目标和参数，三个入口均在独立安装根，注册版本与提交版本同为 1.0.18。
  - `win-back-doctor.8ZkR.log` 在 1.0.17 → 1.0.14 后核对了同一 HKCU 卸载目录和版本、Doctor 和 CLI 两个入口。
  - `win-f-doctor.CJpb.log` 在故意提供错误环境 Home 时，`BackyardDoctor.exe` 与 `Backyard.exe doctor --json` 均识别安装登记的 QA Home 和已提交 1.0.17。早期实验 1.0.14 的切换进程未刷新卸载版本，现将此投影放在安装选择提交与中断恢复入口。
- [x] 9.4 由独立 Launcher 切换进程复用已有退出和占用检查，处理保存否决、任务忙、无锁、外来实例、并发切换及断电重入。用提交前后两处中断验证重复启动结果。
  - `win-watch.ucIc.log` 记录真实切换时旧桌面 33340 和两个业务监听均已释放，`win-watch.IZZO.log` 记录新桌面 27992。提交两侧中断分别在 Windows 选择层与 Linux 真实进程复测，见 13.3。
  - `win-native-test.fqpu.log` 在 hyf_win 运行 Windows 选择与恢复测试，6 通过。`busy-gateway.OwkY.log` 真实双挂载中另一工作区有活动任务时拒绝停机，两边均继续接单。任务完成后保留实时订阅仍可停机。
  - `launcher-recovery.eE2X.log` 用独立目录覆盖提交前、提交后、写入 pending 尚未发布试启动凭据、关闭请求中断、保存否决及重复恢复。`windows-next.aYIW.log` 覆盖无锁、异主、否决与持有进程。Windows 真实切换和故障回退见 11.1。
- [x] 9.5 将 Windows 在线切换迁出 NSIS。迁齐签名清单、打包、发布、内网镜像、下载预算和维护入口，移除专用在线执行器及原位切换分支，复验完整 EXE 首装、同版修复、升级和卸载。
  - `win-unicode-actual.SZjE.log` 复现 Electron 把 app.asar 当虚拟目录，导致 138 字节的变化预计下载 440 字节。按物理文件校验后，`win-digest-actual.9I6D.log` 的 1.0.2 → 1.0.3 小型签名样本只传输 Workbench，预计和实收均为 138 字节。损坏暂存文件再请求重启，停机前拒绝，原选择不变。
  - `desktop-package-before.bfsQ.log` 复现旧打包测试仍访问已移除的 executor。改为核对应用组件包含 Launcher 和实际生成的更新程序，`desktop-package-now.ulFa.log` 5 项通过。使用本机 NSIS 构建，Electron 下载和平台 bundle 为替身。
  - `win-t-stop.oBAT.log` 与 `win-t-remove.MTE5.log` 记录稳定入口退出后原生 NSIS 卸载 1.0.24 返回 0，保留独立 Home，配合首次安装、同版修复、升级完成完整包验收。
  - `win-repair-g.IGmC.log` 在原目录重新执行同一 1.0.18 完整包，保留 previous=1.0.14。`win-g-session.S7gd.log` 经 Gateway 41268 读到最初创建的同一会话。
  - `win-full-g.Vg6q.log` 记录原目录离线完整 EXE 从 1.0.14 升到 1.0.18，HKCU 登记同步，previous=1.0.14，pending 为空。
  - `hyf_win` 用户级隔离安装 `Backyard QA01A2`，自定义目录 `%LOCALAPPDATA%\bqa01` 和独立 Home `%USERPROFILE%\.bkyd-qa01a2`。修复重复扫描和长时间解包缺少进度导致的两处超时后，离线包 `3030294e5c70…` 首装 1.0.10（`6a7d16a939ca`）通过，见 `win-rebuild-a3.k907.log`、`win-setup-a3.rh5X.log`。
- [x] 9.6 按安装引用回收程序、组件和暂存。验证 A → B → C 只留 C 和 B，C 失败保留 B 和 A，回收避开在用资产；核对共享字节、峰值空间和下载缓存清理。
  - `win-k-assets.VjCM.log`、`win-k-used.R5Fy.log` 确认失败后只有 1.0.21 与 1.0.20 两个版本目录，Node 硬链接数从 3 降到 2。保留这一计划可重试的 210,762,781 字节归档与描述，未提交失败候选。成功提交清空下载缓存见 1.0.17。卸载后已移除本次测试归档。
  - `win-k-peak2.ham8.log` 记录 1.0.20、1.0.21 和准备中的 1.0.22 同时存在，Node 三个硬链接。按组件内容去重计 3,660,717,719 字节，加归档和计划共 3,871,480,500 字节。该数值为准备末期的内容字节，不含 NTFS 元数据和分配取整。
  - `win-f-cache.hk7j.log` 记录 1.0.10 → 1.0.14 → 1.0.17 后只剩后两代，下载缓存 0，Node 硬链接数 2，本次新增 713717429 字节，共享 1519543350 字节。失败场景的保留与回收见 1.0.22 记录。
  - `win-c-assets.P3sc.log` 记录 1.0.10 → 1.0.14 的新增 713714643 字节，下载 210740539 字节，复用 1519543350 字节，Node 硬链接数 2。此版提交后仍有一份下载缓存，调整为清理完成再销毁试启动窗口。`update-suite-recheck.OZGs.log` 覆盖下载前空间不足时零归档请求、缓存命中及安装盘复核。

## 10. 桌面试启动、持续更新与用户回退

- [x] 10.1 从真实 Workbench 复用「软件更新」页和受信 IPC，在试启动中验证本机更新入口、版本、来源与状态。禁止连接业务后台、迁移、恢复业务标签、改写用户视图或请求发布源。覆盖断网、未设置镜像和无工作区。
  - `win-trial-g.ndiz.log` 使用随包 Electron、preload、实际维护页与只读 Launcher，1.0.18 试启 PID 42708 成功，Home 内无业务配置或状态。`win-f-offline.ouHP.log` 在三个组件下载后关闭源。
  - `win-a-check.l3wi.log` 留存未配置更新源和未初始化工作区时的真实试启动回执，PID 16224，事务 `0958fb3a-7d5d-4c87-a868-9273a0d59a26`。静默安装结算后无业务端口。普通启动另由 `win-a-open.iuTn.log`、`win-cdp.Cfib.log` 和 `win-a-page2.q03o.log` 核对原生工作台与更新页。
- [x] 10.2 将桌面试启动回执绑定原用户、Home、安装、事务、目标清单和实际进程。验证白屏、桥损坏、页面不可用、超时与错误回执均无法提交，候选退出后恢复原版。
  - `win-trial-h.0HSh.log` 在 1.0.19 复验先读 Launcher 再开维护页，真实启动 13.486 秒，损坏的 Launcher 在 2.198 秒内退出 1，安装选择不变。
  - `win-trial-g.ndiz.log` 在 1.0.18 实际进程验证错误回执无法提交，更新入口损坏、缺页、断桥和白屏全部退出 1，保留原选择。`win-bind-again.KPy6.log` 10 通过，包含 Home、回执路径、清单和索引身份替换被拒绝。
  - `win-trials.34hr.log` 在独立解包目录运行实际 Windows Electron。正常回执 PID 39040，缺页 PID 28600 退出 1，断桥及白屏 PID 42764、14988 均在约 76 秒退出 1，失败后原选择仍为 1.0.10。上述故障注入单独检验试启动，不替代 11.1 的完整签名切换。
- [x] 10.3 准备阶段不运行迁移，正向切换在停写后、提交前执行完整只读预检，拒绝不完整结果。移除首次迁移写入标志及业务就绪门槛。提交后再进入普通启动，保留业务 owner 的版本核对、备份、按需迁移及原诊断。
  - `win-setup-a3.rh5X.log`、`win-a-check.l3wi.log` 验证未初始化 Home 的桌面先提交，普通启动后再经 Gateway 建立会话。`backend.0XeB.log` 验证迁移入口，`win-transaction.qhsD.log` 10 通过，离线包在提交前保留原更新信任。
- [x] 10.4 在原更新页区分当前程序、后台状态和实际错误。实现重试后台及连接恢复，核对多个窗口并发重试、后台从未启动、迁移中断后仍能换源和安装修复版。
  - `win-t-failed.WuAX.log` 使用未完成迁移复现冷启动故障。`win-t-dual-retry.XGCy.log` 双窗口同时重试；`win-t-connection.d3Nz.log` 一次 Gateway 启动、一次工作区启动和两条 WS 连接。`win-t-recovered2.rqs9.log` 两个原窗口重读目录均 200，`win-t-old.c71L.log` 原会话可读，`win-t-new.QhUX.log` 新建一次，`win-t-lists.eNR1.log` 两个原窗口的会话树均从一条同步为两条。
  - `win-h-ready-i4.nsfL.log`、`win-h-click-i` 在迁移故障下准备并触发重启，`win-h-to-i.Z9hH.log` 提交 1.0.20。独立的中断恢复测试 `win-s-dual-retry`、`win-s-recovered`、`win-s-read` 暴露后端可读、窗口仍停在首次错误的问题，已接入后台恢复事件重读导航。
  - `win-h-page.88cd.log`、`win-h-missing.Al4F.log` 在无可用业务后台时仍显示实际 SQL 错误。`win-h-retry-main.rdEC.log` 两个原生窗口同时重试，`win-h-pre-dual` 与 `win-h-retry-count.IK5j.log` 记录只多一份备份，原库未改。`win-h-sources.CG2o.log` 从故障页面切换回环镜像地址并恢复。
- [x] 10.5 允许在原更新页确认回退上一版。由原 owner 提供兼容结果，停写后复核，覆盖兼容、延迟迁移、升级后新增数据、迁移未完成和兼容性未知。验证只切程序、回退试启动失败恢复当前版。
  - `ci-launcher.ZESE.log` 3 文件 21 项通过，`ci-launcher-types.v90C.log` Electron 类型检查通过。桌面更新和回退共用同一 Launcher 调用。`win-digest-sync.4Lcb.log` 的隔离快照 `13e652d29b69` 在 hyf_win 用 Electron 45.1.0 的 Node 模式、真实 C 入口及随版 worker 复验。回退 1.0.2 → 1.0.1 的两阶段身份一致，缺启动器时返回 ENOENT，注入 worker 故障时读到原错误，两次均恢复原状态（`win-digest-negative.poR7.log`）。完整 GUI 切换使用下列在先构建。
  - `win-t-rollback.c6Ha.log` 从软件更新确认回退；`win-t-prevent.6Ozs.log` 在已进入回退事务后临时独占上一版试启动脚本，收到 EBUSY，文件摘要不变。`win-t-postrollback.EdYj.log` 仍为 1.0.24、上一版 1.0.23，桌面 PID 14116。`win-t-retained0.9xYw.log`、`win-t-older.RDoN.log` 从自动恢复的 Gateway 9732 分别读到升级后的新会话和原会话。未知版本见 11.2，未完成迁移见 13.3，延迟历史由原 `--rollback-check` 检查。
  - `win-f-rollback.c0go.log` 记录真实更新页确认操作，`win-back-c.SIlv.log` 记录断网回退提交 `3ff72e53-a49c-4982-a964-27718c461235`，上一版本已清空。`win-back-session.VCFc.log` 从新 Gateway 28256 读到原会话，`win-back-stop.oYg9.log` 停止后端口已释放。
- [x] 10.6 回退或试启动失败后跳过同一目标的自动重装，验证显式重试、后续更高发布、旧索引拒绝和换源后的防降级记录。
  - `npm-skip.w5ZI.log` 回退 1.0.19 至 1.0.17 后，真实五分钟定时检查跳过 1.0.19，没有传输组件。切换镜像至 1.0.20 后传输 121465098 字节并启用。首次读取会话超过探针 8 秒上限；`npm-blocked-fixed.2yhu.log` 复验 1.0.20 冷开和更高版 1.0.21，工作区就绪后原会话可读。`update-suite-recheck.OZGs.log` 覆盖显式重试、换源保留序号、同序冲突及降级拒绝。

## 11. 新方案验收与旧链路清理

- [x] 11.1 在隔离 Windows 从原生打包的连续三个签名候选实测手动及定时切换、断网试启动、失败自动回退和从「软件更新」离线手动回退。记录候选、实际路径、共享组件、下载与落盘字节以及进程退出证据。
  - `win-k-restored1.p5b7.log` 记录目标失败后 1.0.21 自动恢复，桌面 24256、Gateway 22476、Backend 26040。`win-k-old.vRnf.log` 和 `win-k-extra.nbaQ.log` 在镜像关闭后读取两条会话。`win-k-intact.l933.log` 校验 v5 数据和原备份。`win-j-final-stop.pk0k.log`、`win-j-remove.heRH.log` 与 `win-post-clean.SLU1.log` 证明两套测试安装均正常退出、卸载，未留 QA 监听、程序、计划任务或卸载登记。
  - `win-sign-k.DigA.log` 签发 1.0.22（`e48a7d23a37b`），`win-j-ready-k4.trcC.log` 确认 210,743,034 字节更新已准备，`win-k-source-off.1X9O.log` 关闭镜像。故意破坏维护页试启动入口，`win-j-to-k.Euh0.log` 观察到待定 1.0.22 后报「试启动页面未提交更新入口回执」，观察命令按预期退出 1。当前和上一版保持 1.0.21 与 1.0.20。
  - 同一隔离安装 1.0.17 → 1.0.14 断网回退后确认原会话、后台与登记，见 10.5。
  - `win-c-ready.WRST.log` 自动准备 1.0.17（`ded39b057456`）完成时无弹窗，`win-restart-f.6y0z.log` 点击重启，`win-c-to-f.lJ72.log` 记录 `4ec047ab-de68-4972-98cd-11badeb6996b`。`win-f-cache.hk7j.log` 试启 PID 23136。业务启动早期 health 503，随后 `win-f-session-ready.5TbL.log` 从 Gateway 31516 读到原会话。
  - `win-ready-real.lcuX.log`、`win-offline-now.l8nv.log` 和 `win-restart-c.YJZ7.log` 记录在真实软件更新页点击重启前关闭镜像，事务 `268d0676-34ca-475b-92c2-4bc1ec1a2d5c` 的试启动 PID 为 39704，`win-session-c.iDnu.log` 记录 Gateway 32820 读取 `ses_01a2a14d441e70729a0583e519a968b0`。
  - 同机实验签名镜像仅监听回环，首装后通过实际 Gateway 创建对照会话（`win-fixture-a.wupB.log`）。1.0.14（`f3363a19ce35`）从 1.0.10 只下载应用、桌面应用和工作台，三个归档合计 210740539 字节（`win-sign-c.Ino3.log`、`win-phase.8x7X.log`）。此为下载证据，未据此判定切换通过。
- [x] 11.2 在隔离数据上复现缺失迁移和中间步骤失败，从故障桌面安装修复版并继续升级。另验已提交错误通过后续正向迁移修复，现有对话、升级后新增写入及备份均可核对。
  - `win-j-no-step.RsTd.log` 独立复制 v5 数据，按两版真实 `--gateway-startup` 依次执行。缺少迁移的 1.0.20 拒绝，1.0.21 接受，副本摘要未变。实际故障桌面升级覆盖的是第 4 步执行中断，缺步拒绝与其分开验证。
  - `win-j-repaired.xLmH.log` 在 1.0.21（`0f503a1b72ef`）上核对迁移至 v5、`(1, repaired)` 与 `(2, later)`、v2/v4 备份及 quick_check。`win-j-prev-check.Fwja.log` 调用 1.0.20 的原版只读预检，因缺少第 5 步拒绝（current=5, supported=4）。`win-j-confirm.YY97.log`、`win-j-extra.ymj9.log` 分别从 Gateway 读回原对话及升级后的写入。
  - `win-i-db` 验证修正版 1.0.20（`01ebc423173f`）从 v2 迁至 v4，保留 v2 备份。`win-i-old.nJGw.log` 读原会话，`win-i-new.Yard.log` 新建 `ses_01a2a1c3b4ee73738c88c65e8f71defd`，`win-i-later.yS1n.log` 在已提交错误行 `(1, bad)` 后添加 `(2, later)`。
  - `win-gr-to-h.Ro9G.log` 原生提交 1.0.19（`c00619e151d7`）后，实验迁移第 3 步建表、第 4 步引用缺失表，`win-h-after.up2M.log` 证明 v2 原库摘要一致、无实验表、quick_check 正常并生成 v2 备份。
  - `win-memory-baseline.PfbL.log` 在 1.0.18 正常业务停机时读取同一 QA Home，确认 `agent-memory.sqlite` 迁移账本为 1、2，quick_check 正常，未含实验表。
  - `startup-final.Zv7D.log` 配置升级与控制面鉴权 100 通过。`sql-repair.LNo9.log` 对临时 SQLite 运行实际迁移，覆盖中途失败与备份、已有错误提交后保留新增写入并正向修复。Windows 故障安装证据见本项。
- [x] 11.3 验证外部损坏的工作区显示业务错误且不阻断程序更新。健康样本仍在发行验收中通过 Gateway 打开工作区、读取权威目录和原有会话，核对实际工作台与工具可用性。
  - `win-i-to-j.tGyt.log` 在损坏时提交 1.0.21。`win-j-damage.xm2C.log` 校验损坏文件与原备份摘要均未改变。停机还原测试原件后，首次冷开后台未在 120 秒就绪，`win-j-runtime-start.Ary1.log` 通过该工作区的启动接口重试。`win-j-confirm.YY97.log` 和 `win-j-extra.ymj9.log` 验证真实工作台、权威目录、两条会话。`win-j-product.atbS.log` 通过 Gateway 打开浏览器工具，返回 running 和页面 ID。
  - `win-i-damage.QkZB.log` 在 QA 完全停机后保全 `workspace.sqlite`，放入损坏样本（SHA-256 前缀 `F2356BC27D9D`）。`win-i-err1.mS78.log` 桌面显示 `sqlite3.DatabaseError: file is not a database`，`win-i-begin-j.VSrt.log` 在同一窗口发起更新。
- [x] 11.4 用 npm 原生入口回归 Linux 的准备、试启动、服务就绪、恢复和回收，以及 Windows 后台 npm 更新。清理新流程已替代的调用和测试，更新已有架构与安装指引，执行 OpenSpec 严格校验。
  - `digest-regression.CLCl.log` 覆盖 33 个文件，282 通过，含实际 MinGW 与 NSIS 编译。`digest-types.33xG.log` Electron 类型检查通过。`win-digest-clean.1i7f.log` 和 `win-digest-status.vUYR.log` 确认本轮临时登记、测试目录、进程和探针脚本已清理，原 Gateway 仍在运行。
  - 双窗口恢复及通知修正后，`resume-types2.g66G.log`、`electron-toast2.cQCS.log` 类型检查和 `resume-build.0CIU.log` 全量构建通过，`resume-contrast.YCp9.log` 两组零告警。首轮遇到类型检查内存上限和 NSIS 图标用例超时，降低 Go 内存目标重跑类型检查，并单测图标和重跑整套。`resume-full.42jO.log` 32 个文件 275 通过。
  - Linux 原生 npm 的断网回退、实际试启动、原会话和回收见 12.5、13.1、13.3，Windows 后台 npm 首装、运行中更新与重启见 7.6。`update-suite-recheck.OZGs.log` 32 个文件 275 通过，`electron-final.RwdQ.log` 类型检查通过，`strict-final.DYKd.log` 严格校验通过。

## 12. Web 与桌面共享更新入口

- [x] 12.1 归并 Launcher 的定时、CLI、桌面和 Web 更新操作。按现有安装协议登记快照和回执格式，区分安装目标、操作身份、真实进度、启用版本、后台就绪和失败原因，核对并发准入、重启续读及过期动作拒绝。
  - `npm-race.Quui.log` 中两次并发分别由两个 Chromium 页面发起、CLI 与两个页面发起。当次所有请求共享同一真实操作，每次只查一次 registry，旧操作拒绝。重启恢复见 13.3。
  - `desktop-identity.zA0a.log` Electron 类型检查及组件与代理回归 15 通过，核对桌面检查、准备与就绪身份一致，已建立连接的 Gateway 停止监听后代理回报连接拒绝。
- [x] 12.2 让 Linux npm 在配置初始化前建立更新能力。沿用原实例锁和控制通道，在配置失败、Gateway 启动失败或意外退出时接管原回环地址。实现维护状态诊断、停止、后台重试和端口交还。正常运行保留 Gateway 直连。
  - 隔离 npm 安装通过 Chromium 在 Gateway 被终止和配置初始化中断后访问原地址，分别验证重试成功与持续失败、doctor、stop 和监听释放。证据在 `out/tests/temp/2026/12/23/update_launcher/artifacts/npm-first.{m6ts,RSiF}.log`。
- [x] 12.3 正常和维护模式复用同源安装更新协议、本机凭据规则与请求 ID。接入正常实时观察和断连后的有界补读。验证无凭据、跨源、联邦、端口冲突、凭据损坏和跨安装请求均无法越权。
  - `tests/unit/gateway/test_control_plane_auth.py` 10 通过，`packages/launcher/src/gateway/maintenance.test.mjs` 21 个断言通过，覆盖回环地址、同源与路由隔离、联邦凭据、端口冲突、损坏凭据、非法试启动写入、API 503 与响应身份。真实正常与故障入口均拒绝无本机凭据和跨来源请求。
- [x] 12.4 将桌面和 Web 的「软件更新」视图、菜单及状态统一，按宿主能力提供动作。Linux 随包交付可独立加载的维护页，移除单独的 Linux 更新交互和轮询逻辑。验证 npm 来源展示不泄漏凭据，Web 无桌面安装权限。
  - `contrast-identity.QLfz.log` 验证共享桌面与维护页、取消和来源编辑、脱敏与主题，16 和 19 项文字均无警告。Web 更新请求受同源授权与 npm 入口限制。`win-c-help.N8Vd.log`、`win-c-manage.WkR5.log` 核对实际帮助、管理菜单，桌面保留原生更新操作和设置入口。
- [x] 12.5 Linux npm 用目标维护页与已认证只读状态取代切换时的业务就绪判据。清理切换中的迁移预检和写入标志，提交后走原业务启动链，保留真实业务健康诊断和发行验收。复用上一版保留、兼容性核验、回退及防重复安装规则。
  - `npm-autoc.jIhc.log` 通过。清空 npm 缓存并切断测试源后，真实 Workbench 确认 1.0.12 → 1.0.11，原会话和回退前新增会话均可读取，上一版入口清空。候选维护资源、目标身份、提交前后重入及撤销版本跳过见 `launcher-retest.iyN7.log`。回退启动预检与延迟迁移覆盖见 `backend.0XeB.log`。

## 13. Linux npm Web 恢复验收

- [x] 13.1 用真实 npm、隔离签名渠道及三个固定候选，复现配置迁移失败、Gateway 未启动与意外退出。从无缓存浏览器访问原地址，验证故障提示、后台重试、连续失败、安装修复版、原会话及新增数据读取。覆盖无浏览器和 `--no-open` 时的定时更新。
  - 隔离 npm A → B → C 的维护页安装修复版后，`npm-first.b3oR.log` 记录到已启用 1.0.11，首轮页面补读提前耗尽。重新打开原地址的 `npm-first.2vbj.log` 确认同一会话可见、完整 URL 与 history 不变、新建成功、仅保留 B/C。修正后的自动返回见 13.4。
  - 同一 registry 复测 `npm-autoc.hdXl.log` 通过。无浏览器、`--no-open` 的 1.0.11 → 1.0.13（`f4c1b53a9`）仅一次版本查询，传输 121464655 字节。候选先提交，业务故障后原址仍可安装 1.0.14（`96db940c4`）。恢复及读写见 13.4。
- [x] 13.2 两个独立浏览器并发观察、点击、关闭和重连，核对只执行一次检查与下载、忙时阻止切换、空闲无轮询、断连不重发、恢复订阅及未保存内容保护。复验原生桌面和 Web 菜单、明暗主题、窄屏、键盘及对比度。
  - `npm-menu-key.orwF.log` 实测长错误在 360 px 窗口溢出。`npm-menu-stop.P4re.log` 使用修正后工作台资源通过 Alt+H 进入更新页，内容宽度与可用宽度均为 322 px，Tab、Escape 正常。`wrap-types.rqLV.log`、`wrap-build.XWAO.log` 和 `contrast-wrap.ly2K.log` 通过，两种界面分别 16、19 项零告警。Windows 原生入口见 3.5。
  - `update-narrow-retry.eYq0.log` 在 Chromium 320 px 视口以 Tab、Enter 和空格操作取消、回退确认及编辑来源，两种配色均无横向溢出。`workbench-go.AucJ.log`、`workbench-newconfirm.TPOD.log` 和 `contrast-confirm.6gee.log` 通过真实类型检查、完整构建与对比度检查（16、19 项，均无警告）。
  - `npm-draft.WD3j.log` 中两个独立 Chromium 空闲 6.5 秒无新增读取，关闭第二端后终止隔离 Gateway，首端只发一次重试并恢复订阅，Monaco 未保存正文仍在。`npm-race.Quui.log`、`busy-gateway.OwkY.log` 补并发、过期动作和忙时停机。
  - 实机 `win-checking.XHwp.log` 发现原版操作窗口等待 IPC 时停在「待检查」。修正后 `wb-type.P9hV.log`、`wb-build.pqAD.log` 和 `ui-regression.M7mE.log` 通过。Chromium 模拟长操作，验证检查中、取消下载、再次准备、重启及维护页重试，桌面视图与维护页分别判定 16、19 项文字对比度，零告警。
  - `npm-first.21N8.log` 两个独立上下文同时提交，返回同一操作 af084fb9-3f62-444b-a419-96bfec87cdf7，一端关闭不影响准备，仅一次版本检查。桌面入口核对见 3.5。
- [x] 13.3 验证候选维护资源损坏、错误回执与提交前后断电，分别从正常和维护模式恢复。断网清缓存后验证上一版回退、兼容性阻塞、跳过已撤销版本及更高发布恢复。核对正式版、Insiders、不同 Home 与 npm 入口互不影响，显式停止后无残留监听。
  - `linux-isolation.4ooO.log` 记录 stable 1.0.22 与 Insiders 1.0.21 分别查询各自 npm 包，同入口切换 Home、替换 npm 目录时相互隔离。另一实例 PID 及原会话不变，结束后端口与锁释放。定时跳过、更高版本恢复见 10.6。
  - `npm-blocked-fixed.2yhu.log` 在 1.0.21 启用后注入未结算的配置迁移，回退 1.0.20 被拒，原会话仍可读取，终止后锁和端口均已释放。`npm-blocked.mzM3.log` 最初暴露长堆栈截掉末尾原因，修复后回执中可读到「模型方案迁移尚未完成」。
  - 修复后 `npm-pin.xHPc.log` 证实 1.0.17 拒绝 1.0.18 后仅保留原代。`npm-power-before.GXdN.log`、`npm-power-after.eq49.log` 在 CLI 原子替换选择文件之前及之后分别向切换进程注入 SIGKILL。前者重开仍为 1.0.17 并显示中断，后者为 1.0.19（`d647e6a05`），上一版 1.0.17。两次均可读取同一会话，停止后端口和实例锁释放。该实验覆盖进程突然终止，不模拟物理断电丢失写缓存。
  - 正常模式拒绝维护资源损坏的 1.0.15（`94edeb8bd`），故障入口拒绝回执身份错误的 1.0.16（`897bef03b`）。`npm-autoc.ae7W.log`、`npm-autoc.BElG.log` 均确认当前 1.0.14、上一版 1.0.13 保持不变，记录跳过摘要，恢复后原会话可读，停止后端口和锁释放。两轮发现失效候选仍留在磁盘，补充回收与固定引用释放。
- [x] 13.4 用真实浏览器从首页书签和带查询参数、片段的会话深链接进入，覆盖故障冷开、刷新、重试失败及修复后原址重载。逐步核对完整 URL 和浏览历史，确认无需额外入口即可回到原会话，API 请求不会误收维护页。
  - `npm-first.21N8.log` 验证故障冷开、原址刷新和持续失败。修正后的 `npm-autoc.pJZl.log` 验证修复版自动回到原会话及完整 URL，附加的空闲第二标签无操作等待超时。按维护页空闲不轮询的合同，另用 `npm-autoc.QtUa.log` 实测两个独立 Chromium 上下文。首页重试成功后自动回到工作台，另一端点「刷新状态」回到对应会话，两处 history.length 均保持 2，查询参数与 #resume 保留。业务 API 503 返回 JSON，恢复后读取权威目录并新建会话成功。

## 14. 安装与更新的小文件开销

- [x] 14.1 在隔离 Windows 和 Linux 上固定相同输入与改造前源码，采集完整首装、健康同版修复、单组件损坏、仅工作台变化、无变化检查、重启与离线回退的适用基线。按设计分阶段记录耗时、文件操作、逻辑字节、峰值空间和并发峰值。1.0.6 → 1.0.7 的归档统计只作负载参考。
  - 基线为 `13e652d29b69` 的安装与组件源码。候选为根工作区修改版，NSIS 构建时 HEAD 为 `ed960e6cc`，最后计数时为 `8509a4c87`。原始数据在 `out/tests/temp/2026/12/23/update_launcher/artifacts/`，同名 .command、.source、.exit 记录调用、源码和退出码。使用隔离签名与目录，无正式发布。Windows 10.0.26300 x64、固定 NTFS 卷、Defender 实时保护开启、Node 22.14.0。Linux x64 6.8、ext4、Node 22.17.0。每轮使用新安装目录，未清系统页缓存。
- [x] 14.2 将 Windows 桌面与 Linux npm 的检查限制为签名、适用性及本机元数据判断。覆盖发现新版、当前已最新、定时和手动检查并发，确认独立检查不读取程序负载。准备发现损坏时验证增加的下载量、空间复核和实际进度。
  - `io-count-win2.xnbY.log` 中 Windows 发现新版对负载的打开次数从 1,008 降到 0，读取量从 1,024,229 B 降到 0，目录遍历从 25 降到 0。已最新也为零。签名与控制记录仍需读。等长改写一个依赖后，准备阶段保留已缓存工作台，只追加损坏依赖的归档，按实际归档及展开量重新检查空间并更新进度。定时、并发和来源切换见组件渠道回归。
- [x] 14.3 收敛完整包、在线更新及 npm 分片的归档验证与流式解包。对照原规范摘要，确保正常解包零额外整树读回。验证乱序、重复项、外链、跨卷、摘要错误、磁盘写满、取消和重试，限制同时打开的文件及内存。
  - 归档随流校验，每次只写一个文件，内容复核最多并发读 8 个。首装桌面 8 次归档流读取、npm 6 次，展开文件均无二次读取。`io-cross.ff0T.log` 实测跨设备缓存。组件分片用例覆盖乱序、越界链接、重复、截断、双摘要不符、注入 ENOSPC、取消和重新解包。
- [x] 14.4 按安装协议和组件布局版本实现独立根引用。迁齐 Launcher、Python 与工具子进程、工作台、Electron、诊断、修复和卸载的路径消费者。移除独立组件的递归复制和逐文件链接。比较两种规模的 Python 依赖，验证装配操作数只随根数变化，实测重定位、中文路径、跨盘 Home 及 ASAR。
  - `io-win-small.p7XS.log`、`io-final-small.Wg6w.log` 对比 50 和 1,000 个 1 KiB 依赖，装配均为 3 个目录引用，0 次文件复制。相邻文件的硬链接数固定为桌面 7、npm 5，原为 1,008、1,007。实际 Linux 发行组件重定位、Node、Python 子进程、原生扩展、工作台及 Chromium 见 `io-real2.Y90t.log`、`io-tool5.10fm.log`。Windows 的中文路径、Q 盘 Home 和 Python 子进程见 `io-windows-tools.nZ0j.log`。该次在试验目录启动 Chromium 遇到沙箱路径错误，移至用户目录后用 Playwright 验证三个路径均可加载页面，见 `io-playwright.gwXQ.log`。Electron 与 Node 的 ASAR 摘要一致。
- [x] 14.5 调整 NSIS 完整包的释放顺序，复用同一装配入口。在原生 Windows 验证首装、健康同版零组件释放、仅损坏一项时离线单项修复、跨版复用、稳定入口修复及失败恢复。核对上一版、在用组件和业务数据未被覆盖。
  - `io-ns-report3.iMrd.log` 记录故意拒绝试启动后仍选择 1.1.1，随后启用 1.1.2，保留 1.1.1。该次卸载失败，修复后 `io-complete.axB0.log` 三轮全部退出 0。移除稳定入口文件后同版修复，破坏 1 个依赖后只换对应根，跨版后复用修复过的依赖根，3 个对象增至 4 个。卸载未删除 Home 标记。随包引导 Node 单列。
- [x] 14.6 在准备、切换和回退中移除同一受控阶段内的重复扫描。验证健康复用组件在准备阶段至多读一遍，正常切换前至多再读一遍。注入等长改写且还原时间戳、目标路径重定向、断电重入、更新源变化和回退不兼容，核对停旧前拒绝及诊断。
  - 桌面冷、热准备各核对 1,008 个复用文件，切换前复核 1,009 个目标文件，回退独立复核 1,009 个。npm 复用内容也在准备时校验，切换或回退各复核 1,007 个。组件用例拒绝恢复时间戳的等长修改和目录越界。中断重入、回退兼容性和实际故障恢复见本次 Launcher 回归及 10–13 节的独立场景。中断注入不模拟磁盘掉电。
- [x] 14.7 验证组件引用与回收。覆盖 A → B → C、候选失败、旧代进程仍在、清空下载缓存后回退、npm 两个入口及卸载。核对运行中路径固定、共享内容只占一份、清理后无孤立组件，原 URL 维护入口与迁移隔离仍有效。
  - 组件集成用例覆盖两个 npm 入口、A → B → C、失败暂存、在用代、上一版、清空缓存后的校验和最终释放。回收前检查安装目录归属，重定向到另一安装的仓库会被拒绝，外部对象保留。原址维护页和业务迁移边界见第 12、13 节。本轮未向在用实例发布。清理隔离安装后 `io-win-clean.ufOW.log` 和 `io-end.nty4.log` 确认原 Gateway 仍运行。
- [x] 14.8 对纯 Python 模块归并做同负载对照。核对导入、资源、原生扩展、工具调用、文件数、安装和冷启动时间，据实决定采用或放弃，保留一种生产布局。
  - `io-zip.SBFX.log` 对照七个纯 Python 包。155 个文件合成 1 个 ZIP，外层归档由 585,116 B 变为 576,670 B。三次解包中位数 30.2 → 23.1 ms，独立解释器导入、证书读取、原生扩展及子进程合计中位数 1,426.4 → 1,618.1 ms，且 click.__file__ 不再对应普通文件。保留原生目录，不引入 ZIP 运行路径。
- [x] 14.9 使用 14.1 的固定负载复测 Windows 完整包与在线更新、Windows / Linux npm。每组同条件至少三次，分别报告冷、热下载缓存下的单次值和中位数，对照文件操作预算和用户等待时间；出现耗时回退时定位并复验。同步现有安装指引并严格校验 OpenSpec。使用隔离签名，沿用本轮正式发布豁免。
  - `io-closeout.QfRp.log` 中 34 个文件 288 项通过，含 NSIS 编译、Launcher、Electron 和签发测试。追加手动与定时同时检查只取一次渠道和清单的断言后，`io-concurrent.97Q7.log` 复跑 16 项通过。Electron 类型检查 `io-types-close.JFQw.log` 与 OpenSpec 严格校验 `io-strict.Cvmf.log` 均退出 0。安装指引见 `docs/architecture/runtime-distribution.md`。
  - Windows 离线包用真实 NSIS、Electron、ASAR 试启动装具和 1,000 个 1 KiB 文件，模拟 1.1.1 → 1.1.2。记录进程启动至返回，包含试启动和提交，无人工等待。旧版首轮安装器退出 0，测量脚本误查新布局目录、误用变量，修正后继续同次安装并核对结果。见 `io-old3.ajBL.log`、`io-old4.KX1N.log`、`io-old-prog6.agoI.log`、`io-old5.fdCG.log` 和 `io-complete.axB0.log`。
  - 在线与 npm 用两版同样文件集，仅改工作台正文。见 `io-count-win2.xnbY.log` 与 `io-count-linux.SWmz.log`。在线冷、热分别为空缓存及已缓存变化归档，统计检查、准备、装配、停旧前校验的分段耗时之和。npm 直接消费本地精确包，冷、热分别为新 Home 装配与同版已准备，均不含 registry 传输。在线及 npm 切换和回退只计目标复核，不含用户等待、进程启停和业务恢复。第 10 至 13 节另有实际启停和恢复验收。
  - 各阶段末按文件身份去重，逻辑占用最高采样值为桌面 1,064,977 B、Windows npm 1,033,887 B、Linux npm 1,033,777 B。该口径不含阶段内短时暂存峰值、文件系统块及外部下载源。文件操作为装具观测到的逻辑操作，不推算物理磁盘 I/O。完整 EXE 按端到端计时，内部文件操作由相同装配入口的分段装具独立计量。

下表均为毫秒。每列列出三次原始值，括号内为中位数。

| 入口与阶段 | 改造前 | 改造后 |
|---|---:|---:|
| 完整 EXE 首装 | 15489 / 16553 / 15625（15625） | 11543 / 13376 / 13751（13376） |
| 同版维护 | 19154 / 18298 / 18289（18298） | 10574 / 10501 / 9597（10501） |
| 损坏单项修复 | 20882 / 22590 / 21053（21053） | 12814 / 15093 / 15686（15093） |
| 仅工作台变化 | 17955 / 17114 / 20668（17955） | 9196 / 9641 / 10823（9641） |
| 桌面 发现新版 | 280.8 / 274.1 / 241.4（274.1） | 15.9 / 8.3 / 6.7（8.3） |
| 桌面 已最新 | 19.3 / 12.3 / 11.3（12.3） | 8.5 / 6.9 / 7.6（7.6） |
| 桌面 冷缓存更新 | 1329.1 / 1246.4 / 1235.4（1246.4） | 441.7 / 411 / 409.6（411） |
| 桌面 热缓存更新 | 1311.5 / 1241.2 / 1223.6（1241.2） | 430.4 / 400.5 / 415（415） |
| 桌面 损坏检查与补取 | 265.3 / 252.5 / 218.2（252.5） | 205.6 / 193.3 / 195.2（195.2） |
| 桌面 切换复核 | 214.1 / 217.2 / 215.5（215.5） | 194.7 / 189.5 / 191.3（191.3） |
| 桌面 回退复核 | 222.6 / 230.6 / 209.9（222.6） | 204.4 / 178.4 / 190.3（190.3） |
| Windows npm 冷装配 | 2761 / 2699.8 / 2684.6（2699.8） | 616.5 / 645.1 / 597.6（616.5） |
| Windows npm 同版已准备 | 2.1 / 2.1 / 2.3（2.1） | 1.9 / 2 / 2.2（2） |
| Windows npm 仅工作台变化 | 636.6 / 526.3 / 530.1（530.1） | 227.6 / 227.1 / 223.7（227.1） |
| Windows npm 切换复核 | 219.3 / 214.1 / 208（214.1） | 200 / 191.4 / 188.9（191.4） |
| Windows npm 回退复核 | 202.3 / 205 / 227.9（205） | 191 / 247 / 188.4（191） |
| Linux npm 冷装配 | 1814.7 / 1993.3 / 1902.1（1902.1） | 259.3 / 192.8 / 172.1（192.8） |
| Linux npm 同版已准备 | 3.6 / 4.4 / 3.1（3.6） | 4.8 / 4.7 / 3.5（4.7） |
| Linux npm 仅工作台变化 | 236.7 / 353.7 / 273.3（273.3） | 223.9 / 169.6 / 206.4（206.4） |
| Linux npm 切换复核 | 797 / 332.8 / 290.8（332.8） | 204.9 / 166.5 / 202.6（202.6） |
| Linux npm 回退复核 | 596.8 / 255.2 / 247.7（255.2） | 199.1 / 167.1 / 222.1（199.1） |

准备阶段单列时，桌面冷缓存由 14.3 增至 191.7 ms，热缓存由 2.7 增至 189.9 ms。原因是 1,008 个文件的复核从发现移到了准备。装配不再对已核对的文件重复扫描，耗时由 764.2 降至 26.1 ms。Linux npm 同版已准备的中位数多 1.1 ms，补测 `io-repeat.3mxN.log` 为 5.3 → 6.1 ms，仅增加安装根归属核对，无负载读写或目录遍历。保留该检查。

## 15. 固定 GitHub Windows 更新源

- [x] 15.1 让 Windows Launcher 从固定 Pages 地址发现索引，按认证后的版本从独立更新仓库下载，并验证现有镜像及 GitHub 固定版本的行为。
- [x] 15.2 用独立更新仓库发布组件并部署索引，验证旧目录和签名原件在过渡期继续可读。Pages 两条索引路径均返回 1.0.15 序号 18 的原字节。新版源码使用 1.0.14 的真实安装清单，从独立 Release 下载并校验三个变更组件，共 210751324 字节。Windows 原生 Electron 进程通过已有代理重复验证了同一批组件。18 项组件及发布回归通过。见 `out/tests/temp/2026/12/24/github-insiders-split/artifacts/`。
- [x] 15.3 验收 Windows Insiders 旧 Pages 路径过渡。结合实机安装登记、启动日志与桌面更新检查，核实同一安装和更新源下的版本变化、运行就绪、渠道索引、签名及组件下载来源。
  - 用户已人工验证 Insiders 自动升级可用。`hyf_win` 的 1.0.17 → 1.0.18 有提交回执，随后有面向更高版本的准备记录。日常升级无需重复验收，这些记录尚未证明经过旧 Pages 路径。
  - 已构建原生 1.0.16 Insiders 安装包。使用真实 1.0.12 安装清单，旧 Launcher 经旧 Pages 路径验签到 1.0.16，序号 19，变更组件合计 210,760,400 字节。当前 Launcher 从同一 Pages 源验签，资产定位到 `backyard-updates` 独立仓库的 `v1.0.16-insiders` Release。实时证据见 `out/tests/temp/2026/12/24/openspec-followthrough/artifacts/` 下的 `windows-legacy-launcher-live-pages.log` 和 `windows-current-launcher-live-pages.log`。
  - `hyf_win` 的原生覆盖安装回执确认 1.0.16 与提交 `05c4aac02`。覆盖安装回执见 `out/tests/temp/2026/12/24/windows-insiders-116-overwrite/artifacts/hyf-win-install-verification.log`。
  - 2026-12-26 用 1.0.12 与 1.0.16 的 Launcher 源码及真实签名清单在本地验证同一 Pages 根地址。两条旧路径返回相同的 1.0.16 索引（序号 19，有效至 2027-02-07 12:29:22 UTC）。从 Pages 实取 3 个变更组件共 210,760,400 字节，工作台组件首次超时后重试通过。将已验签的 1.0.16 清单及已接受序号写入隔离装具后，现行路径返回 1.0.23（序号 26），从独立仓库的 `v1.0.23-insiders` Release 实取 4 个变更组件共 430,449,326 字节。7 份归档的长度和 SHA-256 全部匹配。见 `out/tests/temp/2026/12/26/insiders-plugin-acceptance/artifacts/` 下的 `live-archives.log`、`retry-web.log`、`downloads-verified.log`。
  - 2026-12-26 复核 `hyf_win2`。NSIS 最后安装 1.0.12，卸载器与 Home 登记自 12 月 23 日未改，官方 Pages 地址自 12 月 24 日未改。12 月 25 日同一安装的 1.0.16、1.0.19 分别于 11:43:56、11:52:48 UTC 就绪，Gateway 均返回 200。两次启动的 Python 和 Node 目录摘要与签名清单一致。1.0.19 的线上索引与下一次部署前保存的索引均为序号 22，字节一致。当前 1.0.22 → 1.0.23 的提交与就绪回执匹配。
  - 在该机安装版 Electron 45.1.0 的 Node 模式下运行各发行提交的桌面更新检查代码，读取原更新源和信任根。用隔离的旧版安装清单检查，1.0.12 发现 1.0.16，1.0.16 发现现行 1.0.23。读取真实 1.0.23 安装时返回已是最新。另按当时签名的序号 19、22 重验，分别从旧 Pages 和独立仓库的 `v1.0.19-insiders` Release 下载 3 个组件，共 421,674,714 字节，长度与 SHA-256 均通过。旧 Pages 直连中断后，仅对测试进程启用机器已有代理再通过。
  - 证据见上述目录的 `win2-registration.log`、`win2-verified.log`、`win2-electron{12,16,23}.log`、`win2-16-archives-via-proxy.log` 和 `win2-19-archives.log`。旧事务回执已清理。用户确认按上述实机证据验收通过，免除旧版桌面连续升级复测。
- [x] 15.4 将 Windows x64 普通版及 Insiders 接入同一个默认 Pages 地址。按目标和已安装渠道发现索引，验签后固定到更新仓库的发行标签。保留自定义地址和内网镜像。
- [x] 15.5 更新 Pages 发布工作流，逐渠道保留现行索引和仍有效的 Insiders 过渡目录。隔离签名验证两个渠道轮流部署、拒绝较低序号和过渡索引到期清理。实取 1.0.15 的 Live Insiders 索引、清单和八个组件，按新工作流在本地装配并校验。更新仓库工作流提交为 `81db087e4b719bd2b8c577504b4de36b86bddaf2`。19 项组件和发布回归通过。
