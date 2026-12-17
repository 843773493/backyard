## Context

Windows 桌面版与后台版共享 NSIS 安装模板和 Launcher。Electron 已管理同 Home 的单实例、renderer 来源和窗口关闭提交。

## Goals / Non-Goals

桌面快捷方式直接打开客户端；用户也可从托盘进入同一 Gateway 的两种工作台。Gateway 和工作区生命周期继续由现有 Launcher 管理。

## Decisions

- 安装器按实际桌面可执行文件选定启动目标，安装完成时经现有交互桌面 Shell 以同样参数启动。CLI 和 Doctor 继续使用控制台入口。
- Electron 获取单实例锁后，通过 Node IPC 调用同包 Launcher 的 `--no-open`。Launcher 在原有就绪边界回复 Gateway 地址，接入已有实例时沿用控制通道。启动结束即断开 IPC，两个进程独立退出。
- Windows 安装版复用 Electron 主进程作为托盘 owner。安装快捷方式携带打开窗口的意图；已有同 Home 实例时，在原 Electron 单实例事件上转发该意图，只打开或聚焦原窗口。明确的后台启动不唤起窗口，只有非空更新令牌进入既有认证退出路径。原关闭提交处理窗口关闭；托盘「退出」在同一关闭流程完成后通过原 Launcher 停止所属服务组。停止失败由桌面显示原因并保留托盘。
- Windows 工作台用 Electron Window Controls Overlay 提供原生最小化、最大化／还原和关闭。Web 工作台已有对应布局和拖动区域，直接读取浏览器提供的可用标题栏几何信息。
- 标题栏底面、壁纸及 `chrome` 材质由共享工作台绘制到整个宽度。声明式主题和用户覆盖仍经 `AppearanceContribution` 解析。Windows 工作台的受限 preload 只把已生效的标题栏前景色对交给所属窗口，主进程按该窗口的焦点选择图标色并应用透明底板。系统强制配色时图标跟随系统正文色。按钮悬停、按压及命中区域继续由原生控件负责。将来需要位置覆盖时，可扩展工作台的语义取值，沿用本次的颜色交付边界。
- 带原生控制区的扩展窗口沿工作台现有的扩展窗口标题栏布置，给按钮留出实际尺寸并使用同一主题投影。

## Risks / Trade-offs

启动阶段的错误通过原生对话框显示，服务日志仍由 Launcher 管理。只有 Windows 桌面安装包含托盘入口，便携客户端可继续连接指定 Gateway。
