## Why

Backyard 在同一窗口里同时使用多个 Gateway、工作区和 Thread。升级 Code OSS 可以复用焦点、异步取消和拖放改进，但如果沿用上游对当前窗口和扩展身份的默认推断，保存配置、上传文件或管理插件可能操作错误的目标。

## What Changes

- 将 Web 和 Electron 共用的私有 Code OSS 宿主从 `fc8954c90fe6dea1f4c411dd73fdfe5f1913b5ca` 升到官方稳定版 [1.151.1](https://github.com/microsoft/vscode/releases/tag/1.151.1) 的 `5333c1dd678257d8b3d71cbd683e0923ad2d3d0d`。依赖和翻译随同一提交核对，项目继续由 Bun 安装和构建。
- 让上游处理控件、分组和拖放命中。只有实际能接收该次拖放的区域才能接管操作。验证等价后删除本地通用修复，清理上游已移除的入口，把仍需保留的业务决策放回所属模块。
- 把多目标同时存在、分屏切换、断连、撤权和迟到回执纳入宿主升级验收。保留同一个设置编辑器及其顶部连接目标和范围栏、原欢迎页、插件和 MCP 管理入口、业务搜索、Git、调试与扩展窗口。
- 按持续状态、一次性事件、临时资源和需要恢复的持久数据明确客户端接入方式。复用 Code OSS 生命周期，由 Electron 宿主统一处理原生状态的首次同步、后续去重和失效清理。用任务栏角标和窗口控件颜色验证，重载不重播通知。
- 保留 Composer 的有限录音和独立实时通话。只借鉴输入焦点、设备状态、错误反馈和快捷键交互，不随宿主升级更换语音服务或改变录音何时外发。
- 不引入原生项目根、用户 VSIX 宿主、第二套设置页、语音自动发送或新的数据迁移。本次提案不改变 Gateway 路由、权限、配置来源和业务协议。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `native-web-workbench`：新增固定宿主升级的一致性要求、原生拖放与业务目标的交接条件，以及跨设置、插件、编辑器和语音的联合验收。沿用各领域既有合同，不重新定义其配置或存储格式。

## Impact

涉及 `src/clients/workbench` 的子模块固定提交、依赖同步、翻译、源码转换、内置扩展和自有贡献，复用的 Web 文件树、Composer，以及 `src/clients/electron` 的主进程与 preload。Web 开发入口、正式构建和 Electron 必须消费同一份工作台适配。与[待看会话角标](../add-electron-unread-session-badge/proposal.md)共用一次宿主实现和联合验收。实施在隔离环境验证，不要求切换在用实例或发布产品。
