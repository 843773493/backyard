# 目录用途

主窗口底部面板的 Workbench 宿主。

## 可修改内容

范围工具栏、面板选择、终端／Browser 挂载、工作区后端与诊断视图和原 Output 日志服务。

## 不可修改内容

不得用焦点会话替换面板独立范围。终端、浏览器和持久任务的业务生命周期由各自的 owner 管理。

## 规范

原版面板布局保存显隐、标签和尺寸。动作交既有资源 owner，主题取 Workbench 公共配色。

主窗口底部面板的终端／Browser 管理按钮通过原资源 Hook 的临时句柄进入同一资源 Command，保持所选 owner／revision。命令不重复请求已挂载组件的工作区列表，不在 React 宿主新建 writer；原控制错误和身份失效通过所属通知出口显示。

Browser 面板只在可见时挂载其 attach；关闭面板不关闭工作区 Browser。「在编辑器中打开」使用原资源身份，「截图与录制」按面板所选工作区读取已发布产物，均不借用焦点会话。

独立授权入口沿用 `?mcp_workspace=` 契约启动完整 Workbench，经原 MCP 列表与详情管理冻结目标；面板选中精确 owner 后展开 MCP 视图，不激活导航工作区。私有 OAuth 回调由构建复制 Web 唯一源文件，不能加载应用或将参数写入存储。

工作区后端和诊断使用底部面板选择的目标。查看诊断可限定工作区，查看日志交原生 Output。「工作区后端」定位所选工作区所属的后端进程，后端操作位于卡片标题区，工作区加载和卸载位于所选工作区行。操作确认列出本次影响的工作区。命令不依赖导航视图；执行失败交 Workbench 通知，关闭面板不丢失结果。公共工具栏只导入面板范围声明，视图注册由入口显式加载。

按 [gatewayServiceViews.tsx](gatewayServiceViews.tsx) 用原生 `registerViewContainer`、`registerViews` 和 ViewTitle 动作。标题、页签、菜单交给宿主。内容用 `import { ReactSurface } from '../react/surface.js'`，只传业务布局样式。服务插件沿已有展示声明，由宿主渲染。面板无需向主题模块登记 ID，也不订阅配色变化。
