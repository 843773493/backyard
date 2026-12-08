# 目录用途

存放 Gateway 与真实工作区后端、受控下游工作区服务之间的集成测试。

## 可修改内容

- Gateway HTTP 路由、导航和 Session Generator 的集成测试。
- Gateway 集成测试专用的下游服务替身。

## 不可修改内容

- Gateway 内部单个类的单元测试。
- 不使用下游替身的完整 Gateway、SSH 或 Docker E2E。

## 规范

- `test_maintenance_performance.py` 运行真实 Gateway 与 Backend；`maintenance_app.py` 仅在测试组合中暴露原活动 owner 的一次清理，复用真实数据库与锁，不建立第二个 owner。采集子进程固定三批各 10000 条过期／100 条有效记录、20 个并发分页请求和一次清理，硬超时 60 秒；保留全部响应、request_id、大小、延迟和实际重叠样本，不用屏障或 sleep 制造性能竞争。该测量不替代维护在途读取保护的正确性测试。
- `test_maintenance_concurrency.py` 使用独立测试组合缩短活动维护周期，在原存储 worker 入口设置屏障；经真实 Gateway 读取同一活动表，再释放原 SQL 并核有效记录保留。它不提供性能样本，不修改生产周期、SQL 或引用资格；引用保护由原 owner 场景验证。

- Gateway 本身必须作为真实独立进程启动。
- 只验安装、重绑与卸载的场景复用 `plugin_control_gateway`。只有依赖工作区业务的场景才启动对应 Backend。
- 下游替身必须作为独立本地 HTTP 服务启动并显式清理。
- 导航 scope 下游装具在启动成功前由 `ExitStack` 管理日志，成功后由返回句柄接管；就绪失败或中断仍释放进程和全部日志，清理失败独立汇总并保留启动异常。诊断引用原始日志路径，不全量读取追加日志。
- 正式产物写入 `out/tests/integration/gateway/`。
- `test_search_provider_lifecycle.py` 通过独立 Gateway 与 A/B Backend 验证原 Provider 的注销、服务关闭和同类别版本交接。`search_lifecycle_app.py` 仅在测试组合中观察原 canonical 查询的准入 worker，以原 Session OS 锁探针核安全结算；关键历史由产品消息入口及统一 model_stream 生成，不新增生产控制接口或替代查询实现。
- `test_federated_search.py` 的服务通过公共 `TestFilePorts` 独立申请并持有实际端口；所有消费者读取同一计划，不另做首选／备用扫描或重复租约，不终止未知进程或改变原搜索断言。
- `test_search_scope_changes.py` 复用现有双后端装具与正式搜索 SDK；经产品创建 Session／保存独有文件正文／删除登记，Gateway 停止后沿原 registry owner 准备有真实 UUID 的新离线目标。核 all 的冻结范围、移除后同名但不同 UUID 的新登记和实际后端分发，不将该控制面准备作为新增工作区管理 UI 的验收。
- `test_resource_search_tools.py` 在无浏览器的真实 Gateway／双 Backend 中，经产品创建、移动入口生成 A/B 同名 folder 和 Session，交错读取各自 roots、children、breadcrumb 与独立 cursor；核跨 owner 续点拒绝、origin／集合／all 的实际分发和重启后单分支续查。模型场景沿原消息入口、model_stream 和插件工具验证控制面发现与正文查询；可复用已准备的不可变插件包，Home、端口和运行实例仍逐测试隔离。
- `test_mounted_file_targets.py` 复用共享 Backend fixture，经真实注册及整组重启建立双挂载；文件引用、并发读写和未注册目录绑定均经产品 HTTP 入口验证，原生正文不作资源目标。工作区和端口沿当前测试文件隔离，不使用共享开发服务。
- `test_codex_tui_mcp.py` 只在用户配置的 `tui-mcp` 命令可用时运行；Gateway 持有正式 stdio 桥及外部子进程，Backend 通过该 Gateway 的 Streamable HTTP 服务调用。命令参数和环境值经原私有输入 owner 的环境引用交付，不执行单独 stdio 预探针；缺少配置或命令时明确跳过。

`test_gateway_launcher_handoff.py` 通过真实 Launcher、Gateway 和受管工作区运行；`runtime_logging_controls.py` 驱动 Gateway、Backend、Launcher 和可选 Extension Management 的原有控制入口及真实用户配置 watcher。它建立 Terminal／Browser 资源并验证日志热应用期间资源身份与运行状态不变；这些资源由插件 owner 管理，不作为独立 Backend 辅助进程或日志目标。核对实际日志目标的私有认证、实例／revision 冲突、真实配置热应用、DEBUG 落盘、WARNING 过滤及换代后的旧实例拒绝，观察结果保存到本测试 `artifacts/runtime-logging-*.json`。其 Web 驱动 `clients/web/runtime_logging_diagnostics.mjs` 使用同一现场，经真实 Gateway 初始化并打开日志诊断，产物仍归父测试目录。两个工作区通过真实注册和受控重启共享 Backend；这项正常热应用验收不代替真实失败补偿。

该页面使用 `web_workbench_assets` 构建正式 Workbench，由 Launcher 的 Gateway 托管。日志诊断从原生设置的日志与遥测分类进入，按管理内容 ShadowRoot 定位；保留原进程实例、revision 和 request_id 断言。HOME 与产物按运行和 pytest 节点隔离；handoff 后按 Launcher 原有退出期限等待旧进程完成连接排空，不用固定睡眠判断退出。

`test_gateway_logging.py` 使用显式 `runtime_logging_app.py` 测试组合，仍运行真实 Gateway、受管 Backend／Node、HTTP 校验和 SQLite 事务；保留 Terminal／Browser 插件完成统一日志热应用后的原失败补偿场景。故障只让发出的前置条件过期，不替换进程状态或写入业务结果。终端验收通过模型回放驱动真实 `exec_command`，同时核 wire、canonical、用户定点详情与工作区专用记录。测试组合不进入产品启动入口，模型响应复用统一 model_stream 资产与编码。

- Gateway 测试组合包装产品 lifespan 时必须原样 yield `state`，保留 `after_http_startup` 与 `before_http_shutdown` 回调供 runner 调用；不得用已退役的 Extension Management owner 替代生命周期状态合同。Backend 测试组合仍沿 Workspace 生命周期。

- `terminal_plugin_page.mjs` 还用实际 React 观察 hook 和正式 attach 页面验证六个嵌入终端：同工作区单逻辑source与页面单业务WebSocket、跨真实60秒对账静止65秒零补读、增减单项不扰动其它视图、按资源变化、一次摘要读取503后的提示恢复、卸载释放及普通请求可达。PTY字节连接独立，不计作事件订阅；503仅注入指定资源的一次读取，健康请求仍限3秒。测试宿主页只负责装配，不替换Gateway、Backend、插件或资源请求，不代替完整Workbench布局验收。
