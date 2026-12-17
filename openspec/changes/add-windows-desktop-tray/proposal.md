## Why

Windows 桌面快捷方式当前经过控制台启动，Electron 主窗口还显示一层与工作台重复的默认菜单。用户需要从通知区域统一进入 Web 端和桌面客户端。

## What Changes

- Windows 桌面安装的快捷方式打开或聚焦工作台，并保留单一托盘图标。托盘双击打开客户端，右键菜单提供打开 Web 端、打开客户端和退出。
- Windows Electron 与 Web 共享同一套工作台标题栏。Electron 将三个原生窗口按钮嵌入右上角。关闭客户端窗口后，通知区域仍可重新打开窗口。
- 原生按钮区透出共享标题栏材质，图标继承当前工作台主题的标题栏前景色。
- 桌面启动使用现有 Launcher 建立或接入同 Home 的 Gateway。非桌面安装继续使用原快捷方式。

## Capabilities

### New Capabilities

- `windows-desktop-tray` 涵盖 Windows 桌面入口、通知区域及窗口生命周期。

### Modified Capabilities

## Impact

Electron 主进程、Launcher 启动回执及共享 Windows 安装模板。
