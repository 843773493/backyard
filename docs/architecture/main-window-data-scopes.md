# 主窗口区域与数据层级

主窗口采用原生 Workbench 外壳。会话以 Thread 编辑器打开，可使用原生标签、编辑器分组和分屏。资源区嵌在各自的 Thread 编辑器内，跟随该编辑器的工作区、会话和 Thread。

## 归属规则

| Workbench 区域 | 数据范围 | 内容 |
|---|---|---|
| 活动栏与主侧栏 | 各原生视图的范围 | 资源管理器中的「会话」提供 Gateway、连接、工作区与会话导航。「文件」和「源代码管理」共享独立的工作区浏览目标。搜索、扩展等沿用原生入口。 |
| 编辑器区 | 每个编辑器输入绑定的对象 | Thread、文件、设置和管理详情等使用原生编辑器。Thread 编辑器的右侧资源区展示该会话的文件、关联任务、Thread 和团队，以及当前 Thread 的运行关联资源。 |
| 辅助侧栏 | 原生 Workbench 视图自己的范围 | 产品在此的全局 Agent 视图仍是 TODO，每个 Thread 的资源在自己的编辑器内展示。 |
| 底部面板 | 运行视图使用面板选择；各原生与独立视图沿自己的数据范围 | 「任务」、终端、浏览器、端口、MCP 连接等按面板工作区展示。原生「输出」按通道显示，工作区日志按面板范围筛选。「文件传输」有自己的范围筛选。 |
| 扩展窗口 | 每个编辑器或视图的原对象 | 使用独立的 Workbench 窗口承载浏览器等编辑器，可同时打开不同来源的资源。 |

### 交互规则

- Thread 编辑器右侧的「文件」在有预览时优先保留正文空间。内部分隔线调整目录树，外部分隔线调整整个资源区。拖动、方向键和双击复位共用 [ThreadSash](../../src/clients/workbench/src/sessions/threadSash.tsx)，宽度随原 Thread 编辑器布局保存。空间不足时单栏查看，返回目录不丢失宽屏偏好。
- [文件预览](../../src/clients/workbench/src/sessions/resourceView.tsx)打开 HTML 默认看已保存网页，明确定位行号则看源码。网页使用目标工作区的临时受管浏览器；切回源码、关闭或卸载时释放。独立文件编辑器默认显示源码。标题栏、标签与源码右键、文件树右键可在当前组或侧边打开 [HTML 预览](../../src/clients/workbench/src/resources/htmlPreview.tsx)。可见预览在原 HTML 文件保存后刷新，已有浏览器中的「打开 HTML」沿原实例导航。文件范围和相对资源见 [HTML 授权设计](../../openspec/changes/converge-browser-workbench-surface/design.md)。

- 未保存面板选择时，默认取本地目标的默认工作区。面板独立保存连接和工作区选择，导航激活与会话焦点不改写它，面板选目标也不激活导航工作区。显隐、标签位置和尺寸沿原生 Workbench 布局存储。显式连接交入口 Gateway 解析。[面板选择](../../src/clients/workbench/src/panels/workspacePanelState.ts) · [跨端路由](cross-end-routing.md)
- 底部「任务」管理所选工作区的持久任务。Thread 编辑器右侧的「任务」只显示该会话关联项，二者复用同一任务对象和操作。目标与调度由工作区后端维护。[面板注册](../../src/clients/workbench/src/agent.contribution.ts) · [Thread 资源区](../../src/clients/workbench/src/sessions/resourceView.tsx) · [持久任务界面合同](../../openspec/specs/persistent-task-management/spec.md)
- 右侧资源区的「Thread」展示主线程、子线程及报告。「团队」按 Session 展示成员和团队任务。状态栏从当前 Workspace 的团队插件读取摘要并定位所选团队，团队成员根据 Thread 身份读取与主、子线程相同的活动摘要。原委派报告、团队任务和当前活动分别展示。分屏通过[会话目录](../../src/clients/web/src/hooks/session/useSessionDirectory.ts)共用同范围的观察与读取，普通目录、报告和成员查询独立核对水位。[普通目录](../../src/clients/web/src/hooks/session/useChildThreadLoader.ts)首屏可操作后继续读取剩余页，未加载的行不能视为删除。分页和精确补读使用 [Session 控制库摘要](../../app/core/session_control_thread_catalog/AGENTS.md)，原报告正文按需读取。[团队目录](../../plugins/team/service.py) · [团队面板](../../src/clients/web/src/components/panels/sessionPanels/SessionTeamPanel.tsx) · [团队合同](../../openspec/changes/control-session-team-tasks/specs/session-team-control/spec.md)
- Composer 上方的状态栏与 Thread 编辑器使用同一来源。Workspace 保存该 Thread 的共享失败确认，经 Gateway 实时订阅交付。展开和阅读位置由客户端持有。留言、待发、任务与审批继续使用原领域操作，MCP 授权从所属工作区读取。[状态栏入口](../../src/clients/web/src/components/composer/ThreadStatusBar.tsx) · [Workspace 确认入口](../../app/api/thread_notices.py)
- 编辑器位置、分屏和窗口切换属于客户端布局，资源操作继续沿编辑器输入捕获的 owner。新增入口时明确其资源属于会话、Thread、工作区还是 Gateway。[管理导航合同](../../openspec/specs/harness-management-navigation/spec.md)

### 工作区运行资源的交接

**当前实现**中，[终端和浏览器工具](../../app/services/business/workspace_resources/operations.py#L158)要求调用 Thread 已关联资源，[终端模型续读](../../plugins/developer-tools/src/terminal/server/terminalSession.js#L356)共用一个输出位置。[MCP 连接管理](../../app/agents/tools/connections.py#L62)已按工作区内的 `server_id` 连接或断开，授权完成后的继续执行才定位原 Thread。

**迁移目标**见[工作区资源协作合同](../../openspec/changes/coordinate-terminal-browser-lifecycles/specs/workspace-persistent-resources/spec.md)。同一工作区内，Agent 拿到公开资源 ID 就可以通过已有工具操作该实例。人类可通过对应面板操作同一实例。Thread 列表只决定默认展示哪些资源，资源能保留多久由来源和保留范围决定。无需为了交接先关联、提升或申请控制权。

例如 A 启动临时终端并把 ID 发给 B，B 可直接续读、输入或停止，双方各自续读同一份输出。只有需要在 A 卸载后继续保留时才选择「保留到工作区」。这不会把托管进程转换成可跨应用重启的独立命令。MCP、调试和插件服务沿各自的公开 ID 和原操作入口复用相同原则，工作区选路、工具策略、上游登录及实际运行状态仍由原模块核验。
