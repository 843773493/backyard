# 目录用途

集中存放真实 E2E 进程使用的外置控制面与受控组合：pytest 进程拥有测试控制服务，真实 Backend、Gateway 和浏览器客户端通过显式地址、token 与环境变量接入。

```text
e2e_control/
├── harness.py             控制服务、进程租约、phase、时钟和精确回放计划
├── runtime_ports.py       无应用副作用、显式控制地址的 ID/phase/时钟端口
├── backend_app.py         绑定受控 ID、phase 与时钟的真实 Backend ASGI app
├── fork_transfer_backend_app.py  指定 Fork 分块响应中途断流的真实 Backend 组合
├── derived_write_backend_app.py  观察工具结果预分配后与命名结果交错的提交窗口
├── tool_observations.py   真实 canonical 工具结果接纳观测
├── tool_timing_backend_app.py / media_timing_backend_app.py / tool_timing.py  仅在计时进程观测实际工具函数，按原调用身份汇总
├── warm_turn_seed.py / warm_turn_timing.py   热续聊诊断快照、模型请求核对和延迟判定
├── communication_backend_app.py  在同一受控 Backend 安装通信故障及工具结果接纳观测
├── voice_backend_app.py          单次语音录放的 HTTP 和双向事件观察组合
├── gateway_app.py         连接受控 Backend ASGI app 的真实 Gateway app
├── mcp_stdio_server.py    通过真实 stdio 暴露可控外部工具目录与通知
└── browser_client.mjs     浏览器端控制客户端、fork deadline 状态机和 watchdog 协议客户端
```

## 可修改内容

- E2E 控制协议及 pytest 所拥有的时钟、进程租约、phase barrier 和资源观测。
- 绑定控制协议的真实服务组合与浏览器控制客户端；deadline watchdog 的进程身份和终止操作由 `tests/support/fork_deadline.py` 按宿主平台执行。

## 不可修改内容

- 不放生产应用、普通测试替身或产品业务规则。
- 不让真实服务静默回退到替代服务；控制地址、认证 token 或必要配置缺失时必须明确失败。
- 不因文件迁移保留旧模块路径重导出或兼容 shim。

## 规范

- `harness.py` 是控制状态的唯一权威来源；Backend 和 Gateway 只能通过显式控制协议读取或报告状态。
- 进程租约必须验证 PID 与进程创建时间，端口和输出根由调用测试明确传入。
- Linux 租约在整个场景中持有 REUSEADDR 的非监听绑定，使自动客户端不能抢走尚未启动或已停止的服务端口；真实服务自行监听，不使用 REUSEPORT 或代理代替业务连接。获取失败及退出失败均释放本次绑定，仍保留原错误及需要诊断的租约文件；其它平台尚未验证该绑定移交语义。
- `E2EProcessLease` 仅负责绑定保留、进程身份记录及释放核验；随机选择和跨进程端口锁统一由 `tests/support/ports.py` 持有。业务场景只能申请 `TestFilePorts`，不能额外扫描候选或重复创建租约。Linux 服务须使用 REUSEADDR 接管非监听绑定；其他平台的绑定移交语义仍待原生验证。
- 同一回放计划中若后台派生执行与用户 Turn 会并发取号，用 `origins` 按准入来源匹配对应调用身份；同一来源仍按计划顺序消费，不放宽请求参数校验。
- E2E 服务组合继续使用真实应用 lifespan、真实传输和独立进程；控制协议只提供确定性时钟、identity 与同步屏障。
- 支持 SIGUSR1 的宿主上，测试 Backend composition 注册 faulthandler；失败诊断只能通过 fixture 持有且仍存活的 Popen 采集线程栈，不按端口或日志 PID 向未知进程发信号。
- 测试专用 sink 只在真实 owner 接纳结果后报告 `test.tool_result.accepted`。异步批次此时可能仍在排队，验证提交或恢复时须核对原持久化记录。不得变异生产类方法或补写业务事实。
- 新文件按运行角色命名，并同步更新 `tests/support/AGENTS.md` 中的树形索引。
