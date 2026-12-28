# 目录用途

集中存放通信测试的返回值 probe、多节点联邦装配和进程外故障注入后端。

```text
communication/
├── probe.py          send/read/wait 的显式结果与调用记录
├── cases.py          跨测试模块复用的单端及联邦 pytest 场景装具
├── federation.py     Gateway、Workspace 和 localhost SSH 的组合装具
├── workspace.py      通信及联邦用例共用的工作区与模型回放配置
├── fault_backend.py  由隔离进程加载的通信崩溃屏障与诊断观测
└── legacy_gateway_app.py  隔离 Gateway 握手装配；只省略新操作声明
```

# 可修改内容

- 未配置结果时显式失败的通信 probe。
- 由测试上下文提供端口、工作区和产物根的联邦组合装具。
- 只在显式环境变量启用时安装的进程外故障观测。

# 不可修改内容

- 不放生产通信业务规则或测试用例。
- 不用 probe 返回值冒充真实 Gateway、Workspace、SSH 或持久 owner 的行为证据。
- 不让故障后端在未显式启用时修改产品进程。

# 规范

- 每个联邦节点的工作区、端口和进程都由调用方上下文显式拥有并释放。
- 目标 Gateway 先监听，入口 Gateway 随后配对，最后并行启动各 Backend。Backend 初始化 MCP 时需要访问所属 Gateway。启动失败必须先等所有并行任务移交句柄，再统一释放，不取消尚持有启动线程的兄弟任务。
- 本机 SSH 每次在测试目录生成独立密钥，只监听回环地址。由 sshd 直接写日志，客户端沿用 `capture_ssh_command`，配对沿用 `build_remote_pair_command`，不改宿主 SSH 配置。
- `open_communication_triad` 在各节点经 Gateway 核对本地工作区健康后才交给业务测试。需要通道换代时用 `interrupt_tunnel_to` 中断入口所持有、目标转发端口唯一匹配的 SSH 子进程。手动重连可以复用健康隧道。
- 启动前用公共 `TestFilePorts` 独立申请并持有 Backend、Gateway、辅助服务与 sshd 的实际端口；隧道池显式连续申请。所有服务退出后由公共 owner 归还端口，避免自动出站源端口抢占；不另建租约，不终止未知监听进程或修改宿主端口配置。
- fault backend 必须保留原始异常和真实 owner 的调用顺序，不补造业务回执。
- 新通信测试辅助按 probe、组合装配或进程注入职责放置，并同步更新 `tests/support/AGENTS.md`。

- 调用方可显式提供 `gateway_runtime_root` 将节点控制面隔离到本次 run/node；每个节点的 Backend 与 Gateway 必须共用对应 HOME 和凭据。
- `entry_nodes` 只选择固定三节点中的入口，目标先启动，入口随后配对；默认 A→B/C，多入口验收使用 A/C→B。同机各入口独立申请隧道端口池，避免并行挑选同一端口。复用同一 SSH、进程和凭据装配，不另建拓扑或消息转发实现。
