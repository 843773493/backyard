# 目录用途

验证 Terminal 辅助服务与真实操作系统进程之间的集成行为，包括信号、进程身份、退出和回收边界。

## 进程释放验证树

```text
terminal/
├── test_process_release.py         Linux session、僵尸、过期身份及SIGTERM中新建后代
├── test_process_release_windows.py Windows taskkill 对真实父子进程树的回收
└── test_operation_receipts.py      真实PTY回执核验、工作区完成与目录占用结算
```

Linux 僵尸断言只描述 Linux 的回收语义；Windows 用原生 `taskkill /T` 终止并分别核对进程根与子进程退出。两类验证使用各自平台的操作系统证据，不以模拟 `taskkill` 或 `/proc` 状态替代原生验证。

`test_terminal_creation_intent.py`复用原真实PTY就绪屏障，在就绪尚未交付时核对先前发布的created/unknown意图，再SIGKILL本fixture的Node并从原磁盘启动新Manager。公开查询必须保留同一身份，缺PID的kill/delete不能伪报核实停止，迟到创建不能替换意图；测试不补写记录或原生身份，不代表无身份接管、Python lease、Windows或Web。正式产物镜像本测试路径；原信号fixture按request.node.path确定输出归属。

就绪屏障在真实监督器接收终止请求处记录派发次数。等待同一关闭任务的重入不增加次数。

Linux的SIGTERM后代场景由真实受控根进程在信号处理期间fork，同session后代忽略SIGTERM；停止返回后独立枚举进程表核对没有仍在执行的成员。测试父进程以subreaper回收自己产生的根与后代，失败收尾只操作本例隔离的进程组，不把该边界测试称为完整PTY或Backend重启验收。

`test_operation_receipts.py`通过正式Session、消息附件上传、Terminal创建及原工具operation生成真实Node/PTY/HTTP状态，明确注入回执版本／核实状态或账本通知／日志故障。错误回执保留精确原lease和目录占用；显式管理停止核实后才结清，未修改的工作副本由原附件owner立即释放，真实命令生成的脚本与结果保留。独立终态场景暂停steering轮询，由完成查询独占提交真实外部停止事实，仍保留workspace记录与关联；通知或日志故障不改变已提交的结算，核对冷账本和物理工作副本。suite `integration-terminal-operation-receipts`显式选择原7场景，固定90秒/4GiB；`integration-terminal-lease-notifications`选择通知失败及通知／日志双重故障2场景，固定60秒/4GiB，两组复用同一场景实现并串行运行。支持Linux和Windows，实机结论以各平台原始结果为准；原生PTY以回车提交命令，不替代Gateway/Web、独立Backend重启或完整旧代接管验收。

- `test_terminal_shutdown_signals.py` 核实排队创建和迟到就绪复用同一关闭任务，正常退出确认实际 PTY 终止，还覆盖致命错误的退出码。
- `test_terminal_startup_cleanup.py` 在原生 PTY 启动后、业务就绪前注入故障。覆盖原生退出回执、首次停止失败后同身份重试、拒绝 cwd 时没有子进程，以及相邻终端不受影响。

`test_websocket_input_errors.py`通过真实Node WebSocket/HTTP及PTY验证三类原生路径的JSON/schema/type拒绝、附加前零资源、原授权顺序，以及同连接真实shell写文件、PID保持与detach。`integration-terminal-websocket-input-errors`固定60秒/4GiB；不代表Gateway/Web、Python业务owner、进程重启、Windows实机或其它Terminal运行时错误验收。

`test_terminal_storage_diagnostics.py`经正式HTTP创建真实PTY，移动原状态文件并以目录制造发布冲突，只在原诊断writer制造真实ENOTDIR。核对公开错误、原文件字节、进程身份、已应用尺寸和故障解除后的同尺寸落盘，原删除入口后独立核实PTY 和监督器退出；故障恢复只归还原文件，不代填状态。suite `integration-terminal-storage-diagnostics`固定60秒/4GiB，不代创建失败窗口、Gateway/Web、Python业务owner、Backend重启或Windows实机。

- `test_terminal_exit_diagnostics.py` 注入真实 PTY 流故障、停止回执缺失及原日志 writer 的 ENOTDIR，核对实际退出、持久状态、同身份管理重试和原始诊断。
- `test_terminal_root_exit_recovery.py` 让原根自行退出，核实监督器同时回收原会话内不同作业组的后代。
- `test_terminal_process_diagnostics.py` 在活监督器的停止控制通道注入故障，核实未知记录、原进程仍存活和同身份重试。原生系统调用错误隔离在平台级测试中。
- `test_terminal_startup_recovery.py` 在真实原生停止后丢失业务回执，验证同一 Node 以及 Node 硬重启后的显式管理入口，不代填状态或重放命令。
- `test_startup_directory_recovery.py` 在同一丢回执场景经消息上传、Python Terminal 创建及管理入口核实原 operation lease 和附件目录 lease，停止核实后才释放未修改的工作副本。

## 可修改内容

- Terminal 模块与受控子进程组成的集成测试及专用 fixture。

## 不可修改内容

- 不在此实现产品逻辑或放置纯解析单元测试。
- 不把受控进程测试称为完整终端用户流程的 E2E。

## 规范

- 通过 pytest fixture 创建和回收进程，只操作本用例持有的进程身份。
- Linux `/proc`、session 或僵尸进程的断言明确限定平台。
- 正式产物镜像测试文件路径写入 `out/tests/integration/workspace_services/terminal/`。
