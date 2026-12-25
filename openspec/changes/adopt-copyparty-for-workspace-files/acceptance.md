# 产品验收记录

这里记录当时的实现。当前跨端文件操作沿[连接级授权](../unify-gateway-connection-authorization/specs/remote-gateway-federation/spec.md)准入，传输和发布资格仍由原 owner 校验。

证据目录为 `out/tests/temp/2026/12/03/adopt-copyparty-implementation/artifacts/`。表中的运行名对应同目录下的 `.command`、`.log` 和 `.exit`。设备、文件身份、回执、WS 帧和截图库使用表中另列的路径。原型证据位于 `out/tests/temp/2026/12/02/adopt-copyparty-for-workspace-files/artifacts/`，用于对照 copyparty 的行为。

| 任务 | 已核实的产品行为 | 原始证据 |
| --- | --- | --- |
| 1.1 | 旧入口基线为 `b21eefedf9edcef19cdfa3a0179e433fe426d081`。同一份 2,097,161 字节文件在旧入口与新入口落盘 SHA-256 相同，各只生成一份受影响父目录快照。旧入口目录快照、接收、接收完成到发布耗时分别为 17.9 ms、64.3 ms、153.7 ms，新入口为 33.3 ms、3.001 s、153.0 ms。新入口接收包含 copyparty 冷启动。进程树物理写入增量约 6.43 MB 和 2.58 MB。保留阶段请求、读写计数与 RSS。 | `baseline-source.txt`、`bench-08` |
| 1.2 | 锁定 copyparty 1.20.28，保留 wheel 许可证，摘要与 `uv.lock` 一致。接收进程固定 loopback 和 `--no-fpool`，缺接收依赖时返回 503，原任务仍可取消。含冷启动修复的最终 Linux x64 候选在干净容器通过 npm 安装、迁址、正式 Launcher 启退和实际传输。Windows x64 原生快照 `972d61b1f94227d3b537d60fb0f48695ecd9f852`、`521d51756174a0aeb00d732d09fad7eeca439514` 均构建退出 0，生成 tgz、便携 ZIP 和运行时 NSIS EXE。用第一个快照的未改动 ZIP 在 Windows 11 实机的隔离端口完成 Workbench 初始化、握手、落盘核对和受管退出。用同一快照的 NSIS 在独立 Windows Server 2022 来宾安装，核对安装登记，使用已安装的 Launcher 启动 8014 并实际上传、核对正文和正常停止。 | `packaging-lock`、`receiver-unavailable-01`、`package-linux-build-cold-start-01`、`package-linux-verification-cold-start-01`、`package-linux-final-08-source.sha256`、`packaging-cold-start-source.sha256`、`package-windows-native-03`、`package-windows-native-04`、`package-windows-archive-smoke-09`、`package-windows-vm-nsis-install-01`、`package-windows-vm-nsis-live-01` |
| 1.3 | 三个独立 Gateway／Backend 实例通过实际 OpenSSH 连通。分片走备用线路仍能完成，伪造工作区和另一联邦主体返回 404，响应和代理使用同一请求 ID。两个工作区使用相同 operation ID 及同名文件各自发布不同内容，跨工作区 sender 返回 409，私有卷和伪造阶段路由访问被拒绝。移除一个工作区仅回收对应接收进程。慢流中撤销 `file_write` 后分片、握手和完成返回 403，恢复授权后可取消。联邦普通上传写附件目录返回 403，目标 Workspace 可通过原授权写入派生目录，原附件内容核对通过。 | `ssh-04`、`ssh-controls-05`、`workspace-isolation-03`、`ssh-revocation-896f7028/artifacts/revocation.json`、`ssh-attachment-boundary-7850c8f9/artifacts/attachment-boundary.json` |
| 2.1、2.4 | SIGTERM 和 SIGKILL 后按原任务重传缺片并校验整文件。已确认分片遭遇等长磁盘损坏时，完成返回 409，暂停且没有可见文件。恢复使用原任务。真实 Gateway 接收完成并返回 `queued` 后人为丢弃浏览器回执，发送端核对到同一任务已发布，两个观察端均显示终态，页面未误报上传失败。发布前外部同名文件保留原内容。同卷接管保持设备号和 inode，真实 tmpfs 验证跨设备路径。暂停等待发送端确认，取消只清理所属暂存。逐项重试保留已发布 inode。排他 rename 完成、持久步骤尚未更新时 SIGKILL Backend，重启识别原文件。进入发布前撤权无可见副作用。缩短期限的隔离试验通过重启回收，回执为 `transfer_expired`。 | `cutover-matrix-integrity-01`、`ready-thread-debug-01`、`ssh-observation-receipt-01`、`lost-receipt-f407e34f/artifacts/browser-evidence.json`、`cross-device-02`、`owner-faults-99c5255a/artifacts/owner-faults.json` |
| 2.2 | 两套独立工作区分别通过非回环 HTTP 和 HTTPS 的真实 Workbench 验证。文件选择、原生下载、GTK／X11 可信拖入及 X11 可信文件粘贴均通过。剪贴板只有普通文本时显示文件树行内提示，文件选择仍可用，期间无新增文件业务 HTTP 请求。原路径文字粘贴走原文件操作入口。 | `browser-empty-clipboard-04-http`、`browser-empty-clipboard-04-https`、`native-clipboard-1a1e6c84/http/system-file-inputs.json`、`native-clipboard-186ccb13/https/system-file-inputs.json`、`cutover-browser-05` |
| 2.3 | 同主机及跨真实 SSH 的服务器源复制通过原 owner 发布，保留嵌套路径和空目录。浏览器收到服务器源的 202 即关闭上下文，8 MiB 与 128 MiB 仍照常发布并匹配 SHA-256。Agent 通过统一任务入口取得真实回执，下载返回可供用户确认的稳定目标。 | `source-02`、`relay-budget-01`、`agent-native-download-backend-01` |
| 3.1 | 底部原生「文件传输」面板经过三个范围筛选、默认 24 px 折叠批次、窄窗口和明细独立滚动验证。观察端请求暂停，等待发送端确认。发送端关闭后，观察端断线恢复并重新选择原文件，最后发布成功。同名并发写入产生部分成功，失败条目可独立重试，保留先前发布的 inode。经真实 SSH 点击定位，目标端的系统文件管理器 PCManFM 打开正确目录，已核对窗口地址栏和截图。面板回执只展示逻辑路径。 | `ssh-controls-05`、`ssh-panel-reveal-03`、`panel-reveal-8619dab9/artifacts/browser-evidence.json`、`panel-reveal-8619dab9/artifacts/reveal-file-manager.png` |
| 3.2 | 浏览器观察到传输业务帧沿 `/api/gateway/realtime` 收发。恢复后系统下载文件名、内容均核对正确。实际产品下载绑定返回 206 和正确的 `Content-Range`，归档可解压且内容匹配。 | `ssh-controls-05`、`browser-system-files-03`、`cutover-final-03` |
| 4.1 | 原生文件区创建文件、目录、复制、路径粘贴和浏览器上传通过，成功路径没有补发父目录 GET。从旧 Git 源码真实生成已受理的 202，旧进程退出后用新端查询同一 ID，核对正文、目录快照和清理。定向用例覆盖编辑器 expected revision、原生外部根、Agent patch、下载 Range 与附件独立受理。 | `cutover-browser-05`、`legacy-upload-recover-01`、`legacy-accepted-upload.json`、`legacy-file-entries-01` |
| 4.2 | 两个独立 Chromium 上下文连接入口并观察远端任务。验证备用 SSH、单端控制、关闭任一端及断线恢复。观察端 11 秒业务 HTTP 为 51→51。单端与双端的等价上传握手 1→1、生产事件 6→6、SQLite 事件批读 12→12、目录观察 4→4。分屏后两个可见会话编辑器空闲 7 秒，业务 HTTP、Backend 健康、目录观察和 Gateway 完整诊断均零增量。另通过一次真实诊断请求验证计数器确实能捕获完整诊断。 | `ssh-controls-05`、`ssh-observation-diagnostics-02`、`diagnostics-verified-879e0cd3/artifacts/browser-evidence.json` |
| 4.3 | 对照旧入口量化写入与目录快照。分页覆盖游标续读、无关目录修改和原生路径；三项通过。排他发布保持同卷 inode，跨设备发布后全文件内容一致。真实 SSH 中继 128 MiB 样本按 40 ms 采样，目标／入口 Gateway RSS 增量约 0.34／0.49 MiB。8 MiB 冷样本约 1.6／2.0 MiB。两个样本均核对落盘摘要。 | `bench-08`、`retained-file-pagination-01`、`cross-device-02`、`relay-budget-760ea9f3/artifacts/relay-budget.json` |
| 4.4 | 真实 Gateway 集成回归覆盖分片继续、磁盘损坏与同名竞争。传输相关 Web 定向用例 23 项通过。Workbench 类型检查、Web 产品源码类型检查、最终 Web 构建、协议生成及定向 Ruff 通过。Workbench 上游为 `fc8954c90fe6dea1f4c411dd73fdfe5f1913b5ca`。 | `cutover-matrix-integrity-01`、`cutover-web-unit-03`、`cutover-ruff-closure-01`、`workbench-types-10`、`web-product-types-05`、`web-build-13`、`protocol-application-01` |

