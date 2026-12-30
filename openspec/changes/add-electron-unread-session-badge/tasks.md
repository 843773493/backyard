## 1. 实现

- [x] 1.1 将已有未读会话聚合接入 Electron preload。此阶段仅在计数变化时发布，首次同步的修订见第 3 组。
- [x] 1.2 接入 Windows 任务栏和 Linux 应用徽标，随主工作台的文档和窗口释放清除。
- [x] 1.3 在原调度收尾处判定观看状态，发布同源的会话未读变化。
- [x] 1.4 Windows 主进程按应用焦点投递系统通知，并复用安装版开始菜单启动项。
- [x] 1.5 用同一 Workbench 设置和未读事件接入浏览器、Linux 和 Windows，通知与声音默认开启。

## 2. 验证

- [x] 2.1 通过真实工作台的新回复场景核对蓝点和任务栏计数同步，以及定向类型、构建和主题检查。
- [x] 2.2 验证 Linux Electron 的应用计数及关闭和重载时的清除。
- [x] 2.3 在 Windows 原生桌面核对任务栏数字及归零隐藏。
  - 2026-12-26 用户确认已在 hyf_win 人工检查任务栏徽标并认可本项验收。真实工作台计数变化与归零的自动化证据见 2.4。
- [x] 2.4 真实 Workbench、Gateway、Backend 和两个独立 Chromium 上下文的 `run-e1730a52a1be`。在正文流仍受控暂停时切走，停留在其他 Thread 到执行结算会收到蓝点、任务栏 `1`；结算前切回则保持无蓝点和不增加计数。点回原 Thread 后任务栏恢复 `0`。`browser-view-sessions-result.json` 保留两轮模型调用与执行身份。
- [x] 2.5 在 hyf_win 验证后台通知与前台静默并采集原生截图。
  - 2026-12-30，hyf_win 独立 Electron 45.1.0，使用当前 Workbench、正式主进程及 preload，测试制品单独指定名称、AppUserModelID 与激活器。隔离 Gateway、Backend 和模型回放通过真实消息入口结算，聚焦时系统通知 0 条，最小化后三次结算对应 3 条通知，WinRT 均为系统默认提示音。原生截图 `out/tests/temp/2026/12/30/openspec-convergence/artifacts/native-5.png`，系统抬头为 Electron。见同目录 `win-stack-01.log`、`win-job-{3,4,5,6}.json`、`win-fg-proof.log`、`win-results.log`。未实听，自动点击未找到匹配的控件，未验回焦及设置跳转。
  - 首次使用安装版 EXE 的副本时，Electron 按 EXE 产品名写回了 Insiders 快捷方式和激活器。已恢复原启动器、参数、AppUserModelID 和 CLSID，并换用独立 Electron 复验。测试目录、快捷方式及激活器已清理，见 `win-end-first.log`、`win-cleanup.log`。
  - 2026-12-28 16:17 UTC，hyf_win 安装版为 Insiders 1.0.30，交互会话 1 仍同时运行 Explorer 与 LogonUI。已在确认无活动测试进程后移除本轮隔离目录，未干预用户桌面。见 `out/tests/temp/2026/12/27/continuation-merge/artifacts/{desktop1255,cleanup1255}.log`。安装版真实回复、回焦、设置跳转和实听仍待验证。
  - 2026-12-28 13:29 UTC，`hyf_win` 会话 1 仍有 LogonUI。此次真实 Chromium 与后端验收在隔离目录执行，未解锁或替换用户桌面。安装版通知点击回焦、设置跳转及实听仍未验。见 `out/tests/temp/2026/12/27/continuation-merge/artifacts/{sha1073,cleanup1074}.log`。
  - 2026-12-28 03:06–03:08 UTC，`hyf_win` 独立 Electron 45.1.0 窗口加载真实通知模块和 preload。可见且聚焦时接纳 0 条，隐藏后接纳 1 条，WinRT 核实系统默认提示音与静音各一次。系统横幅截图见 `out/tests/temp/2026/12/27/continuation-merge/artifacts/toast502/{toast507,toast505}.png`。只在本机识别本次测试标题后截取通知区域。系统抬头为 Electron，`status506.log` 证实它与已安装 Backyard Insiders 使用各自的快捷方式和激活器。`clear508.log` 和 `checked508.log` 确认临时资源已撤销。未实听，未在安装版核对真实回复结算、点击回焦和设置跳转。
  - 2026-12-28 01:50–01:58 UTC，`hyf_win` 会话 1 已解锁，安装版 Insiders 1.0.24（`f4ea4320f`）清单校验一致，权限 Enabled。独立 Electron 45.1.0 测试窗口使用根目录真实 preload 和主进程通知模块，核实已安装的开始菜单身份并从本机测试页发送 IPC。`continuation-merge/artifacts/toast437.log` 与 `toast439.log` 均为前台 0、隐藏后 1，WinRT 历史分别确认默认音频与静音。`toast441.log` 后台静音再验成功。三次未采到匹配的原生横幅，尚缺实际弹出截图、听感、设置跳转及完整安装版结算联验。`cleanup442.log` 核实临时实例、任务和目录已清理，用户原实例保留。
  - 2026-12-27 22:57 UTC 再次只读核实，交互会话仍锁定，安装清单校验通过，仍为 Insiders 1.0.18。见 `out/tests/temp/2026/12/27/continuation-merge/artifacts/desktop311.log`。未操作用户桌面。
  - 2026-12-27 20:51 UTC 只读复核，交互会话 1 仍锁屏（SessionFlags=0，LogonUI=1），安装版仍为 Insiders 1.0.18，通知权限 Enabled。未操作用户桌面。见 `out/tests/temp/2026/12/27/continuation-merge/artifacts/desktop227.log`。
  - 2026-12-26 21:05 UTC 经 SSH 复核，交互会话 1 仍锁定（SessionFlags=0，LogonUI=1）。已安装 Insiders 1.0.18 的清单摘要匹配，系统通知权限为 Enabled。未解锁、重启或替换用户实例。见 `out/tests/temp/2026/12/26/shared-infrastructure/artifacts/desktop432.log`。
  - 2026-12-26 18:00 UTC 核对安装记录、发行清单摘要及运行路径，当前为 Insiders 1.0.18（`88de6c685f`），使用旧的 `Notification({ silent })`。开始菜单、启动参数和激活器匹配，WinRT 返回 `Enabled`。当前交互会话仍有 LogonUI。见 `out/tests/temp/2026/12/26/shared-infrastructure/artifacts/{desktop264,notify266,notify267}.log`。新版横幅、声音、前台静默和设置跳转须在包含 `02db36333` 改动的安装版验收。
  - 2026-12-26 15:53 UTC 只读检查仍显示同一交互会话 1 内同时运行 Explorer 与 LogonUI。记录见 `out/tests/temp/2026/12/26/shared-infrastructure/artifacts/desktop190.log`，未解锁、重启或干预当前实例。
  - 2026-12-26 14:08 UTC 只读复核仍为锁屏，交互会话 1 的 `SessionFlags=0`、`LogonUI=1`。本机仍缺跨平台开发目标配置。见 `out/tests/temp/2026/12/26/shared-infrastructure/artifacts/{status123,lock124}.log`。未操作用户桌面或用便携版设置测试代替本项。
  - 先核实当前原生实例、桌面会话与系统通知设置。沿同一工作台分别在回复收尾前切到后台和保持前台，核对真实收尾、窗口焦点、系统投递与通知浮层。区分系统抑制、应用未投递及仅入通知中心。核对默认横幅和系统提示音，关闭声音后仍有横幅，关闭通知后仅保留未读标记。验证设置页能打开 Windows 通知设置。
  - 2026-12-26 用户截图确认 Backyard Insiders 在通知中心显示了新回复。旧版该条 Toast 使用 ToastGeneric，未显式指定音频。该记录不能证明当时显示了横幅或播放了提示音。
  - 新版有声和静音两份 Toast 在 hyf_win 经 WinRT 构造成功，均为 `SuppressPopup=False` 和 `duration=long`，音频分别为 `Notification.Default` 和静音。此次未调用系统显示接口。Chromium 工作台用模拟 Windows 桥验证了设置入口与偏好保存，不能替代安装版的实际弹出、实听和系统设置跳转验收。
  - 已核对后台回复写入 Windows 通知中心，应用身份、通知标题和会话标题均正确。当次采集时桌面锁屏，待在可用的 Windows 交互桌面核对右下角弹出、前台静默并截图。当次源码实例也缺少 `hyf_win` 的 `installed` 目标配置，见 `out/tests/temp/2026/12/24/openspec-followthrough/artifacts/followthrough-hyf-win-status.log`。
