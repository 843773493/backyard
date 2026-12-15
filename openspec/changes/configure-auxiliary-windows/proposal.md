## Why
扩展窗口关闭后缺少可重开的入口，也无法给常用窗口命名或设置独立背景。同一入口 Gateway 的客户端需要一份共享定义来创建和重开命名窗口。阅读与编辑状态继续由各客户端保存。

## What Changes
- 在主窗口标题栏提供一个扩展窗口下拉，从原生编辑器右键菜单也可移动到已有扩展窗口。
- 入口 Gateway 通过现有 Gateway JSONC 发布统一的扩展窗口创建配置。原生设置可新建、改名、移除窗口定义，并选择现有 Gateway 图片、场景或继承客户端外观。
- 连接同一入口 Gateway 的客户端使用同一份已生效定义。窗口开关、位置和编辑器状态仍由各客户端保存。

## Capabilities
### Modified Capabilities
- `native-web-workbench`: 定义命名扩展窗口、打开与恢复及窗口配置同步。

## Impact
Gateway JSONC schema、已有配置变更通知、原生 Workbench 编辑器组与外观投影；不改写业务工作区或会话数据。
