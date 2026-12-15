## Context

本变更承接 [进程内关闭收敛](../converge-process-local-shutdown/design.md) 的 `LifetimeScope` 和正常关闭顺序。进程内回调只在运行时还能执行时生效。hyf_win 的新 Gateway 在重开 SSH 日志时发现原转发仍是活动写入者，因而拒绝启动。日志归属提供了真实的冲突证据，进程所有权和异常退出回收才是修复位置。

迁移前，Windows 后台命令的 pywin32 Job Object 实现、Gateway 的 SSH `Popen` 和 Node 的 PTY Worker 各自启动进程。现在由公共监督器在实际创建点绑定生命周期，覆盖 Launcher 创建的 Gateway、SSH 转发及终端的 PTY 子进程。`exec_command` 继续经终端 owner 管理资源。 [Windows 监督器](../../../packages/process-runtime/src/windows/supervise.c) · [SSH 启动](../../../app/gateway/runtime/ssh_process.py) · [PTY 启动](../../../plugins/developer-tools/src/terminal/server/processes/isolatedPtyProcess.js)

### 现有启动点和归属

| 实际入口 | 归属、I/O 与关闭边界 | 共用层迁移范围 |
| --- | --- | --- |
| Gateway `ssh_process.py`、`port_forwarding/tunnels.py`、`federation/__init__.py` | 显式转发与联邦隧道共用 `_start_ssh_forward_process` 和日志描述符，当前停止由 `ManagedProcess` 处理，换代沿原规则释放监听。`port_forwarding/processes.py` 另起短命 SSH 诊断管道，有限额和超时。 | 迁转发和有限诊断命令的创建、停止和等待；`ssh -G`、连接与版本探针归有限命令。 |
| Gateway `workspace_process.py`、`service_plugins/runtime.py`、`workspace_uploads.py`、`development_restart.py` | 受管 Backend、插件宿主、文件传输与开发换代启动器使用 `_spawn_logged_process`。共享 Backend 与可接管宿主沿原身份交接。 | 迁记录日志的进程创建及重复平台等待，保留日志写入身份、控制协议、接管及终止权。 |
| Launcher `gateway/supervisor.mjs`、`detached-process.mjs`，Electron `main.mjs`／`installed-updates.mjs` | Launcher 持有 Gateway 代、公共监听、管道与日志。Electron 从同 Home 获取 Launcher，安装器可在应用退出后继续运行。 | 迁托管启动和正常／强制退出等待，清除 Node 的独立树终止分支。安装器保留独立生命周期。 |
| 开发工具 `isolatedPtyProcess.js` | 终端插件经监督器直接创建实际 PTY，继续持有字节流、尺寸与停止回执。 | 原 node-pty 与独立 Worker 已下线，输出、续读和资源保留沿原终端 owner。 |
| 开发工具调试 `entry.js`，浏览器 `persistentWindow.js`、`browserRuntimePool.js` | 调试插件持有目标 Node 的标准流与 Inspector。浏览器插件经监督器持有 Xvnc 和实际 Chromium。 | 固定版 Playwright 在原创建点委托监督器，沿用描述符 3／4 的私有 CDP 管道。共享 Context、持久 profile 和正常关闭仍归浏览器插件。 |
| `plugins/mcp-stdio/bridge.py` | stdio 插件通过公共监督器创建 Server 并持有双向管道。正常停止先关闭 stdin，等待原托管组回执。 | 插件退出触发原生范围回收；MCP 会话与升级沿原合同。 |
| Backend `native_command.py`、`resource_ripgrep.py`、`workspace_files/{git_changes,sending}.py`、`attachment_content_service.py`、`sqlite_snapshot.py`，Gateway `plugins/dependencies.py` | Python 执行、任务条件与联网 Git 使用限时监督器。正文搜索、Git 状态、文件发送、附件、SQLite 快照和插件安装由各请求或安装操作持有，消费管道或磁盘结果。 | 迁创建、限额和退出原语，保留上述领域的输出验证、事务和发布结果；公共测试保护沿原入口复用。 |
| `workspace_service.py` 的系统文件管理器、Electron／Launcher 外部浏览器、开发 systemd 与构建脚本 | 系统应用由 OS 接手；开发实例和构建工具归运行它们的开发命令。 | 保留外部和开发职责，可复用有界命令原语。 |

## Goals / Non-Goals