## 专项审查

按要求使用 GPT‑6 Luna、max 推理进行专项审查。结合审查补齐逐项重试、慢速分片的独立中继期限和传输中的活动授权检查，随后实测联邦撤权及再次授权后取消。浏览器 C 连接入口 Gateway B，再经授权 SSH 到目标 Gateway A。系统剥除客户端伪造的私有接收端头，授权中的主体、原工作区与任务所有权由现有边界分别核实。若联邦主体失去 `file_write`，其控制请求也会被拒绝。私有暂存仍受目标 Workspace owner 的到期回收管理。

## Windows 冷启动修复

原 Windows npm 产物完成安装和迁址，在首次握手等候 copyparty 8 秒后返回 503。同次运行中原 Backend 也超出自己的 8 秒关闭期限。接收进程日志当时为空。目标 Gateway 现在按工作区独立管理启动锁，以 30 秒为接收就绪期限，启动日志实时输出。Web 握手复用现有 60 秒文件操作等待期限。重新验证时人为延迟 copyparty 启动 16 秒，真实 Workbench 在非回环 HTTP 完成首次握手、发布和系统下载。重新跑过完整性集成回归、定向 Web 用例、类型检查、Workbench 构建和定向 Ruff。见 `package-windows-vm-runtime-verification-05`、`package-windows-copyparty-cold-start-02`、`browser-cold-receiver-01`、`cold-start-integrity-01`、`cutover-web-unit-cold-start-01`、`web-product-types-cold-start-01`、`workbench-types-cold-start-01`、`web-build-cold-start-01`、`cold-start-static-01`。

