## Why

工作台最小化后，用户需要从任务栏知道有几个会话出现了待看的新回复。

## What Changes

- 将工作台会话树的蓝点计数投影到 Windows 和支持应用徽标的 Linux 任务栏。
- 同一会话按一次计数，计数归零后隐藏徽标。
- 在调度收尾时统一判断新回复是否未读。Windows 安装版、Linux 桌面和浏览器在工作台退到后台时，基于同一次未读变化投递系统通知。
- 在客户端设置的「通知」中统一管理新回复通知和声音，默认开启两项。浏览器权限按站点授予。

## Capabilities

### Modified Capabilities

- `workspace-session-activity` 统一收尾时的已打开 Thread 未读判断，并增加 Electron 任务栏和各宿主的新回复通知。

## Impact

- 影响共享工作台的 Thread 阅读状态消费者及 Electron 主进程和 preload。
