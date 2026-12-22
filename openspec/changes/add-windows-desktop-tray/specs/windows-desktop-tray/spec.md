## Purpose

Windows 完整桌面版从通知区域管理客户端窗口，并通过同一安装入口进入本机 Gateway 提供的 Web 工作台。

## ADDED Requirements

### Requirement: Windows 托盘启动和导航

Windows 桌面安装的桌面和开始菜单快捷方式 SHALL 启动无控制台窗口的桌面进程，通过同一 Home 的 Launcher 启动或接入 Gateway。Gateway 就绪后 SHALL 显示一个 Backyard 托盘图标，直到用户退出桌面进程。启动失败 SHALL 显示错误。Windows 后台安装 SHALL 保持现有启动入口。

#### Scenario: 通过快捷方式进入桌面工作台

- **WHEN** 用户双击 Windows 桌面版的快捷方式
- **THEN** Gateway 就绪后打开客户端主窗口，并在通知区域显示 Backyard 图标
- **AND** 已有同 Home 的实例时，打开已关闭的窗口或恢复并聚焦现有窗口，不创建第二个托盘或后台

#### Scenario: 明确请求后台启动

- **WHEN** 启动请求只要求托盘驻留
- **THEN** 显示或保留原托盘，不自动打开客户端主窗口

#### Scenario: 打开客户端和 Web

- **WHEN** 用户双击托盘或从右键菜单选择打开客户端
- **THEN** 当前主窗口恢复并聚焦，已关闭时重新打开
- **WHEN** 用户从右键菜单选择打开 Web 端
- **THEN** 默认浏览器打开本机 Gateway 的 Web 工作台

#### Scenario: 关闭和退出

- **WHEN** 用户关闭主窗口
- **THEN** 工作台完成原有关闭提交，托盘仍可再次打开主窗口
- **WHEN** 用户从托盘选择退出
- **THEN** Electron 完成窗口保存，通过原 Launcher 停止所属 Gateway 与工作区后端，并在确认停止后退出
- **AND** 用户取消关闭时后台继续运行；停止失败时显示原因并保留托盘供重试

### Requirement: Windows 原生窗口按钮融入共享标题栏

Windows Electron 工作台 SHALL 在 Web 工作台使用的同一行标题栏右上角提供原生最小化、最大化／还原和关闭。工作台 SHALL 根据操作系统实际保留区域布置标题栏，操作区保持可点击，空白区域可拖动窗口。

#### Scenario: 对照 Web 与桌面工作台

- **WHEN** 用户分别打开 Web 和 Windows Electron 工作台
- **THEN** 两端使用同一套工作台界面，Windows Electron 额外在同一行右侧显示三个原生按钮

#### Scenario: 切换标题栏主题及焦点

- **WHEN** 用户切换或关闭主题、覆盖标题栏配色，或在工作台窗口间切换焦点
- **THEN** 原生按钮图标 SHALL 使用所属窗口的有效标题栏前景色，系统强制配色时继承系统正文色
- **AND** 标题栏的背景及材质连续绘制到按钮区，按钮保有原生悬停和按压反馈
