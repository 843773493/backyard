## Why

团队已经与普通 Thread 解耦，由 Workspace 内置模块提供。用户需要在统一插件页找到团队、查看目标工作区的实际运行状态，并使用原插件开关管理它。

## What Changes

- 将团队随产品发行成 Workspace 范围的内置插件包，使用统一库存、包版本和工作区绑定。
- 团队由 Workspace 从本地已核验的随附制品装配。Gateway 投影实际状态，状态交接独立于普通 Workspace 启动。插件页分别展示已提交的启用期望和团队实际运行状态。
- 团队开关在目标 Workspace 内热生效，无须重启 Backend。团队工具、视图、通信资格和 CSM 来源沿同一个绑定及运行代次发布。停用提交后只结算目标团队的任务，普通重启保留可恢复队列，成员和历史继续归原业务 owner。
- 团队账本接入 Workspace 后台维护，回收已结清且无恢复引用的投递快照正文；保留原事件、任务和幂等回执。停用团队后仍可回收。
- **BREAKING** 原 Workspace 配置维护入口直接移除已识别 v7 来源中的 `runtime.team.enabled`。保留已有团队插件绑定，缺少绑定时使用产品默认启用。

## Capabilities

### New Capabilities

- `session-team-control` 补充既有团队变更定义的工作区插件启停、任务结算、投递快照回收和配置迁移合同。

### Modified Capabilities

- `multi-target-extension-hosts` 支持由原生 Workspace 托管的随附插件，复用已安装包、工作区绑定和管理状态。 衔接独立进程的工作区休眠、离线切版和原实例重启校验，避免将休眠当成显式停用。
- `mcp-installation-management` 明确仅随应用发行的插件的管理动作、批量更新排除和制品保留规则。
- `configuration-domains` 明确产品预置团队绑定、工作区显式开关和新建模板的作用范围。
- `plugin-source-packaging` 定义随应用版本交付的 Workspace 插件包、执行入口和实际制品校验。
- `context-injection-lifecycle` 将团队工具及 CSM 来源的可用性绑定到当前有效的团队插件实例。

## Impact

涉及团队包装配、Launcher 内置包清单、Gateway 插件库存和运行状态、Workspace 配置及生命周期、团队工具目录、Workbench 插件页及会话控制库的团队投递正文保留。首版支持产品随附版本，保留当前团队交互与权限边界。接续 `decouple-team-and-unify-thread-messaging` 的团队、通信及任务业务合同。
