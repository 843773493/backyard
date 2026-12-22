## Why

现有 Browser 适合 Agent 操作和会话内查看，但单个网页的画面不包含 Chromium 原生界面；临时页面恢复也不能代替长期使用的浏览器资料。用户需要在同一远端浏览器里日常登录、管理标签和使用扩展，同时继续用 Backyard 查看网页、拾取元素和调用现有 Browser 工具。现有进程统计无法回答整个 Backyard 实例（含 Chromium 等受管子进程）占用了多少 CPU 和内存。

## What Changes

- 在目标工作区提供一个用户主动启用的「持久浏览器」：由目标主机运行有界面 Chromium，由 Chromium 自己保存站点登录态、设置、受支持的扩展及原生密码保存数据。区分停止运行、关闭窗口视图和删除资料。
- 工作区 Browser 入口统一列出持久浏览器、普通 Browser 资源及其标签来源。打开完整原生窗口和在 Backyard 查看／拾取是同一持久实例、同一网页的两个视图；会话内仍可独立操作，独立编辑器 Tab 和完整窗口均按需打开。
- 保留已有 CDP、元素拾取、HTML、截图和录制入口；不替换 Chromium，不重做会话浏览器布局。普通 Agent 工具保留已有复用、`forceNew` 和 `retention_scope` 语义，不会默认导航或接管已登录浏览器；使用持久标签时走明确的资源目标。
- 在持久浏览器内提供「最近活动」，展示 Browser owner 可确认的操作及结果。有执行上下文才归因到 Agent；不能确认则显示未知来源。不记录输入内容，不把活动视图当作安全审计。不新增 Agent 权限字段、默认拒绝、审批或沙箱。
- 扩展现有运行时诊断：每个目标 Gateway 直接读取本实例的系统进程组计数，展示整组 CPU／内存及既有服务明细。首版只支持 Linux 上归属已核验的进程组；Windows／macOS 保留原明细，标明整实例总量暂不可用。插件和 Backend 不为此采样或上报；此能力独立于 Browser 最近活动、画面订阅和资源回收。
- 首版交付以真实 Linux 目标端的完整原生窗口及 Web 工作台链路为准，含现有远程工作区入口；其他目标平台不因可显示 Web 而自动宣称支持。网站凭据保存和重开填充用确定性测试站点验收，不要求真实第三方账号；不承诺浏览器账号同步、Windows Hello 或企业设备登录。

## Capabilities

### New Capabilities

- `persistent-browser-workspace`：目标工作区的 Chromium 持久资料、同页的原生窗口与 Backyard 视图、统一页面索引和有界活动可见性。

### Modified Capabilities

- `workspace-persistent-resources`：用户直接在工作区创建持久浏览器时没有来源 Thread；保留既有 Thread 所建资源的来源、关联和回收规则。普通 Browser、会话布局及录制合同继续适用。
- `runtime-launcher`：从现有实例监督边界提供整实例资源统计，沿原 Gateway 诊断设置、诊断界面与共享实时通道交付。

## Impact

涉及 Browser 插件运行时、页面索引与操作队列，Backend Browser 资源 owner 的操作事实及关联，共享 Browser attach 视图、工作区 Browser 面板和原生窗口传输。Gateway 复用目标路由及常驻业务实时通道，不管理 Chromium 资料或重算操作结果。新增运行依赖需按既有交付流程验证；不增加 Agent／模型设置项、工作区资料同步服务或历史浏览器数据迁移。

Launcher／原进程管理层只提供实例计量边界，整实例采样、快照和发布在目标 Gateway 的原诊断链。插件 SDK 的现有单进程明细及 HTTP 诊断不变，不要求插件新增 SDK 接入，也不新增采样进程、独立统计存储或插件私有统计配置。
