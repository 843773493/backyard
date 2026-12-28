# 目录用途

集中管理测试创建的子进程及其生命周期，区分通用进程 scope、Workspace Backend 和 Gateway 启动职责。

```text
processes/
├── scope.py        当前测试拥有的进程句柄登记、嵌套归属与统一清理
├── workspace.py    Workspace Backend 启动/关闭、端口检查、Python 路径与 HTTP 就绪
├── gateway.py      Gateway 配置准备、启动/关闭、就绪与持久状态重置
├── gateway_ssh.py  SSH 上的 Gateway 启动、身份核验及清理
├── gateway_docker.py  共用 Docker SSH 测试目标及租约
├── native_step.py  真实工作线程与事件循环的测试阻塞点
└── resource_recovery.py  资源 owner 崩溃演练进程与退出证明
```

## 可修改内容

- 测试拥有的 Workspace、Gateway 和辅助子进程生命周期。
- 端口占用检查、健康探针以及进程输出句柄归属。
- Windows Job Object 保护复用 `packages/process-runtime/`。

## 不可修改内容

- 不管理非测试创建的进程，不按端口杀死未知监听者。
- 不把产品服务逻辑或真实 E2E 场景编排放入测试进程 helper。
- 不为旧平铺模块路径增加重导出或兼容 shim。

## 规范

- `scope.py` 只登记和回收进程句柄；进程创建者显式移交句柄与清理动作。
- 登记与关闭在同一锁下移交归属，清理不持锁；关闭后迟到的启动线程必须在登记入口回收自己的新句柄并报错。Backend/Gateway创建成功后、等待就绪前登记，不能等异步等待方接回结果后才登记。
- 矩阵 runner 和 Windows 目标套件在创建根进程时原子加入 Job Object，共用原生运行时的进程树内存限额与退出核实。
- `workspace.py` 与 `gateway.py` 分别拥有对应运行面的启动参数和就绪合同。
- 创建进程前检查端口并准备日志；创建失败关闭日志，成功后由句柄接管。
- Windows 停止前枚举本测试拥有的子进程；`terminate` 不执行服务清理，停止根进程后必须回收已持有的子树并等待退出，超时明确报错。硬退出／重启统一使用 `terminate_process(force=True)`，不能直接 kill 启动器后复用端口；POSIX 保持原单进程信号语义。装具回收不代表产品已完成优雅关闭。
- 公共 HTTP 和 Backend 就绪探针共用持有 PID 的监听观察；未监听时每 200ms 枚举一次连接，避免高频扫描系统连接表。Gateway、Terminal、Browser 等调用方不在服务监听前连接，避免 TCP 自连接阻止正式绑定。监听和 HTTP 等待共用原总期限，Backend 仍核目标回环地址与工作区 UUID，HTTP 拒绝继续立即暴露。
  - Windows venv launcher 的监听可能属于其子解释器，监听观察覆盖本测试根进程的现存子树；POSIX 保持单 PID 观察。枚举后消失的子进程可跳过，访问拒绝和根进程退出继续报错；不得用系统任意同端口监听代替归属证明。
  - 核对 Backend 或 Gateway 事件来源时，在服务就绪后用 `server_pid(handle)` 取得实际监听进程。重启前先记录旧值，重启后重新取得。启动、退出码和回收继续使用原 `handle.process`。
- 启动助手只补齐缺失配置；运行时统一校验最终配置，错误直接暴露，不因 schema 拒绝而隐式重置用户配置。
- 源码测试通过 `gateway_config.prepare_test_home` 建立空的工作区默认插件集合；需要默认插件的场景在启动前显式准备制品和绑定。重启读取原 Home 的配置。发行验收由正式 Launcher 初始化空 Home。
- 直接启动的测试 Backend 与隔离 Gateway 共用进程装具的控制凭据。验证凭据拒绝的场景通过进程参数显式清除或覆盖。
- 更新本目录文件时同步维护 `tests/support/AGENTS.md` 的树形索引与调用方导入路径。

- Backend 显式传入 `backyard_home` 时，配置安装与子进程环境使用同一绝对目录；联邦装具与 Gateway 共用该 owner 的 HOME，不能只改环境或只迁移 Gateway 控制面。

- Gateway fixture统一启动`app.runtime.http_server`，关闭时显式传150秒，为管理停机总期限120秒及普通HTTP连接drain留余量；慢浏览器与多工作区回收仍沿原独立期限，不承诺整组停机总上界。通用工作区terminate默认仍为10秒，覆盖参数须传到启动器和已捕获子进程等待。

- Gateway 装具启动时显式持有 stdin PIPE 并启用正式 runner 的 EOF 停机，关闭沿原管理排空及 lifespan 等待真实退出；启动器和已捕获后代共用一次150秒期限。EOF 超时或非零退出明确报错，不冒充已完成清理；崩溃实验仍用显式 force 硬终止。独立 Backend／debugpy 尚未接入 EOF，不能仅凭通用 helper 支持就宣称其优雅停机已验证。

- GatewayProcess持有本次关闭捕获的psutil子进程对象；超时保留，重试即使启动器已退出也继续等待或显式force同一批子进程，全部结清后才释放引用，不重查可能复用的启动器PID。