- 产品进程的底层实现收在同一包下，Python 和 Node 通过同一启动合同获得真实句柄、输出边界及退出结果。领域 owner 继续管理业务、原有资源身份和接管。
- 持续运行的独立命令可被重新发现及停止。首版支持后台命令。跨应用重启重连交互 PTY、主机重启后自动恢复进程，以及变更开发服务的 systemd 托管均在本变更范围之外。

## Decisions

### 公共模块与调用边界

```text
packages/process-runtime/
├── src/
│   ├── linux/
│   ├── windows/
│   └── macos/
├── bindings/
│   ├── python/
│   └── node/
└── tests/
```

平台目录维护创建、所有权绑定、进程树、退出等待及异常回收。共享入口表达启动参数、I/O 模式、进程所有者身份、实际隔离范围和可核实的退出结果。把平台代码与原生交付载体一起发行，语言入口只处理类型与 I/O 衔接。同一个临界流程可用已存在的原生 helper 或等价共享实现完成，只保留一份平台行为。复用 Windows Job Object 与挂起创建原语，迁移后移除原消费方重复实现。PTY 从真正执行 fork/ConPTY 的位置接入；已有终端输出截断、WebSocket、连接和资源策略继续由终端 owner 维护。Developer Tools 使用产品运行时按目标 OS 和架构交付的监督器。其插件制品仍沿用目标 Node 版本和 ABI 校验，移除 node-pty 安装钩子和独立 Worker。

产品启动点交付的是有界的原生生命周期操作，领域 owner 仍使用 `LifetimeScope` 维护正常退出和既有清理阶段。命令、进程凭据与输出沿现有保护规则原样流转。启动和停止有效性在原生边界核实，普通暖读消费既有状态和事件，无须每次遍历进程树或重新核实全库。

### 默认托管的系统边界

对照固定 Codex `970111f6cb` 的 Linux 启动 helper、`process_group` 和 Windows Job Object。Linux 中独立会话与父进程死亡通知是两个不同机制。Windows 原生 Job 负责成员树的终止，正常的应用关闭仍有独立的等待和结果确认。

| 平台 | 所有权和异常回收 |
| --- | --- |
| Windows | 原生 Job Object 使用 `KILL_ON_JOB_CLOSE`，终止权句柄由实际 owner 或绑定它的监督者独占，禁止被子进程继承。用支持原子加入 Job 的创建路径，或由已受约束的启动者创建原进程，覆盖 Gateway 在创建和绑定之间被强杀的窗口。保留挂起创建和创建失败后终止、等待、释放句柄的职责。默认成员禁止自行 breakaway。已经处于外层 Job 时核实实际嵌套和退出边界。 |
| Linux | 复用 `pidfd` 或用专用所有权管道，绑定到实际 owner 实例。原生命令开始前建立进程组或 PTY 会话，由可跨该 owner 退出并完成回收的监督端等待内核退出通知。可用 `PDEATHSIG` 清理直接子进程，仍需负责所需的组内后代；所有权不得意外绑定到线程池中会先行退出的创建线程。可用且需要强隔离时，以目标实例专属、权限已委派的 cgroup v2 覆盖新会话和进程组。 |
| macOS | 用 `kqueue` 的进程退出事件或专用所有权管道，配合独立监督端与进程组、PTY 会话回收。测试必须覆盖 shell job control 产生的同会话不同进程组。不能把在 macOS 上可任意脱离会话的子树算作受约束的同一组。 |

专用所有权管道的写端只归真实 owner，不能随着终端、命令或无关描述符继承。由原生句柄、退出描述符或稳定归属通道触发回收，避免周期性扫全机来猜父子关系。普通 SSH 和普通 PTY 验收覆盖同一托管范围内的实际后代。调用方确实需要更强隔离时，由模块在启动前验证平台能力和权限，并明确拒绝无法满足的请求。

### 稳定服务 owner 和显式独立命令