同一代码已重新通过两个工作区隔离、三 Gateway／OpenSSH 控制和双 Chromium 上下文共享观察。让一个工作区冷启动延迟 16 秒，另一个已就绪工作区在约 60 ms 内完成握手，两个工作区继续独立发布及回收。单端与双端依然各有 1 次握手、6 条任务事件、12 次事件批读、4 次目录观察。分屏空闲的对应计数均零增量。见 `workspace-isolation-cold-start-01`、`workspace-isolation-cold-concurrent-01`、`ssh-controls-cold-start-01`、`ssh-observation-cold-start-02` 和 `diagnostics-verified-47a30e84/artifacts/browser-evidence.json`。

运行时 NSIS 的标准卸载入口已在独立 Windows 来宾重新验证。安装登记与程序文件已移除，隔离 Home 保留。第一次卸载探针把卸载器直接运行在待删除目录内，导致其自身文件仍在使用。普通 `/S` 流程允许卸载器在临时目录运行并等待完整进程树，验证退出 0。见 `package-windows-vm-nsis-uninstall-diagnosis-01` 和 `package-windows-vm-nsis-uninstall-normal-01`。

修复后的 Windows 快照 `42d713457126ed4dce706c110a5ec294aeb0190d` 已生成 npm 和便携归档。原生 Windows 来宾使用正式验收器复验，两个模式均在空 `PATH` 启动，分别核对真实文件接收、发布、读取、Browser、Debug 和受管退出，npm 迁址通过，整体退出码为 0。第一次包装显式共用了工作区，便携版 Debug fixture 因 npm 阶段已创建同名 `distribution-debug.mjs` 返回 409。复验恢复产品默认的独立 Home 工作区。原始归档摘要、内含许可和复验见 `package-windows-runtime-digests-cold-02`、`package-windows-runtime-license-cold-02` 和 `package-windows-vm-runtime-verification-cold-03`。