- [x] 2.6 验证共享设置的默认值、热更新、Profile 持久化、浏览器权限及 Linux 系统声音提示。
  - 已在 Chromium 工作台核对两项默认开启、本地切换及刷新后持久化，切换期间未写入 Gateway。
  - 在隔离的 Thread 事件和配置调用方下，真实 Chromium 通知 API 已核对未授权及前台不投递，以及模拟后台时的有声、静音和关闭行为。中文正文探针重跑遇到浏览器启动超时。
  - 当前源码在隔离 D-Bus 会话调用实际 `notify-send`，确认 `sound-name=message-new-instant`、`suppress-sound=true`、前台抑制和点击回焦。见 `notifications-linux-dbus-verified.log` 及同批原始 D-Bus 回执。实际播放由通知守护进程和系统声音设置决定，实体桌面扬声器未实听。
  - 双客户端 Gateway 联调 `run-e1730a52a1be` 验证了桌面桥接 `sound=false` 和已授权 Chromium `silent=false`。默认开启、刷新持久化和零 Gateway 写入的证据见 `out/tests/temp/2026/12/20/shared-reply-notifications/artifacts/settings-result.json` 的 `defaults`、`persisted`、`writes`。当前 Workbench 明暗主题各检查 4 项文字，均无对比度告警。截图和输出见 `out/tests/temp/2026/12/24/openspec-followthrough/artifacts/` 下的 `notification-settings-*.png` 与 `notifications-settings-dark-api.log`。

