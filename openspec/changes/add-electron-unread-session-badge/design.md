## Context

`threadAttention` 沿工作区活动游标接收回复事实，维护当前工作台的 Thread 标记和未读回复会话集合。主工作台包含其分组和原生辅助窗口的已打开标签。进程内初始计数为零无法证明系统图标已清空。

## Goals / Non-Goals

- Windows 和支持 LauncherEntry 应用徽标的 Linux 桌面显示主工作台的待看会话数。
- Windows 安装版、Linux 和浏览器支持后台新回复与 Agent 新留言通知，两者可单独开关，共用系统提示音偏好。
- 会话标签全部关闭或桌面只剩托盘时沿用现行蓝点的生命周期。

## Decisions

- 收尾时由会话活动和阅读态逻辑判断新回复与当前观看状态。工作台从 `threadAttention.activity().unread.size` 取得计数并提供本地化的无障碍描述。无需枚举标签、累加 Thread 蓝点或使用包含留言的 `attention` 集合。
- 沿[宿主原生持续状态合同](../upgrade-code-oss-workbench/specs/native-web-workbench/spec.md)绑定角标。主进程接管先清旧效果，工作台首个已知计数即使为零也主动发布，两端均不得用初始零跳过首次写入。后续由宿主按有效绑定和成功应用的值去重。
- `notifications/` 从同一活动订阅消费新回复与留言事件、读取设置并选择投递入口。通知只包含本地化标题与会话标签。恢复未读集合、同步角标或重新取得基线不产生提醒，断线期间的新事件按原游标和通知规则处理。
- 临时断连保留对应阅读态。确认删除会话、移除工作区或切换身份时，由阅读态所属模块移除或隔离原范围再发布聚合。按来源 Gateway、工作区和会话去重，移除同一目标的一条连接不等于移除工作区。Profile 之间不继承旧文档的计数或点击动作。
- 主 Agent 首次写入留言后，沿工作区活动游标发布 `question_created`，不依赖标签打开或执行收尾。按稳定 Thread 与事件身份去重，同一 Thread 三秒内只提醒一次。初始基线和留言摘要只更新展示，按原规则维护蓝点与徽标。
- 当前 Workbench 用户 Profile 中的 `backyard.notifications.newReply.enabled`、`backyard.notifications.newQuestion` 和共用的 `backyard.notifications.newReply.sound` 均默认开启。桌面保存于现有客户端 Profile，浏览器保存于当前站点的 Workbench 用户数据。权限由浏览器管理，设置页只在用户主动点击时请求授权。Gateway 与工作区不存储这项偏好。
- Electron 主进程判定所有原生窗口的焦点。Windows 安装版使用 Electron Notification，Linux 使用 `notify-send` 发送 Freedesktop 声音提示，避开当前 Electron Linux 忽略静音字段的问题。浏览器使用站点通知 API，按同一工作台的可见和聚焦窗口判断后台。点击通知恢复工作台，沿原连接打开对应 Thread，留言通知再展开留言列表。导航目标只保存在发出通知的文档中，Electron 仅回传随机标识。文档重载后不恢复原点击动作。
- Windows 安装版通过随发行类别固定的 AUMID 和 Toast Activator 登记开始菜单启动项，保留安装版启动参数。该启动项沿原安装事务备份和回滚，卸载时一并清除。
- Windows 安装版通过同一 Electron Notification 提交 ToastGeneric，使用较长展示时间和显式的系统通知音或静音。设置页通过仅允许打开 Windows 通知设置的宿主入口帮助用户检查横幅、声音及勿扰设置。系统抑制时不重复投递。
- Electron 只接受主工作台可信顶层文档的发布。Windows 使用原生窗口任务栏 overlay，小图像最多显示 `99+`，无障碍描述保留准确计数。Linux 使用应用徽标和固定发行身份，对应 `backyard-desktop.desktop` 或 `backyard-insiders-desktop.desktop`。
- 文档和窗口的失效、清理与重绑由宿主负责。工作台不设置独立的启动恢复任务，不查询历史来重算角标，也不将系统残留数字反写为未读。

## Risks / Trade-offs

- Linux 便携目录使用用户已有的桌面启动项。本功能依赖该启动项的文件名与应用身份匹配，并由桌面提供 LauncherEntry 支持。
