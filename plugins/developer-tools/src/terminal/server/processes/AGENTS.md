# 目录用途

终端的管道与 PTY 启停、工作目录和 shell 解析，以及对原生监督器退出回执的消费。

```text
processes/
├── isolatedPtyProcess.js      监督器句柄、标准流和 PTY 尺寸
├── independentCommand.js      Linux 用户级 systemd、独立运行身份与有界输出
├── terminalPtyLifecycle.js    业务启停、身份冻结与恢复
└── terminalEnvironment.js    工作目录、shell 及诊断
```

## 可修改内容

- 通过 [产品进程运行时](../../../../../../packages/process-runtime/AGENTS.md) 创建管道或 PTY，接入 Node 流、可调尺寸和监督器退出回执。
- 将原生事实交付给 Terminal Session，保留启动失败、状态落盘和管理重试的原错误。

## 不可修改内容

- 工作区或 Thread 的授权、资源保留策略、终端重放和插件进程生命周期。
- 复制操作系统进程创建与回收机制。

## 规范

- `pid` 指执行根进程。现有传输字段 `pty_worker_pid` 由当前监督器句柄提供。POSIX 实际会话和启动标记只在启动时读取并核对父进程。Windows 的 Job 身份由监督器句柄持有。
- 普通受管命令默认使用管道，stdout 和 stderr 各自进行流式 UTF-8 解码。显式 `tty=true` 和用户创建的交互 Shell 使用 PTY。Windows CMD 在 ConPTY 内先切换 UTF-8 再启动执行正文的解释器，避免内置 type 沿用旧代码页。
- 正常关闭复用同一个停止任务，待监督器确认所属进程退出且输出流结清后才提交停止结果。启动已派发但退出未经核实的记录继续保留供管理入口重试。
- 丢失句柄时只沿原持久身份核实。发现原根消失时可判断原会话已经为空。身份无法核实且仍有活动成员时保留未知，禁止凭 PID、端口或进程名发信号。
- 独立命令由 systemd 用户服务持有，进程身份按原终端 ID、归属标记与 Invocation ID 核实。v1 运行事实与输出游标存入原终端记录，应用关闭只释放观察。输出保留在工作区的原 Terminal 状态目录。