## 3. 角标首次同步与恢复验收

- [x] 3.1 复用[宿主绑定入口](../upgrade-code-oss-workbench/tasks.md)接入原未读集合，删除发送和应用两端以默认零推断已同步的逻辑。核对首值零与非零、相同值去重、失败后再同步、无新增订阅或存储。
- [x] 3.2 验证同会话多 Thread、仅留言、同目标多连接、临时断开、确认删除或移除及切换 Profile。核对工作台未读集合与原生数值，拒绝旧文档的更新、点击和清理。
- [x] 3.3 在隔离 Windows 与 Linux 原生 Electron 核对旧角标 4 → 首值 0 → 新增未读 → 归零。覆盖最小化、否决关闭、重载、渲染进程异常、关闭至托盘、正常退出和强杀重启，保留原生调用记录及支持平台的实际图标证据。另验不支持徽标的桌面仍显示会话蓝点。
- [x] 3.4 对照真实浏览器和桌面工作台，记录基线、重复事件、断线新回复和留言的通知与声音请求次数。复用宿主联合验收证据，区分程序请求、系统展示和实际播放。

### 第 3 组验收记录

- 2026-12-30，`out/tests/temp/2026/12/30/openspec-convergence/artifacts/` 的 `badge-native-unit2` 共 7 项、57 个断言通过。分层检查首值 0 和非零、同值失败重试、同一会话多 Thread、留言、两连接重复、单路断开、删除、移除、Profile 范围清空和旧文档代次。Electron 类型检查 `native-types2` 通过。
- `badge/win-native.jsonl`、`badge/home/native.jsonl` 记录隔离官方 Electron 45.1.0 的原生调用。Windows 46172、Linux 199831 预置 4，接管及业务首值均清零，真实后台回复 1，关闭否决保留，阅读清零，重载、扩展窗口、渲染进程崩溃验证释放。Windows 19096、Linux 223037 强杀主进程，重启 14804、227407 分别清零后收到新回复并正常退出。原生采集未使用安装版托盘入口。截图 `badge/{w,l}{base,new,ack}.png` 为工作台蓝点，Windows 核实最小化与恢复，Linux Xvfb 没有桌面 Launcher 或窗口管理器，未取得操作系统任务栏图标截图。Linux 返回 false 的情形由单测覆盖。
- `run-bacf0a2926a1` 真实双 Chromium 的桌面桥替身收到一次静音请求，另一端调用原生浏览器通知一次并请求声音。浏览器后台状态用可见性替身控制，系统展示与实际听感另计。
- 补验 Windows 交互桌面。官方 Electron ZIP 使用独立名称、AppUserModelID、Home 和测试 Gateway，`tray/native.jsonl` 的 46740 收到主窗关闭后仍保留托盘，原进程窗口数为零。触发主进程的再次启动事件后窗口 2 接管并同步零，随后正常退出。工作台桥主动设置计数，`tray/{first,one,zero,reopened}-2115.png` 按系统 UI Automation 定位独立任务栏按钮，截图依次无数字、1、无数字、重开无数字。真实消息链路用上一轮的独立证据。测试目录与任务已移除。
- `run-ab3200c992d7` 双端 Chromium 主动断开 A 的真实 WS，B 生成新回复时 A 提醒 0 次，恢复后 A 桌面桥请求 1 次且静音，B 浏览器 1 次且请求声音。初始同步、重复事件及已读后重放另由定向用例覆盖。`run-a0c48a7ab48e` 三条连续留言合并成一次静音浏览器通知，模拟点击打开原会话及留言。未实听扬声器，未在 Linux 实体 Launcher 上核对系统图标。
