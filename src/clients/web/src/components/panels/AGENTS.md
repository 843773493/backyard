# 目录用途

存放主窗口与扩展窗口的各类面板容器组件：聊天面板，以及面板共用的 Gateway 日志展示纯逻辑（gatewayLogPresentation），负责把对应数据渲染成可停靠的面板 UI。可重连资源树族已下沉到 `components/panels/resourceTree/`，底部面板族已下沉到 `components/panels/bottomPanel/`，会话与子线程面板族已下沉到 `components/panels/sessionPanels/`，只读诊断面板族已下沉到 `components/panels/inspectionPanels/`。

本目录与相邻子包的分工边界：

- `components/chat/`：聊天回合内部的渲染单元（ChatTurn、虚拟滚动等），本目录的 ChatPanel 只做列表容器与分页编排。
- `components/agentSessions/`：Agent 会话树与筛选菜单内部实现，本目录的 AgentSessionsPanel 只做面板级组合。
- `components/workspace/`：工作区文件与端口等面板实现，工作台的 `workspacePanelView.tsx` 直接挂载端口面板，不再保留底部标签包装组件。
- `components/eventQueue/`、`components/contextInspection/`、`components/gatewayExtensions/`：各自专属面板的进一步拆分子包。
- `components/panels/resourceTree/`：会话与 Gateway 可重连资源树的面板、行组件及其测试。
- `components/panels/bottomPanel/`：原版工作区面板复用的终端、服务输出与 Browser 内容；标签和外壳由 Workbench 提供。
- `components/panels/sessionPanels/`：会话导航、Session 内的 Thread 列表与选定报告展示。
- `components/panels/inspectionPanels/`：事件视图、请求视图与 Agent State 只读诊断面板。
- `components/overlays/`：AnchoredOverlay、WarmActionDialog、SessionNameDialog 与 SessionContextForkDialog 等覆盖层和对话框；锚定定位仅在浮层打开时挂载。

# 可修改内容

- 各面板的布局、可见性渲染与数据到视图的映射。
- 面板级分页、滚动与交互入口。
- 面板共用的资源树行渲染与 Gateway 日志展示文案归一。
- 与上述逻辑直接相关的组件测试。

# 不可修改内容

- 不定义后端协议类型的权威来源，不复制业务状态权威。
- 不吞掉数据错误；错误必须显式呈现。
- 不在本目录实现面板内部的深层子组件（应放入对应子包）。

# 规范

- 业务数据只以 API 返回和事件流数据为依据，不在本目录伪造成功状态。
- 导入共享模块使用显式相对路径，禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 修改本目录后需要运行 `bun run --cwd src/clients/web build`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
