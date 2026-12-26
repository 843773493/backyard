## Context

`threadAttention` 已经把待看的 Thread 聚合成以工作区和会话身份去重的集合。主工作台包含其分组和原生辅助窗口的已打开标签。

## Goals / Non-Goals

- Windows 和支持 LauncherEntry 应用徽标的 Linux 桌面显示主工作台的待看会话数。
- Windows 安装版、Linux 和浏览器都为从无未读变为有未读的后台会话显示系统通知和可关闭的系统提示音。
- 会话标签全部关闭或桌面只剩托盘时沿用现行蓝点的生命周期。

## Decisions

- 正文观察只记录是否收到新正文。既有调度收尾确认送达时，工作台按当时可见、聚焦的活动 Thread 判定是否亮蓝点。已有蓝点仍由对应 Thread 的主动确认清除。
- 工作台从 `threadAttention.activity().unread.size` 取得计数，仅在计数变化时经原有 preload 发布计数和本地化的无障碍描述。`notifications/` 统一消费同源的新回复事件、读取设置与选择投递入口。通知只包含本地化标题与会话标签。
- `backyard.notifications.newReply` 归当前 Workbench 用户 Profile，其中 `enabled` 和 `sound` 均默认开启。桌面保存于现有客户端 Profile，浏览器保存于当前站点的 Workbench 用户数据。权限由浏览器管理，设置页只在用户主动点击时请求授权。Gateway 与工作区不存储这项偏好。
- Electron 主进程判定所有原生窗口的焦点。Windows 安装版使用 Electron Notification，Linux 使用 `notify-send` 发送 Freedesktop 声音提示，避开当前 Electron Linux 忽略静音字段的问题。浏览器使用站点通知 API，按同一工作台的可见和聚焦窗口判断后台。通知点击恢复该工作台。
- Windows 安装版通过随发行类别固定的 AUMID 和 Toast Activator 登记开始菜单启动项，保留安装版启动参数。该启动项沿原安装事务备份和回滚，卸载时一并清除。
- Windows 安装版通过同一 Electron Notification 提交 ToastGeneric，使用较长展示时间和显式的系统通知音或静音。设置页通过仅允许打开 Windows 通知设置的宿主入口帮助用户检查横幅、声音及勿扰设置。系统抑制时不重复投递。
- Electron 只接受主工作台可信顶层文档的发布。Windows 使用原生窗口任务栏 overlay，小图像最多显示 `99+`，无障碍描述保留准确计数。Linux 使用应用徽标和固定发行身份，对应 `backyard-desktop.desktop` 或 `backyard-insiders-desktop.desktop`。
- 顶层文档重载和窗口关闭沿工作台阅读态生命周期清除桌面投影。

## Risks / Trade-offs

- Linux 便携目录使用用户已有的桌面启动项。本功能依赖该启动项的文件名与应用身份匹配，并由桌面提供 LauncherEntry 支持。
