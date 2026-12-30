## Why

工作台最小化后，用户需要从任务栏看到待看的回复数量，也需要在 Agent 发出非阻塞提问时及时得知并打开原会话。

## What Changes

- 将工作台已有的未读回复会话数投影到 Windows 和支持应用徽标的 Linux 任务栏。同一会话按一次计数，留言数量不计入。
- 沿[工作台宿主的生命周期约定](../upgrade-code-oss-workbench/design.md)在每次绑定时同步首值，零也清除旧徽标。恢复状态不重播提醒，不另存一份未读记录。
- 在调度收尾时统一判断新回复是否未读。Windows 安装版、Linux 桌面和浏览器在工作台退到后台时，基于同一次未读变化投递系统通知。
- 在客户端设置的「通知」中分别管理新回复通知和 Agent 留言通知，共用声音开关，三项默认开启。主 Agent 首次保存留言后即可提醒，点击可直接查看原 Thread 的留言。浏览器权限按站点授予。

## Capabilities

### Modified Capabilities

- `workspace-session-activity` 统一收尾时的已打开 Thread 未读判断，并增加 Electron 任务栏和各宿主的新回复和留言通知。

## Impact

- 影响主 Agent 留言保存、工作区会话活动、共享工作台的通知与 Thread 打开流程，以及 Electron 主进程和 preload。原生同步由宿主统一实现，此处负责计数来源和提醒规则。