同一快照的原生 `package:desktop --development --platform windows-x64` 退出 0。完整 NSIS 安装器 SHA-256 为 `75185d6f146f41459898c8bd58c550d1487d5745fead0257b3367c0a7f7c0bcb`，随包生成增量组件。原生来宾核对摘要和安装登记后，在实际登录的 Windows 控制台会话 1 启动已安装的 Electron。Workbench 完成初始化，经渲染页面同源代理向安装版 Workspace 上传并核对内容，随后正常退出、通过标准卸载入口移除程序登记并保留隔离 Home。安装、交互验收均退出 0。见 `package-windows-desktop-cold-start-02`、`package-windows-vm-desktop-install-cold-02` 和 `package-windows-vm-desktop-product-cold-03`。

最终 Windows x64 快照为 `8049a234d18903ed068af1f0d63bd03bdce08ecf`，与前一个已验快照相比，仅有 Agent 下载修正涉及的六份文件变化。在 Windows 上按原打包命令重新生成运行时、Electron 和完整安装器。运行时包内含 copyparty 1.20.28 及其许可，包内 Agent 工具源码与快照一致。Windows 来宾使用正式验证器从空 `PATH` 安装和启动 npm／便携包，两种入口均通过真实上传和正文核对、Browser、Debug 和受管退出，npm 迁址通过。完整安装器 SHA-256 为 `844bb63543e4a3f2f961b0a41353c560b8fd1245d122fa310f87472b461aff84`。独立来宾核对安装登记，在交互会话 1 启动 Workbench，经已安装 Electron 的同源代理上传并核对正文，然后正常退出、卸载及复核。安装和交互验收均退出 0。见 `package-windows-final-candidate-delta-01`、`package-windows-final-source-sync-01`、`package-windows-final-desktop-build-01`、`package-windows-final-runtime-license-01`、`package-windows-final-agent-source-01`、`package-windows-final-runtime-product-01`、`package-windows-final-desktop-product-install-01`、`package-windows-final-desktop-product-run-01` 和 `package-windows-final-desktop-cleanup-check-01`。

最终 Windows 验收来宾已正常关闭。专用监听端口关闭，任务用 SSH 私钥副本已移除。见 `package-windows-final-guest-cleanup-01`。

Linux x64 Electron 独立归档已校验 SHA-256、解包启动并连接安装版 Gateway。通过实际文件树选择并发布 1,048,699 字节，再触发 Electron 下载，核对原生下载管理器完成事件、文件名及全部字节。隔离 Xvfb 中以 Electron 的下载事件指定产物目录，系统保存对话框未参与该项判定。见 `package-linux-desktop-archive-cold-02`、`package-linux-desktop-product-cold-03` 和 `linux-electron-run-03/desktop-transfer.json`。

## Agent 原生下载

复审发现旧短期 URL 由执行端 Gateway 生成，经其他入口访问同一会话时对应绑定不可见。现在工具记录目标 Gateway／工作区和逻辑路径。真实模型调用使用测试回放，工具执行、会话存储、Workbench 和 SSH 走产品链路。两个独立 Chromium 上下文分别通过 B、C 打开 A 上同一会话，展开同一工具结果时均无下载业务请求。各点击一次后分别从当前入口创建一个绑定并由原生下载管理器保存。保留 B、C 工作区的同名不同内容作为反证，两个下载都与 A 文件的 SHA-256 一致，入口访问日志各只有一次原生文件 GET。见 `agent-native-download-ssh-browser-02` 和 `agent-download-b899eb89/artifacts/browser-evidence.json`。关联前端定向用例 26 项通过，Web 构建、Workbench 和 Web 产品类型、定向 Ruff 通过。

最终 Linux x64 候选包括这次修正。源文件摘要核对确认根 worktree 和打包快照的六个受影响文件一致。运行时在干净容器中通过 npm 安装、迁址、实际上传及内容核对、Browser 核验、重启和受管退出。Electron 归档 SHA-256 为 `b088f8a56c19f50c050b0395ae717e95234c8b36d1500871f8e01b454345c996`。解包后使用正式 Launcher 和实际文件树上传并发布 1,048,699 字节，再用 Electron 原生下载核对文件名和全部字节，退出码为 0。探针使用 Electron 下载事件设置产物目录。见 `agent-download-final-source-audit-01`、`package-linux-build-agent-download-01`、`package-linux-verification-agent-download-01`、`package-linux-desktop-build-agent-download-01`、`package-linux-desktop-product-agent-download-01` 和 `linux-electron-agent-download-01/desktop-transfer.json`。

