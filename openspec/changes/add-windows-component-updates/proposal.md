## Why

Windows 完整安装包约 797 MiB。现有覆盖安装已能跳过未变化组件的解包，但用户下载新版时仍需取得整个离线包。发布端需要按组件交付，才能让小版本更新同时减少下载和磁盘写入。

Linux 的 npm 平台包目前也下载并解压整个运行时归档，运行时跟随 npm 包目录更新。Linux 的 npm 发行同样需要复用未变的运行环境，并让 npm 更新与已经运行的 Backyard 实例分开。

## What Changes

- Windows x64 桌面安装版在 Workbench 原生「帮助 → 检查更新」、标题栏和托盘共用本机更新服务，提供检查更新、后台下载和准备、立即重启或稍后应用。跟随签名渠道时约五分钟后首次后台检查，此后每小时检查。Windows 桌面和 Linux npm 运行时可自动准备。
- 正式发布从同一候选生成各平台可独立下载的组件和签名版本清单。Windows 桌面同时生成完整离线 EXE。Backyard 桌面应用与 Electron 运行时独立发布，应用单独更新时复用已安装的相同运行环境。
- Chromium、Node.js 等随包资产沿现有固定来源独立维护版本或修订号。每次发布锁定整套兼容组件，在线更新只下载缺失或变化组件的完整归档。文件级和二进制差分暂缓。
- 先用本地静态更新源和独立测试渠道验收。Windows 打包嵌入渠道和 Ed25519 公钥，签名私钥仅供发布端使用。安装执行器在停止旧版前用已安装的公钥验证签名和实际消费的组件。
- Windows 在线升级依据安装协议和实际数据的只读预检。发布验收可以记录测试来源提交，签发渠道无需枚举旧构建。
- Windows 桌面安装版默认从 `main` 对应的 GitHub Latest Release 发现稳定更新。本机设置可换为内网镜像，两个地址使用同一稳定渠道、公钥和已接受记录。固定 release worktree 可提供最新完整包和原签名组件的镜像。
- 在线更新与离线安装共用 Windows 安装执行器、实例停止和替换回滚流程。安装失败明确报告阶段，用户配置、凭据和工作区数据仍由原有模块管理。
- Windows 完整 EXE 仅按当前用户安装，默认使用 `%LOCALAPPDATA%\Programs\Backyard`，系统盘只允许使用当前用户目录，也可选择其他可写的本机固定磁盘目录。高级设置可选独立 Home。安装和更新免 UAC，升级沿当前用户登记的原位置。旧系统级安装须先卸载旧程序，保留 Home 和工作区，再按用户安装。
- Windows 与 Linux npm 通过 registry 取得精确版本和摘要寻址组件。Linux npm 包提供渠道信任，Launcher 使用 npm registry 发现新版。常驻 Launcher 准备并在可安全停止时自动切换运行时代，验证就绪后记录当前启用版本供下次启动使用。显式版本和重启仍可用，npm 全局入口继续由 npm 管理。Windows npm 后台版通过 npm 更新、显式重启启用。
- 正式构建按目标平台原生执行，本地与 CI 共用打包入口。操作者从 `main` 手动触发 GitHub Actions，指定已验收提交。工作流冻结 `release/v<版本>`，Windows 和 Linux 原生构建并发布同一候选。
- 固定本地 release 可生成 Backyard Insiders，用独立 Windows 安装登记、Home、端口、测试信任和 npm 包名分发。Windows 在本机设置选择镜像或显式发布的 GitHub Pre-release，npm 版通过同一 registry 机制读取独立包。
- macOS arm64 / x64 的原生打包、npm 发布及验收延后，首批公开候选只声明 Windows x64 和 Linux x64 GNU。Linux 独立桌面安装器作为后续直接下载项，待建立实际安装和卸载入口后发布。现有桌面归档按其实际交付方式标注。

## Capabilities

### New Capabilities

- `windows-component-updates` 定义 Windows 桌面版的在线更新交互、离线装配和共享安装事务。

### Modified Capabilities

- `packaged-runtime-distribution` 定义原生构建、签名渠道、Linux 的 npm 安装准备和组件回收。
- `runtime-launcher` 定义 Linux 的后台检查、运行时代选择、切换与失败恢复，并统一已安装发行的 Node 解析规则。

## Impact

涉及运行时发布流水线、npm 平台包和安装脚本、Launcher 生命周期、Windows 安装执行器及 Electron 本机更新入口。Windows 桌面组件走 GitHub Release 或内网镜像，npm 组件走 registry。本变更的固定候选先走隔离签名渠道验证，公开发布独立授权。
