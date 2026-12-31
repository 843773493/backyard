# 目录用途

`components/workspace/gateway/` 存放 Gateway 控制面的专用组件：原生设置内容 GatewaySettingsContent、连接列表 GatewayConnectionsPanel、内嵌 SSH 编辑器 GatewayConnectionEditor、设备授权对话框 GatewayDeviceAuthorizationDialog、入站访问面板 GatewayInboundAccessPanel、诊断面板 GatewayDiagnosticsPanel、背景资源 GatewayBackgroundAssets，以及工作区分组纯逻辑 gatewayWorkspacePresentation。

`channels/` 中的 ChannelMonitorPanel 监看聊天与投递，ChannelSettingsPage 管理插件贡献、注册和账号；ChannelBindingDialog 固定会话树节点目标。useChannelSnapshot 仅维护实时快照镜像，修改交原 Gateway API，绑定 CAS 固定用户选择时的修订，冲突不覆盖输入。

日志查看与原记录定位统一交给 `backyard.output.openLog`，设置页只展示日志与遥测配置，进程概览和诊断入口归底部面板，不读取或保存日志正文。

本目录与相邻子包的边界：

- `components/workspace/`：工作区会话级组件（文件、编辑器、预览）的平铺实现，本目录只承载 Gateway 控制面单一目标的渲染与交互。
- `components/panels/`：可停靠面板容器；本目录的组件不是停靠面板，其日志展示纯逻辑仍复用 `components/panels/gatewayLogPresentation`。
- `components/shell/`：应用外壳；本目录只消费其 WarmConfirmProvider。
- `components/overlays/`：通用浮层；GatewayDeviceAuthorizationDialog 是 Gateway 专属对话框，暂不并入。
- `state/display/`：展示态镜像；本目录不保存任何 Gateway 业务权威状态。

# 可修改内容

- 原生设置内的连接、入站访问与背景资源，以及底部面板的运行时和诊断展示。
- Gateway 工作区分组的纯展示逻辑与相关组件测试。

# 不可修改内容

- 不定义 Gateway 协议类型权威（来自 `types/backend` 与 `gatewayApi`）。
- 不在本目录实现 Gateway 转发、生命周期编排或 `.bkyd/` 业务数据读写。
- 不吞掉请求错误；错误必须显式呈现。

# 规范

- Gateway 数据只以 `gatewayApi` 返回为准，不在本目录伪造成功状态。
- 导入共享模块使用显式相对路径，禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 修改本目录后需要运行 `bun run --cwd src/clients/web build`。

配置管理内容嵌入原 Settings Pane，运行时和诊断嵌入原生底部面板；分类、范围及主工具栏由 Workbench 提供，不再挂载独立控制中心。连接与设备授权归入口 Gateway，运行管理按明确目标筛选；业务 writer 与原确认流程保持唯一。列表刷新只更新对应读取，不能按 revision 重建表单或一次性凭据展示；关闭连接信息后才释放该展示态。

连接目录通过统一实时入口观察原 registry 的提交，空闲不轮询。连接参数草稿固定打开时的修订，远端更新不能覆盖输入；冲突显式重读。SSH 列表只枚举别名，选中后解析单项；测试不配对、不保存授权。连接改名不重建隧道，配置来源仍由原 source writer 修改。

业务目录以 registry 修订拒绝迟到快照，不另维护请求版本。操作失败与提交后的界面刷新失败分别呈现；普通目录推送不得抹掉操作提示，显式刷新可重新读取。订阅、测试及草稿的生命周期属于当前 Pane，关闭只取消该 Pane 的观察和临时测试，不停止既有 Gateway 连接。
