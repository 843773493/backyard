# 目录用途

`test_artifact_lifecycle.py` 通过独立 pytest 进程验证统一现场 owner；子项目、原始输出和收据留在本用例的 artifacts，正常完成的子进程 runtime 才被回收。共享 fixture 结束时的现场明确区别于单用例结束现场，SQLite 用真实 WAL 验证完整保留。

验证测试运行设施自身的跨模块、真实子进程和本地传输行为，包括进程归属、端口冲突及退出清理。

```text
harness/
├── test_boundary_display_fixture_lifetime.py 历史边界展示及聊天装具的准备、诊断及清理失败回收
├── test_catalog_fixture_lifetime.py          Catalog 根路径、owner 复用与隔离释放
├── test_cua_voice_inputs.py                 隔离桌面的焦点、位置与身份核验
├── test_e2e_control_phases.py          真实 TCP phase 复用、并发屏障与断线清理
├── test_chromium_temporary_environment.py    Windows 长路径的短 junction 归属与中断清理
├── test_gateway_launcher_control_endpoint.py 原生控制端点的监听、身份与清理
├── test_gateway_readiness.py                 Gateway 就绪探针的认证与 HTTP 拒绝
├── test_http_server_lifetime.py              公共HTTP服务、generation协议与manifest准备失败回收
├── test_inprocess_model_replay.py            同一事件循环的 owner 重建与真实 SDK client 隔离
├── test_integration_gate.py                  跨 worktree 三名额、pytest 排队、强杀与同文件隔离
├── test_manual_browser_fixture_lifetime.py   手动连接装具的 Chromium/context/page 逆序释放
├── test_matrix_process_cleanup.py            矩阵退出、中断、宽限到期与隔离进程组回收
├── test_native_command_guard.py              共用原生命令监督器的标准流、期限、内存与后代回收
├── test_fork_watchdog_process_tree.py         真实矩阵内看门狗到期、控制错误与原生进程树核实
├── test_model_http_assets.py                 模型 SDK 的真实 HTTP 服务、请求与响应验证
├── test_model_metadata_refresh.py            HTTP 模型目录延迟出现后的采用与离线恢复
├── test_outbox_fixture_lifetime.py            静态 HTTP/Chromium 装具准备及清理失败回收
├── test_posix_gateway_target.py              POSIX Gateway 启动、健康探测与进程清理
├── test_process_ownership.py                 进程归属、端口替换、静态服务绑定与回收
├── test_process_port_lease.py                Linux 租约保留自动端口、真实服务复用和既有监听者保护
├── test_run_task_source_snapshot.py           源码快照、profile 基线与进程组回收
├── test_windows_gateway_target.py             原生 PowerShell Gateway 启动、健康探测与进程树清理
├── test_windows_target_activation.py           Windows 目标激活生命周期
├── test_windows_target_process_guard.py        Windows Job Object 进程树保护
├── test_windows_target_stop.py                 Windows 目标停止与进程回收
├── test_workspace_readiness.py                工作区身份、HTTP 状态及并行启动失败回收
├── test_workspace_cleanup.py                  Windows junction目标原件与权限保护
├── dev_gateway_readiness.test.mjs              外层 Gateway 等待的 HTTP 期限与 manager 身份
├── dev_service_readiness.test.mjs              开发服务 HTTP 与 detached 就绪记录观察预算
└── e2e_control_client.test.mjs                 JS 控制端口的 TCP 分块、回执与并发隔离
```

浏览器场景保留在`clients/web/`；这里通过准备边界故障验证它的真实句柄生命周期，不重写业务场景。先观察被测装具的释放结果，再由探针回收仍持有的资源，不能用探针兜底制造“装具已释放”的结论。

聊天装具复用历史边界展示的真实 Chromium 探针，覆盖 launch/context/page、事件注册、导航及两级关闭故障，另核截图同步抛错和结果写入失败。核对原始错误、逆序关闭和失败阶段，不能用诊断失败掩盖原场景错误；这些准备边界检查不证明 Gateway 或模型业务执行通过。

开发 Gateway 等待测试使用真实本地 HTTP、隔离就绪文件和明确的 systemctl 状态替身，覆盖挂起、迟到、重试和 manager 替换；不启动或操作用户的 systemd unit，不作为完整开发栈启动验收。

各服务就绪测试直接调用启动器使用的同一等待模块，使用真实隔离HTTP端点与就绪文件；进程状态和系统校时为显式替身。覆盖挂起请求取消、迟到200拒绝、轮询预算、请求头、请求期间进程退出及未消费正文释放；detached记录核对PID、部分JSON和退出诊断。缩短的是本用例的观察预算，生产默认90/120秒保持；不启动开发栈或操作已有服务，不以Linux上的可移植API测试代替Windows/macOS原生验收。

JS 控制客户端测试使用本用例创建的 TCP 服务替身，覆盖跨 UTF-8 字节的分块、合法假值、错误回执、不完整回执及并发请求。它验证传输合同，不调用后端进程控制或启动 fork watchdog，也不把真实 TCP 当成完整业务验收。