## macOS arm64 实机验收

在 `macmini` 的 `~/code/agent/backyard-copyparty-accept-01/` 使用隔离 Home 和工作区。验收快照为 `e7b49bbd86b92c3e6223067753bcf905dc84e6c2`。随包 Chromium 使用完整应用签名。运行时核对所有组件下载摘要和 copyparty 1.20.28 的包内许可，从空 `PATH` 安装 npm 产物，迁址后通过正式 Launcher 启动。验证真实文件发布和回读、浏览器创建、安全重启后恢复同一页面及有序退出。隔离夹具使用系统短临时目录以满足 Unix socket 路径限制。见 `package-macos-runtime-build-06`、`package-macos-runtime-verification-04`。

原生 Electron 归档校验 SHA-256 `41c6c2f41c97da109e99d46094c2eb2862d73463cc649c8d7663cabb6dc9a456` 后解包启动。通过实际文件树上传 1,048,699 字节并逐字节核对落盘，使用 Electron 原生下载管理器完成下载并核对内容。并发落入同名文件时保留外部内容，移除外部文件后重试并核对新内容。测试在下载事件中指定保存路径，未经过系统保存对话框。Launcher、Gateway 与工作区后端正常退出，监听端口释放。见 `package-macos-desktop-build-01`、`package-macos-desktop-run-02`、`mac-desktop-01/desktop-transfer.json` 和 `mac-desktop-01/mac-electron-transfer.png`。

Gateway 已统一识别插件目标的 ARM64 名称。浏览器插件改用 macOS 系统报告的可用内存比例，保留现有压力阈值和迟滞。50 项内存压力与资源治理用例通过。根源码使用锁定版本的 copyparty 重新运行上传完整性与排他发布测试，退出码为 0。见 `test-macos-architecture-validation-01`、`test-macos-browser-pressure-02`、`package-macos-memory-observation-01` 和 `workspace-upload-current-root-02`。

## 尚待确认的验收范围

- 本仓库没有核实到经用户验收并发布的 `R_current`、`R_previous` 引用。旧入口源码对照用于验证行为，正式升级范围仍待明确发布来源。
- 正式 Windows Launcher 固定使用 8014。该端口在 Windows 11 实机由用户实例占用，安装和运行验收在独立来宾完成。Agent 下载按钮及跨入口绑定的交互验收使用真实多 Gateway Web 环境。见 `package-windows-native-preflight-04` 和 `agent-native-download-ssh-browser-02`。
- 按用户确认，本次打包验收覆盖 Linux x64、Windows x64 和 macOS arm64，跳过 macOS x64 与 Linux arm64。
- 插件预构建依赖测试直接启动 Gateway，夹具在临时 `BACKYARD_HOME` 写入默认配置，却未安装配置引用的 `backyard.developer-tools@0.1.1`。探针插件安装成功，随后配置写入返回 422，夹具关闭托管进程也超时。macOS 安装版通过 Launcher 安装随包插件并完成产品验收。见 `test-macos-architecture-gateway-plugin-01`。
- 另跑文件树和菜单用例，16 项通过，1 项缺少加载提示文案。在最后一轮文件树改动前的隔离候选中复现了同一失败。包含测试及 fixture 的 Web 全量类型检查仍有错误，集中在会话、设置和 Gateway 测试。见 `web-file-tree-actions-01`、`web-file-tree-previous-candidate-01` 和 `web-types-01`。
- 扩大回归初次为 33 通过、52 失败、2 项 fork 因启动方式不含正式 watchdog 而报错。还原真实隔离配置后，上传暂存用例 5 项通过，另有 5 项诊断文本预期失败。文件 owner 扩大运行 113 通过、42 失败，42 个用例在干净旧源码同样失败。基线共 112 通过、43 失败。旧源码也复现 raw 下载和附件定位失败。其他扩大回归失败待单独归因。见 `file-regressions-final`、`cutover-fixture-01`、`file-owner-regression-01`、`baseline-file-owner-closure-01` 和 `baseline-existing-regression-sample-02`。
