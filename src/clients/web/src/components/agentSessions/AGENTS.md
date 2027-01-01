# 目录用途

存放 Agent Sessions 面板的子组件，负责会话按钮、工作区会话分组、会话资源浏览器及其上下文菜单。

`SessionResourceExplorer.tsx` 按已加载的可见行建立选择，`CatalogSelection.tsx` 消费菜单打开时的目标快照。整理经 `placeCatalogNodes` 一次提交，归档和删除依各自生命周期逐项处理。显式已读只交给当前工作台的 `threadAttention`。会话资源树与搜索结果由同一浏览器渲染；导航层级派生、拖拽/放置状态机和两条归属层级各自的放置提交链由 `useSessionResourceTreeNavigation.ts` 提供（Gateway 工作区导航链 `performWorkspaceDrop` 与会话目录链 `performSessionDrop` 状态机共享、提交与回滚互不渗透），右键菜单与对话框由 `SessionResourceOverlays.tsx` 提供，拖放决策纯函数位于 `sessionResourceDrag.ts`。

**待归位（下一阶段输入）**：本组件实际渲染的是左侧侧边栏的 Gateway 工作区导航树（工作区激活、父子关系、启停、Gateway 重连、连接管理入口），按 AGENTS.md 应属 Gateway 层级，与会话目录树的会话层级归属交叉；两条层级目前共处同一文件与同一渲染入口，尚未拆分。

# 可修改内容

- Agent Sessions 列表、工作区分组和侧栏局部交互组件。
- 仅服务于 AgentSessionsPanel 的小型展示组件和类型。

# 不可修改内容

- 不实现后端 API 协议或会话状态权威逻辑。
- 不在本目录处理全局布局、资源预览或 Composer 行为。

# 规范

- 例如移动和分组共用 `CatalogSelection` 的目标选择器。跨父时明确选择分组目标，选取路径和分页结果须来自同一目录版本。批量管理在每项发起前核实原目标，已提交的结算由原业务继续。已读、复制等本地操作不依赖写入资格。
- 目录动作已带 `ReportedError` 回执时不重复通知；混合复合错误包含未报告原因时仍须交给宿主展示。

- 组件职责要窄，复杂排序、筛选和持久化逻辑优先留在 state/hooks 或上层协调组件。
- 产品文案、ARIA、提示和诊断摘要消费共享 i18n 资源；用户命名及后端原始诊断保持原文，不按译文判断状态或控制重试。
- 会话与工作区右键操作的失败通过显式 `onError` 回调交给宿主，保留发起操作的工作区及会话身份；普通进度和成功文案使用 `onStatusChange`，不按文案猜严重程度。
