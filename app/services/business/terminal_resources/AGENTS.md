# 目录用途

工作区 Terminal 资源的唯一领域 owner，负责来源 Thread、保留范围、命令发起执行、版本、租约引用和恢复事实。

## 文件职责树

```text
terminal_resources/
├── owner.py       Terminal 领域状态与生命周期，委托共享资源 owner 处理通用保留和释放
└── operations.py  单次受信 Terminal 调用，持有 operation lease 并核实外部回执
```

调用路径从 `app/agents/tools/terminal.py` 进入 `TerminalResourceOwner.operation()`，再由 `TerminalOperations` 执行单次调用；Browser 与 Terminal 共有的 lease 或记录规则归 `workspace_resources/`，PTY 事实和终端动作则留在本目录。

## 可修改内容

- 修改 Terminal 创建、查询、管理、Thread 卸载、Session 删除与完成通知交接。
- 修改 owner 持久记录和外部 PTY 事实核实。

## 不可修改内容

- 不实现 PTY、HTTP、WebSocket 或 Gateway 代理。
- 不创建第二套 operation lease 账本，不保留旧 Node 领域 owner 或迁移双轨。

## 规范

- 显式绑定工作区 UUID 与根目录；真实 SessionThread 必须经过 catalog 和生命周期准入。
- 创建依赖已装配的 `WorkspaceFilePaths`；所有 Terminal 创建入口在 owner 内解析 cwd。目录 URI 复用该文件 owner 的目标/权限校验，原生 Shell 路径继续允许工作区外和私有目录；不改写命令正文。工具回执的 `workdir_uri` 从真实 PTY 的 `cwd_relative` 派生，只公布可用文件 URI 表达的工作区目录，查询不登记新的外部文件根。
- 三种 cwd 输入共用原生错误出口，公开说明只保留目标 URI 或工作区身份、阶段、类别和系统错误码；原生位置及日志次错留原诊断与异常链。原生路径保留原 OSError 子类与系统码，目录 URI 保留原 RuntimeError 分类，不能让日志失败替换解析失败或进入资源 intent／PTY 创建。
- cwd 解析的原生文件／同机 Gateway 访问统一交原 shielded worker，复制请求上下文；原 Thread holder 覆盖线程池排队与结算。取消须等原解析结束后继续传播，不能提前创建资源 intent／lease／PTY，也不在后台补做；原错误、目标平台和输入语义保持。该 worker 不保证原生 I/O 可抢占或整个 operation／shutdown 的硬期限。
- 受管 cwd 准入由 `TerminalWorkingDirectories` 提供；在准入临界区内先保存目录根 URI，并在既有账本发布绑定终端身份的持久目录 lease，再启动 PTY。工具/Turn 返回不释放该 lease；只在原 owner 核实真实终态后结清，冷恢复沿同一规则处理，不能把缺失或未知回执当作停止。
- cwd准入、目录URI保存及目录lease获取属于外部派发前的本地准备；目录holder、原资源锁和Thread准入覆盖原shielded worker的排队、写盘与取消结算，账本继续使用原writer锁。准备失败或关闭后拒绝迟到PTY创建，原调用核未派发后结清目录lease；已派发缺回执仍保留占用。其它同步writer及整个operation/shutdown期限继续TODO。
- 外部结果未知时保留可发现记录并显式报错；停止/删除只在核实后结清。
- 普通工具调用与 workspace 命令完成查询共用原锁内的回执链，核对资源、工作区、本次整数版本及 verified 后才提交和投影。错误或未知回执保留本次精确 operation lease；真实终态提交后才结清受管 cwd 占用，工作区保留项的记录和创建来源保持不变。
- 来源 Thread 创建临时管道命令时可授权在短窗口内完成并回收。原资源锁覆盖该请求，原租约结算已核实的创建终态并释放目录占用。回执丢失时只按原身份、版本、完成事件和已提交的回收证明对账，不能重放命令。
- 插件的状态变化先发布给工作区观察者。前台创建命令由当前工具读取，不重复交给后台做局部扫描；发出后台交接请求前恢复该 ID 的扫描，取消和异常由原 operation 清理。重连和周期全量对账始终保留。
- 持久化不包含绝对真实路径，客户端连接不改变来源。Thread 按 URI 独立续读，只有原执行可确认消费。删除后仅通知服务可按原命令身份领取和确认未结事件，重试先核对原队列回执。
