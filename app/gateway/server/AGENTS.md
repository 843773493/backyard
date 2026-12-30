# 目录用途

`app/gateway/server/` 存放 Gateway 服务启动装配与透明代理路由实现。

# 可修改内容

- Gateway 注册表和托管运行时的启动恢复流程
- 工作区 API 的 HTTP、NDJSON 事件与有限 SSE 透明代理路由
- 仅服务于 Gateway 入口装配的辅助函数
- `attach_assets.py` 发布产品 Browser／Terminal attach 页面及共享协议资产。插件服务访问由服务代理按原权限处理。
- `developer_tools_proxy_policy.py` 声明 Terminal／Browser 的 Gateway 服务代理权限及流式行为。服务代理和具名命令由运行管理组件解析原实例与端点。
- `file_transfer_proxy.py` 声明文件传输的流式行为和私有接收服务接线。目标 Gateway 校验连接，目标 Workspace 核验传输归属与发布资格。
- `reverse_desktop.py` 只将原联邦通道已授权的反向桌面请求交给 `service_plugin_proxy.py`，不接受任意插件或 URL。写入响应前按块复核原连接许可。
- `management_routes.py` 是扩展与 MCP 插件服务共用的目标路由解析；沿原登记和路由引用冻结 Gateway／Backend／显式连接，联邦入站不得再次 Relay。MCP 插件安装与运行使用 Gateway 的通用插件包 owner；外部 MCP 仍按工作区连接配置经 Gateway 代理。

# 不可修改内容

- 不实现 Agent、会话或工具业务逻辑
- 不直接读写工作区 `.bkyd/` 业务数据
- 不在此目录维护浏览器前端展示状态

## 按需维护

[MaintenanceCoordinator](maintenance_coordinator.py) 串行调度 Gateway 可延后的维护单元。参照 [插件包保留流程](../lifespan.py)，装配时 `maintenance.register(MaintenanceUnit(owner_id, run_once))`，引用变化时 `maintenance.schedule(owner_id)`。回调须幂等，删除资格归原 owner。暂停阻止后续领取，失败保留到显式重试。登记本身不提供持久化或定时触发，固定周期工作见 [SDK 周期维护](../../core/AGENTS.md#任务归属与周期维护)。

# 规范

- 启动失败和代理失败必须返回或抛出明确错误
- SSH 与本地工作区的持久化权威来源仍由 Gateway registry 管理
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

- 受管 HTTP 进程统一使用 `app.runtime.http_server`；Gateway lifespan 可交付 listener-ready 启动回调及 `before_http_shutdown` 钩子，分别用于开放恢复与关闭前结清受理中的工作区操作，不再维护 Gateway 专用 runner。

- `realtime.py` 是页面常驻业务事件唯一 WebSocket 入口，控制帧动态订阅原 ASGI/HTTP owner；不实现业务事件、第二事件总线或工作区存储。各订阅独立字节额度与取消，不能因慢日志阻塞其它订阅；租约和迭代器关闭复用原代理生命周期。
- 取消只请求原订阅 task 结束，不在控制帧循环中同步等待慢清理；task 完成后回收登记（含尚未开始就被取消的 task），连接关闭统一等待全部未结清 task，不遗失清理责任。
- 多个入口 Gateway 访问同一目标工作区时，各入口的统一 WS 独立代理到目标的同一事件 owner；业务更新按原 cursor／快照合同分发到全部订阅端。关闭一端只取消它的订阅，不停止目标任务或其它入口；阅读游标、展开和滚动状态不随业务事件跨端同步。
- 跨端管理操作在 `management_routes.py` 的 `management_gateway_route` 取得本次路由，有限响应在 `route.response_budget()` 内读完。只有明确连接编号的本机管理入口复用 `request_selected_gateway`。常驻流将引用交给响应的关闭链。共享观察在自身生命周期内等候，不能读取原订阅者的请求体或继承其握手期限。
- 常驻订阅的路径准入与上游连接池分类通过 `protocol/proxy.py` 消费[路由声明](../../api/AGENTS.md#规范)生成的操作索引及插件公开观察合同；工作区事件、远端日志及插件贡献／状态观察使用专用流连接池，不能挤占普通 API。管理路由的观察停止信号由 `management_routes.py` 统一发出，不在各业务中重复监听 registry。
- 远端路由身份跟随连接启停与实际 runtime 换代，显示名称或配置游标变化不能中断观察；流清理保留原始外部取消，清理完成后才归还引用。
