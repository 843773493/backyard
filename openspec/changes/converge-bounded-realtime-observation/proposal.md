## Why

页面已共享实时连接，但文件传输的进度和目录通知仍持续追加到 SQLite，目录订阅还会各自定时读表。输出日志、资源列表和 Transcript 已有按来源复用观察、有界交付或按范围恢复的实现。插件自有状态缺少共享接入合同，终端插件目前自行处理 HTTP 通知流的慢端和资源释放。

## What Changes

- 复用现有进程内事件通道与 Gateway 实时订阅，明确同源共享、积压上限、慢端隔离、缺口恢复和订阅释放的共同合同。
- 为共享 Gateway 入口落实现有及新增实时路由的解析和连接总量预算。沿原授权及路由租约清退等待交付的失效数据。
- 插件通过现有服务声明开放一个固定的只读观察入口。目标 Gateway 沿原服务代理完成授权及实例选择，包版本由已安装服务绑定解析。宿主插件界面在共享 WS 的同一逻辑订阅中接收有界现态和后续变化。Node SDK 提供有界 NDJSON 发布能力，终端状态通知复用该实现。工作区业务继续经原 Backend owner 交付。
- 普通文件与附件任务按任务版本观察最新状态。断线或落后后从权威任务账本恢复，保留正在显示或跟踪的任务与原操作结果，退役持久进度事件和旧观察续点。
- 目录使用文件 owner 的提交通知和原文件 watcher。提交后以有界方式合并唤醒，停止逐订阅读表，在初始化、变化和恢复时只重读必要的已观察范围。
- 普通文件操作按原 operation ID 观察终态。文件树的本地待办由存储提交和恢复触发，Workbench 创建文件及目录通过原回执恢复。
- 收敛 MCP、持续任务和 Thread 执行控制在订阅期间的重复读取。设置页工具测试按 run ID 用有限进度流。Node Debug 在原插件控制与 DAP 通道内隔离慢端积压。
- Transcript 按 Thread 订阅正文，同一订阅接收该 Thread 后续各次执行的流。复用每条流的原续点、快照及历史范围补读，迁齐前端后退役由执行状态驱动的逐 Turn 正文订阅。
- 核验 Trace、输出日志、终端和浏览器已有的读取、重放及帧流控边界。沿用现有专用协议，将验收重点放在来源积压、连接积压和实际后端读写量。

## Capabilities

### New Capabilities

### Modified Capabilities

- `cross-end-state-sync` 涵盖源所有者、插件观察端点、观察预算及恢复边界，并细化 MCP、持续任务、执行控制、Thread 正文、工具测试和 Node Debug 的观察合同。与 `converge-realtime-subscription-recovery` 合并时继续使用该变更的单份重试预算。
- `workspace-file-transfer` 更新文件面板和 Composer 的任务状态恢复合同。按 `adopt-copyparty-for-workspace-files`、`unify-file-transfers`、本变更的顺序合入规范。沿用任务账本和交付规则，以本变更收敛共用的面板条目及观察恢复合同。
- `resource-file-operations` 规定文件区目录失效、精确操作回执观察及本地待办唤醒。

## Impact

- 工作区文件操作、任务状态存储、文件 watcher 和 Workbench 的文件区、文件传输面板与 Composer。
- 插件现有服务声明、Node SDK、Gateway 插件代理及宿主前端的实时订阅。首个产品 SDK 调用方是终端资源状态流。
- Backend 消息流 owner 与 Web／Workbench 的 Transcript 订阅。正文活动及结算沿 `unify-thread-task-turns` 的身份和展示合同交付，执行命令和队列仍使用原控制入口。
- 页面继续复用 `/api/gateway/realtime`。二进制文件链路、PTY、浏览器画面和 DAP 各沿原入口。上传续传、发布结果、草稿引用及权限继续由原 owner 管理。
- 文件操作数据库退役只用于观察的事件记录。实现前须核定调用方与支持的版本来源，并沿原存储 owner 管理结构切换。
