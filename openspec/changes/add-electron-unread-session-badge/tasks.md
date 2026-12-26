## 1. 实现

- [x] 1.1 将已有未读会话聚合接入 Electron preload，计数变化时才发布。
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
- [ ] 2.5 在 hyf_win 验证后台通知与前台静默并采集原生截图。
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
