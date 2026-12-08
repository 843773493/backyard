## Why
扩展窗口关闭后缺少可重开的入口，也无法给常用窗口命名或设置独立背景。需要同步配置，不同步各客户端的阅读与编辑状态。

## What Changes
- 在主窗口标题栏提供一个扩展窗口下拉，从原生编辑器右键菜单也可移动到已有扩展窗口。
- 在原生设置提供入口 Gateway 的窗口配置页，可新建、改名、移除，并选择现有 Gateway 图片或继承客户端外观。
- 开关与编辑器状态仍属于客户端，Gateway 只发布已生效的配置。

## Capabilities
### Modified Capabilities
- `native-web-workbench`: 定义命名扩展窗口、打开与恢复及窗口配置同步。

## Impact
Gateway JSONC schema、已有配置变更通知、原生 Workbench 编辑器组与外观投影；不改写业务工作区或会话数据。
