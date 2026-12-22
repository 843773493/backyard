## ADDED Requirements

### Requirement: npm 运行时代由 Launcher 准备和启用

Linux x64 GNU 的常驻 Launcher 与受管服务 SHALL 固定从完整运行时代启动，并通过原数据入口的启动兼容检查。npm 入口 SHALL 按 Home 与自身安装归属解析已提交的启用版本，尚无启用选择时用 npm 平台包的精确版本。普通 `start` 遇到不同版本的既有实例 SHALL 报告冲突。显式重启及后台切换 MUST 在停机前确认目标已准备、来源可切换且实例归属匹配，持有新旧运行时代引用，并沿既有同 Home 生命周期独占从停止到切换提交或恢复的过程。就绪 SHALL 核对目标 Gateway、工作区路由和内置工作台入口，并支持 `--no-open`。就绪后 SHALL 原子提交启用版本。可安全回滚的就绪失败 SHALL 先确认本次目标进程退出，再使用原代恢复原实例并报告故障。中断且无法确定阶段或需要独立数据维护时 SHALL 保留恢复所需资产并报告对应阶段和维护入口。诊断 SHALL 区分 npm 入口版本、准备中或已准备的目标、持久启用版本及实际运行版本。

#### Scenario: 更新过程中仍有旧实例使用

- **WHEN** 用户在 Backyard 运行时安装新版，随后尝试普通启动再显式重启
- **THEN** 普通启动报告已运行版本，显式重启在预检通过后使用完整目标代，实际工作台可继续打开已有会话

#### Scenario: 新版本可回滚但未就绪

- **WHEN** 显式重启后的目标未就绪，且已证明原版本能安全打开现有数据
- **THEN** 原实例由旧代恢复，原故障明确报告，诊断可区分 npm 所选版本和恢复后实际运行的版本

#### Scenario: 两个 npm 安装入口选择不同版本

- **WHEN** 两个 npm prefix 的 Backyard 各自指向不同精确版本并使用同一 Home
- **THEN** 每个入口解析自身的精确版本及归属，无法证明拥有的运行实例继续运行

#### Scenario: npm 目标尚未准备好

- **WHEN** 新目标准备失败，用户要求停止原有实例
- **THEN** 同 Home 既有停止流程可处理原实例，停止无需先准备新目标

#### Scenario: 切换期间发生并发启动和回收

- **WHEN** 旧进程已退出，新进程尚未就绪，另一入口同时请求启动或清理
- **THEN** 另一入口无法抢占同 Home 的启动准入，新旧运行时代均保留至切换提交或恢复结束

### Requirement: 本机 Launcher 定时更新 Linux 渠道版本

跟随签名渠道且开启自动更新的 Linux npm 运行实例 SHALL 在 Launcher 启动约五分钟后首次检查，此后每小时检查一次。同一安装归属和 Home SHALL 只有一个调度，通过运行时代自带的 npm CLI 查询安装记录对应的 npm 包的 `latest`（`backyard-ai` 或 `backyard-ai-insiders`），获取该版本同发行类别的 npm 平台包和缺失组件，复用签名验证、组件准备和原切换事务。定时检查及下载 MUST NOT 阻塞启动或中断正在运行的用户工作。准备完成后，在原生命周期可安全停止时 SHALL 自动切换。关闭自动更新或显式固定版本 SHALL 保持当前选择，手动操作继续可用。用户或远程管理入口通过目标机固定的 Launcher 更新命令触发同一流程，命令 SHALL 返回目标、实际运行版本和结果。

#### Scenario: 无需 npm 更新完成后台切换

- **WHEN** 实际 Launcher 启动后到达首次检查时间，签名渠道提供适用新版，原实例随后可以安全停止
- **THEN** Launcher 自动准备并试启动新版，完成就绪后更新启用版本，停机再启动仍选择该新版，npm 包和入口路径保持原样

#### Scenario: 任务运行中或新版启动失败

- **WHEN** 到达复查时间但仍有活跃任务，或随后试启动未达到就绪
- **THEN** 活跃任务先继续运行；若切换失败且可回退，恢复原版本并报告失败，启用版本保持原选择

#### Scenario: npm 使用配置的 registry

- **WHEN** 用户按 npm 的普通设置选择 registry
- **THEN** 初装、显式 npm 更新和 Launcher 检查均使用 npm 的 registry 与缓存
- **AND** 平台包携带的签名渠道继续验证来源、有效期及序号，Windows 桌面更新地址不参与 npm 路由

### Requirement: 可扩展 Node provider

runtime manifest SHALL 区分 `launcher` 和 `bundled` 两种 Node 来源。`launcher` 使用当前进程的 Node 可执行文件，`bundled` 使用 manifest 声明的相对路径。Launcher MUST NOT 从任意 PATH 回退查找 Node。Linux x64 GNU 的 npm 发行 SHALL 使用目标代内置的 Node 启动常驻 Launcher 和 Node 服务，并在诊断中报告该版本。

#### Scenario: 使用 Launcher Node 的源码开发

- **WHEN** 源码运行时的 manifest 声明 `launcher`
- **THEN** Node 服务使用当前 Launcher 的 `process.execPath`

#### Scenario: npm 或独立安装发行使用内置 Node

- **WHEN** 已安装运行时的 manifest 声明 `bundled`
- **THEN** 解析使用当前运行时根目录下声明的可执行文件，文件缺失时报告具体路径和发行标识
