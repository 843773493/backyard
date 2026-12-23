## Purpose

定义统一前台 Launcher、显式 runtime manifest、发行数据隔离、实例锁和 Node provider 扩展点。

## Requirements

### Requirement: 统一前台 Launcher
`bkyd` 命令 SHALL（必须）默认在前台启动 Backyard、在启动 Gateway 前完成双配置初始化或布局迁移、监督 Gateway 进程、在未显式禁用时打开本地 Web UI，并转发终止信号以执行优雅关闭。

#### Scenario: 不带子命令启动
- **WHEN** 用户使用有效的已安装 runtime 运行 `bkyd`
- **THEN** Launcher 完成 Gateway 与 Workspace 配置准备后，在前台启动 Gateway 并打开 Gateway Web UI

#### Scenario: 配置准备失败
- **WHEN** 双配置初始化、迁移或验证失败
- **THEN** Launcher 在创建任何服务进程前退出并报告具体配置路径和原因

#### Scenario: 用户终止 Launcher
- **WHEN** 前台 Launcher 收到中断或终止信号
- **THEN** Launcher 请求 Gateway 优雅关闭、等待托管服务退出，并且不遗留托管子进程

### Requirement: 显式 runtime manifest
Launcher MUST（必须）从版本化 runtime manifest 解析 Python、应用资源、Web 资源、Chromium、Node provider 和双配置资源行为，并 MUST NOT（不得）根据当前工作目录或源码仓库标记推断已安装 runtime。

#### Scenario: 在仓库外启动已安装 runtime
- **WHEN** 从任意工作目录执行 `bkyd`
- **THEN** 所有 runtime 资源及 Gateway/Workspace 配置模板均从已安装 manifest 解析，启动不要求该目录包含 `pyproject.toml`

#### Scenario: Runtime 资源缺失
- **WHEN** manifest 声明的可执行文件或必需资源不存在
- **THEN** 启动失败，并报告 manifest 路径、缺失资源和发行标识

#### Scenario: Runtime 配置资源缺失
- **WHEN** manifest 声明的任一配置模板或 schema 不存在
- **THEN** 启动失败，并报告 manifest 路径、缺失资源和发行标识

### Requirement: 按发行方式隔离数据
除非显式提供 `BACKYARD_HOME`，源码开发入口 SHALL（必须）默认使用当前 worktree 的 `out/development-runtime/backyard-home/`，源码安装和 npm 安装发行版 SHALL（必须）默认使用 `~/.backyard/`。Linux 源码开发完整启动 SHALL 使用按 worktree 隔离的 transient user-systemd unit，且不得启用开机启动或失败自动重启。

#### Scenario: 源码开发默认目录
- **WHEN** 源码开发入口启动时没有 `BACKYARD_HOME`
- **THEN** 开发入口使用当前 worktree 的 `out/development-runtime/backyard-home/` 保存配置和控制面状态，并向 Launcher 显式传递该路径

#### Scenario: Linux 源码开发临时后台启动
- **WHEN** 用户在 Linux worktree 中运行完整源码开发启动命令
- **THEN** 启动器创建名称按 worktree 和端口偏移隔离、`Restart=no` 且停止后自动回收的 transient user-systemd unit

#### Scenario: 安装发行版默认目录
- **WHEN** 已安装 Launcher 启动时没有 `BACKYARD_HOME`
- **THEN** Launcher 使用 `~/.backyard/`

### Requirement: 每个 home 只能运行一个 Gateway
Launcher MUST（必须）防止两个受监督的 Gateway 实例同时使用同一 `BACKYARD_HOME`，并 MUST（必须）在诊断信息中显示所有者进程信息。

#### Scenario: 重复启动
- **WHEN** 第二个 Launcher 尝试使用已锁定的 `BACKYARD_HOME` 启动
- **THEN** Launcher 报错退出并标识活动实例，而不是终止或替换该实例

### Requirement: 可扩展 Node provider
runtime manifest SHALL（必须）区分 npm Launcher 提供的 Node 可执行文件和未来 bundled Node 可执行文件，并且不回退到任意 PATH 查找。

#### Scenario: npm runtime 使用 Launcher Node
- **WHEN** manifest 声明 Node source 为 `launcher`
- **THEN** Node 服务使用当前 Launcher 的 `process.execPath` 运行

#### Scenario: 未来声明 bundled Node
- **WHEN** 未来 manifest 声明 Node source 为 `bundled`
- **THEN** 解析过程要求使用 manifest 声明的相对可执行文件；在 standalone packaging 实现前，返回明确的尚未支持错误

### Requirement: 从本机 Workbench 更新 Linux npm 安装

带签名渠道的 Linux npm Launcher SHALL 允许已认证的本机 Workbench 用户显式检查并应用更新。此操作与命令行更新共享签名校验、准备、排空、启用和恢复流程，结果归原 Launcher 更新进程。

#### Scenario: 通过浏览器应用更新

- **WHEN** 用户在运行中安装的 Workbench 确认更新，渠道包含可用且兼容的候选
- **THEN** Launcher 准备候选，工作区空闲时切换，并在真实就绪后交付结果；浏览器等待同一操作完成后重新加载

#### Scenario: 浏览器保持实时观察

- **WHEN** 工作区已空闲，Workbench 仍订阅可重连的实时事件
- **THEN** 原 Gateway 在切换时关闭这些观察；Workbench 可向新 Gateway 恢复订阅

#### Scenario: 旧 npm 更新进程提交选择

- **WHEN** 受支持的旧 npm 更新进程用旧格式写入安装选择并结算切换
- **THEN** 新 Launcher 备份并原子迁移选择，保留已接受的签名序号，原 npm 启动入口继续启动选中的运行代，Workbench 可继续检查更新

#### Scenario: 工作区仍在运行任务

- **WHEN** 安装切换被工作区生命周期阻止
- **THEN** 保持当前版本运行，Workbench 显示候选已准备和可重试状态

#### Scenario: 其他安装方式

- **WHEN** Gateway 由源码、独立运行时或非 Linux npm Launcher 启动
- **THEN** Workbench 不显示 Linux 安装更新入口