无效 JSON、空行和不可读取的 `null` 回执在独立 Node 子进程中验证：异常必须回到原 Promise 的等待方，保留原类型与解析栈；旧版回调崩溃由子进程退出码呈现，不连带终止测试运行器。TCP 服务只属于该子进程，结束时关闭全部连接和监听。

矩阵清理测试从真实Bun入口启动有固定寿命的Python父子进程；后代明确忽略TERM，另有一个独立对照进程组。先记录runner退出后的实际状态，再由fixture兜底清理，不能用兜底制造产品已回收的结论。Linux用`/proc`区分仍执行和僵尸；PID回收属于其父进程，不把僵尸当作仍运行的程序。该组不启动产品服务，不证明Windows/macOS原生进程树行为。

`test_model_http_assets.py` 持有共享模型资产的真实 HTTP 服务、监听线程及请求记录。它独立验证 Chat/Responses 同步和异步 SDK、认证、错误与非流式 JSON；启动和释放失败的资源归属由对应 harness 单测验证。业务场景使用现有精确回放，不反向依赖业务测试的模型服务。

`test_windows_gateway_target.py` 只在原生 Windows 上运行。它在本测试的 `out/tests/integration/harness/test_windows_gateway_target/` 下创建临时仓库、fake Uvicorn 和独立 HTTP 端口，真实执行生成的 PowerShell 启动、健康探测与进程树清理命令；不连接 SSH 目标、不清理共享端口，也不启动用户开发 profile。Linux 上的跳过结果不能作为 Windows 原生验证证据。

`test_posix_gateway_target.py` 在 Linux/macOS 上经本机 `sh` 执行与远端相同的 POSIX Gateway 启动、健康探测和清理命令；用路径含空格及单引号的隔离仓库核对源码测试 Home 初始化、运行 manifest、环境变量和真实 HTTP 健康响应。进程回收另用本测试创建的 Python 子进程核实 TERM 清理与僵尸态识别；不连接 SSH 目标，fixture 最后仍负责回收本用例进程。

## 可修改内容

- 真实进程或本地网络边界组成的 harness 集成测试与专用 fixture。

## 不可修改内容

- 不放纯 mock 的单元测试；它们归 `tests/unit/harness/`。
- 不把 harness 子进程测试作为真实产品用户流程的 E2E 证据。

## 规范

- 元数据页面装具复用边界展示的真实 Chromium 故障探针，覆盖准备、清理、截图及结果写入失败；核原异常、全部资源回收和诊断落盘，不连接业务服务，也不代替 Vite 或 Gateway 页面验收。
- 通过 pytest fixture 注入依赖，所有测试子进程由创建者确定性回收。
- `test_web_workbench_assets.py` 以真实 pytest 子进程、两个模块、平台监督器和显式构建正文替身验证 session 复用及失败缓存；构建替身启动真实父子进程，先按PID及创建时刻核对成功、失败、超时、缺产物和调用方中断后的退出，再由fixture兜底回收。核构建原件和各模块消费收据；不启动产品，不将其作为真实 Workbench 编译或页面验收。
- 就绪HTTP替身在socket绑定后立即登记关闭，线程成功启动后再登记停止和等待；任一释放失败或中断仍尝试其余动作，不对未启动线程调用shutdown/join。HTTP认证、身份和状态断言仍沿真实传输入口验证。
- 只操作本用例创建的进程；端口被占用时保留原所有者并明确失败。
- `test_process_ownership.py` 的 Windows 原生服务器用例经当前 venv 启动真实 Uvicorn，验证普通停止和硬退出均等待实际解释器退出后才能立即复用端口；Linux 跳过不计作 Windows 通过。
- 归属验证中自建的 listener/idle 子进程创建后立即交给 fixture 的 ExitStack，覆盖就绪中断及后续进程启动失败；该栈与被测嵌套 process scope 分开，防止把替代端口所有者也算成被测进程。
- 工作区、日志和运行数据写入镜像路径 `out/tests/integration/harness/<测试名>/`。
- `test_web_diagnostic_response_lifetime.py` 与正式驱动统一用Node／`--expose-gc`，以真实 Chromium 调用正式聊天诊断入口，使用显式 HTTP 正文检验读取后释放；负例仅通过Node模块resolve hook把精确驱动的正文读取替换为旧Playwright缓存读取，证明同一检查会拒绝累积正文，不修改产品或全局原型。同时读取等量成功静态资源，核对已完成请求释放且诊断响应仅保留业务 API。不替代真实 Gateway 完整聊天回归。

- `test_gateway_runner.py`用正式runner独立进程、真实POSIX SIGTERM和新建HTTP连接验证原owner先结清、listener后关闭，并核启动失败／结清失败的非零退出。管理owner为显式门控替身，不证明真实Node安装通过；工作区和原始日志留本文件镜像输出。POSIX／Windows目标命令测试现只生成`app/runtime/http_server.py`入口替身，替代上述fake Uvicorn，不保留旧模块；Windows跳过不计为原生通过。

- Gateway runner的EOF装具验证沿同一正式入口执行真实quiesce/lifespan；超时后进程与回调仍可用，显式释放后再次关闭才能成功，不能靠自动强杀制造正常停机结论。
