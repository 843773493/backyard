# 目录用途

`tests/e2e/system/workspace_services/terminal/` 存放持久终端管理器相关的端到端测试，以及这些场景专用的端口、状态文件断言和历史 checkpoint 输入。

```text
terminal/
├── test_*.py                  生命周期、持久资源与协议场景
└── terminal_history_fixture.py 历史回显场景专用的 checkpoint 构造
```

通用 Terminal 后端启动归 `tests/harness/python/developer_tools_process.py`，多个场景共用的进程和 HTTP 快照观察归 `tests/support/terminal_runtime/process_observation.py`。历史输入构造单独依赖 checkpoint owner，留在使用它的场景目录。

## 可修改内容

- 终端管理器生命周期、持久终端后台连接面板、终端 attach 前后端联动相关 e2e 测试。
- terminal e2e 专用 helper、fixture 和测试数据构造。

## 不可修改内容

- 不放与终端无关的通用 helper；跨测试层的端口和进程管理放在 `tests/support/`，客户端辅助服务的进程装具放在 `tests/harness/python/`。
- 不在这里修改生产终端实现或主 Web UI 实现。

## 规范

- 测试文件复用 `tests/e2e/conftest.py` 的文件级工作区配置和端口。持久终端资源经独立 Gateway 及其托管 Backend 验证。只验证平台 PTY 的用例可直接使用插件装具。
- Terminal 服务使用公共 `e2e_service_ports.port(key)` 独立申请并持有端口；key 不是加在 Backend 端口上的偏移，不为未启动的前端额外申请端口。
- 进程启动失败、HTTP 失败和状态缺字段时直接抛出明确错误，不要静默跳过。
- 启动前只检查端口占用；退出时只清理本用例创建的进程句柄，不按端口杀死未知所有者。
- 多进程 fixture 在创建后立即向 `ExitStack` 登记释放；部分启动失败或某个清理动作抛出普通异常/中断时，仍尝试释放其余已持有进程。原始错误沿异常链保留，不以首个清理失败为由跳过剩余资源。
- Terminal 后端与本目录直接创建的 attach 前端把输出直接写入当前测试的 `TestRunContext.artifacts_dir`，使用独立不可覆盖日志；嵌套工作区不改变这个归属。清理只终止所持进程，不再通过 `communicate()` 收集或重写整份输出。
- 只核验 mount 身份、空列表和传输隔离的场景使用 `prepare_test_workspace(..., template_items=())`；只有断言依赖工作区文件时才复制对应 fixture 项。
