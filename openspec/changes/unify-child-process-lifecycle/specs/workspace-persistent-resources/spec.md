## ADDED Requirements

### Requirement: 终端命令可显式选择独立运行

`exec_command` MUST 接受可选的 `lifetime`，省略时为 `managed`，默认使用管道，显式 `tty=true` 使用 PTY，两者均保留续读、输入和 `retention_scope` 行为且服从运行 owner 的默认进程回收。显式 `independent` MUST 启动工作区范围的非交互后台命令。独立模式省略 `retention_scope` 时取 `workspace`；显式选择 `thread`、要求交互 PTY，或目标不具备独立运行能力时，MUST 在派发命令前返回具体理由。单独选择 `retention_scope=workspace` 不会选择独立进程生命周期。

独立命令 MUST 复用目标工作区的终端资源 owner、授权和稳定资源 ID。重启或受支持的升级后，用户和获授权的 Agent MUST 能通过既有资源、输出读取及停止入口操作原命令。独立命令的状态 MUST 来自实际进程身份和退出事实，输出沿有界读取交付；非空 `write_stdin` MUST 明确拒绝。启动结果未知时 MUST 保留原操作或资源身份供核实，且不得自动重跑。显式停止 MUST 核实原进程退出，保留已交付的输出和资源记录。

#### Scenario: 工作区保留的普通终端

- **WHEN** 工具请求 `retention_scope=workspace` 且省略 `lifetime`
- **THEN** 调用仍创建普通托管终端，资源按现有工作区范围保留，活动进程继续服从实际 owner 的关闭和异常退出回收

#### Scenario: 独立命令经历应用升级和停止

- **WHEN** 工具已交付独立后台命令，应用随后升级并重启
- **THEN** 获授权的调用方按原资源 ID 核实同一运行实例、读取新输出并显式停止。停止完成后原命令和其托管成员均已退出

#### Scenario: 独立命令请求了交互或错误保留范围

- **WHEN** 工具同时请求独立运行及交互 PTY，或显式使用 Thread 保留范围
- **THEN** 执行端在创建进程前拒绝，并说明当前支持的范围和操作
