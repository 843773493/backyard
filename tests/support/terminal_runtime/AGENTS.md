# 目录用途

真实 Terminal 运行时的共享装具与 Node preload，供工作区隔离、创建、停止、诊断和恢复用例共用。

## 可修改内容

- 精确进程身份观察、就绪屏障、诊断故障注入及其 pytest 装配。
- `process_observation.py` 提供终端 E2E 共用的工作区、进程、HTTP 快照和状态观察。
- `workspace_mounts.py` 持有两个独立 Terminal 实例，供工作区地址场景和装具清理回归共用。

## 不可修改内容

- 产品终端生命周期、测试用例、运行产物与通用 Terminal 服务启动。

## 规范

- 通用启动与释放复用 `tests/harness/python/developer_tools_process.py`。各装具只控制自己创建的实例和故障屏障。
- 直接运行进程和经 Gateway 启动都使用统一预备的开发工具包。Preload 由实际 Node 入口定位被观察模块和 SDK。
- 由调用测试的 `TestRunContext` 管理隔离目录、Home 和证据，交付真实 PTY 流、进程身份和产品回执。