- Launcher 的 Gateway、Gateway 持有的独立 SSH 转发、终端插件持有的 PTY 都使用真实的运行 owner。已有接管的服务沿原协议使用更长寿的服务 owner 或受控移交，交付真实原生身份和终止权，按原规则处理主动换代、候选失败及完全停机。稳定服务 owner 的意外退出仍触发该 owner 所属进程的默认回收。
- 受管 Backend 和插件宿主由同一原生监督器创建。交接前，创建它的 Gateway 失联即回收；原 Gateway 显式释放控制端后，监督器仍观察原 Launcher 和实际服务根的退出。候选继续使用既有认证与日志写入身份接管。没有 Launcher 的独立 Gateway 按普通托管进程管理其子进程。开发重启发起器必须在旧服务组退出后继续工作，沿开发入口的独立生命周期运行。
- Gateway 的 SSH 转发按原规则身份在原实例中服务到交接点。候选与原实例并行时，沿已有受控换代协调同一监听的恢复，确认原 SSH 退出、日志归属释放后再绑定。候选健康区分接管待完成与监听可用，不用候选的第二条 SSH 连接争抢原监听，也不以等一段固定时间代替退出证明。
- `lifetime="independent"` 是工作区后台运行的显式选择。省略保留范围时解析为 `workspace`，显式 `thread` 或交互 PTY 请求在派发前拒绝。沿现有资源准入和 shell 授权，稳定 ID 沿用终端 `resource_id`。终端资源的查看接口或空 `write_stdin` 可读输出，非空输入拒绝。显式停止复用原资源停止入口并核实实际退出。
- 由独立、可退出的监督端拥有命令与输出流。它可以沿用现有目标机长驻运行设施，或者只在存在独立命令时随该命令启动。此 owner 的生命周期之外不维持常驻调度器。切断对 Launcher 和插件宿主标准流的依赖，输出使用原资源 owner 的有界日志和读取游标。
- 重启恢复只在原终端资源记录中保存定位独立 owner、启动实例和输出所需的事实，沿原资源查找和停止入口核实。并发创建和派发后丢失响应使用原操作身份，无法证明未启动时保留待核实状态。涉及已验收存储格式时，先按已有发布基线和迁移约定核对支持版本。
- 独立命令首版在 Linux 使用 systemd 254 或更新版本的用户级管理器。在原终端 SQLite 负载登记 v1 归属标记、Invocation ID 和读取游标，保留既有表结构；最多两片各 128 KiB 的原始输出留在所属工作区。缺少运行设施时在派发前返回理由。
- 独立监督端和输出位于目标机适用的非替换数据位置，升级过程能继续访问其控制和运行状态。若独立后台命令依赖升级时会被替换的运行资产，必须由现有安装代保护其所需资产，或在请求时明确拒绝该组合。Windows 上验证文件占用不会把普通的独立工作区命令变成发行目录升级阻塞。

### 验收与成本

平台测试用真实进程记录 owner、原生根、后代及明确不属于该组的控制进程，再核对退出通知、同端口复用和日志写入归属。正常停止单测可以替换系统接口，平台退出能力的结论由同系统实测产生。Gateway 用真实 SSH 转发重现 hyf_win 条件，Terminal 用正式工具调度、PTY 和后台命令入口。测试必须保留进程外超时、内存保护和只属于本次测试的进程回收。

沿用 `interactive-latency-budgets` 相应预算。现有命令首次交付计入准备、排队及端到端完整回执，并分别记录原进程启动确认和工具原有等待窗口。正常停机和强杀后的端口可重绑是独立终点。暖读仍走原资源快照和增量输出，禁止引入周期 HTTP 轮询或额外全量检查。

## Risks / Trade-offs

- **仅等到启动器退出就宣告关闭** → 验证实际服务和其受管范围结清，Windows 测装载器、子进程与孙进程，Unix 测 PTY 的不同前后台作业组。
- **强杀发生于创建、绑定或交付之间** → 将覆盖范围建立在命令开始之前，并在测试中停在已创建尚未交付的阶段强杀 owner。
- **错误地终止无关实例或跨代服务** → 在原 parent/owner 合同下操作精确身份。旧的端口冲突和日志冲突保留原始原因，用同端口与 PID 复用对照验证。
- **升级后留下活进程却丢失管理入口** → 独立运行从第一次启动就安排可重新访问的进程事实和有界输出。实测换代后通过原资源 ID 查询和停止原命令。

## Migration Plan

1. 盘点 Python、Node、插件与宿主创建的产品进程，核对实际所有者、正常关闭、跨代接管和外部独立运行点。按垂直链路迁移，不通过全库替换把已经存在的接管改成跟随短命创建者。
2. 在三平台建立共享底层并先迁 Gateway SSH 和普通 `exec_command` PTY。Gateway 恢复通过原规则身份等待有证据的原归属结清，沿既有有界重试处理资源释放中的短暂冲突。对从旧版本遗留且无法核实的外部进程明确报冲突。
3. 接通独立命令与发行升级闭环，再迁 Launcher、受管 Backend、插件宿主及其自有辅助进程、浏览器、调试、文件传输、模型或任务运行器等盘点中的其余入口。每个切片同时移除原平台代码或分叉，复用现有公共测试保护接口和装具。
