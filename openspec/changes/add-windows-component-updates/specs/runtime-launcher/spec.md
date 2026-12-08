## ADDED Requirements

### Requirement: npm 运行时代由 Launcher 显式启用

Linux x64 GNU 的常驻 Launcher 与受管服务 SHALL 固定从 npm 入口所选精确版本的完整运行时代启动，并通过原数据入口的启动兼容检查。已有不同版本运行时，普通 `start` SHALL 报告冲突。显式 `restart` MUST 在停机前确认目标已准备、来源可切换且实例归属匹配，持有新旧运行时代引用，并沿既有同 Home 生命周期独占从停止到切换提交或恢复的过程。就绪 SHALL 核对目标 Gateway、工作区路由和内置工作台入口，并支持 `--no-open`。可安全回滚的就绪失败 SHALL 先确认本次目标进程退出，再使用原代恢复原实例并报告故障。中断且无法确定阶段或需要独立数据维护时 SHALL 保留恢复所需资产并报告对应阶段和维护入口。诊断 SHALL 区分 npm 所选版本、目标准备状态和当前运行版本。

#### Scenario: 更新过程中仍有旧实例使用

- **WHEN** 用户在 BoxTeam 运行时安装新版，随后尝试普通启动再显式重启
- **THEN** 普通启动报告已运行版本，显式重启在预检通过后使用完整目标代，实际工作台可继续打开已有会话

#### Scenario: 新版本可回滚但未就绪

- **WHEN** 显式重启后的目标未就绪，且已证明原版本能安全打开现有数据
- **THEN** 原实例由旧代恢复，原故障明确报告，诊断可区分 npm 所选版本和恢复后实际运行的版本

#### Scenario: 两个 npm 安装入口选择不同版本

- **WHEN** 两个 npm prefix 的 BoxTeam 各自指向不同精确版本并使用同一 Home
- **THEN** 每个入口解析自身的精确版本及归属，无法证明拥有的运行实例继续运行

#### Scenario: npm 目标尚未准备好

- **WHEN** 新目标准备失败，用户要求停止原有实例
- **THEN** 同 Home 既有停止流程可处理原实例，停止无需先准备新目标

#### Scenario: 切换期间发生并发启动和回收

- **WHEN** 旧进程已退出，新进程尚未就绪，另一入口同时请求启动或清理
- **THEN** 另一入口无法抢占同 Home 的启动准入，新旧运行时代均保留至切换提交或恢复结束

## MODIFIED Requirements

### Requirement: 可扩展 Node provider

runtime manifest SHALL 区分 `launcher` 和 `bundled` 两种 Node 来源。`launcher` 使用当前进程的 Node 可执行文件，`bundled` 使用 manifest 声明的相对路径。Launcher MUST NOT 从任意 PATH 回退查找 Node。Linux x64 GNU 的 npm 发行 SHALL 使用目标代内置的 Node 启动常驻 Launcher 和 Node 服务，并在诊断中报告该版本。

#### Scenario: 使用 Launcher Node 的源码开发

- **WHEN** 源码运行时的 manifest 声明 `launcher`
- **THEN** Node 服务使用当前 Launcher 的 `process.execPath`

#### Scenario: npm 或独立安装发行使用内置 Node

- **WHEN** 已安装运行时的 manifest 声明 `bundled`
- **THEN** 解析使用当前运行时根目录下声明的可执行文件，文件缺失时报告具体路径和发行标识
