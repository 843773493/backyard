## Why

Windows 安装包含数万个小文件。当前更新会在发现新版、组装版本和重启前反复读取相同文件，未变组件还要逐文件建立硬链接。用户即使只更新工作台，也要等 Python 依赖重新遍历。完整包同版修复还会先展开整套程序再判断能否复用。

Windows 桌面在线更新把程序启用和工作区启动绑在一起，遗漏迁移时，用户可能连修复版本也装不上。桌面需要独立验证本机更新入口，保留上一版供回退，并沿用 Windows 与 Linux 已有的签名组件分发，减少重复下载和平台专属切换代码。

Linux npm 的 Web 工作台已有更新动作，但页面和请求都依赖 Gateway。配置迁移或 Gateway 启动失败会同时切断更新入口。用户打开平时的工作台链接或会话书签就能进入「软件更新」，无需记住额外入口或地址。即使关闭浏览器，Launcher 也能继续检查和安装修复版。

## What Changes

- Windows 完整包、桌面在线更新及 Windows / Linux npm 复用同一组件装配流程。检查更新只比较已验签的元数据和本机登记；准备时按实际内容确认复用，写入新文件时计算摘要。独立组件按目录引用，避免为每一代重新建立整棵文件树。切换和回退仍须在停旧前确认实际目标完整。
- 用同一批原生组件测量首装、同版修复、只改工作台、重启和回退，分别统计文件操作、逻辑读取量、临时占用和阶段耗时。对 Python 小文件归并单独做导入与性能对照。
- Windows x64 桌面安装版在 Workbench 原生「帮助 → 检查更新」、标题栏和托盘共用本机更新服务，提供检查更新、后台下载和准备、立即重启或稍后应用。跟随签名渠道时约五分钟后首次后台检查，此后每小时检查。Windows 桌面和 Linux npm 运行时可自动准备。
- 正式发布从同一候选生成各平台可独立下载的组件和签名版本清单。Windows 桌面同时生成完整离线 EXE。Backyard 桌面应用与 Electron 运行时独立发布，应用单独更新时复用已安装的相同运行环境。
- Chromium、Node.js 等随包资产沿现有固定来源独立维护版本或修订号。每次发布锁定整套兼容组件，在线更新只下载缺失或变化组件的完整归档。文件级和二进制差分暂缓。
- 先用本地静态更新源和独立测试渠道验收。Windows 打包嵌入渠道和 Ed25519 公钥，签名私钥仅供发布端使用。Launcher 在停止旧版前用已安装的公钥验证签名和实际消费的组件。
- **BREAKING** Windows 桌面采用稳定启动入口和独立版本目录。Launcher 按安装协议和组件完整性准备候选，试启动实际工作台并验证本机「软件更新」页。确认前禁止启动业务和迁移，失败自动恢复原版。发布方无需枚举可更新的旧提交。
- Windows x64 普通版和 Insiders 默认从同一个 GitHub Pages 地址发现各自的签名渠道。既有普通版可经 GitHub Latest Release 升级到使用固定地址的版本。本机设置可换为内网镜像，换源继续使用原渠道、公钥和已接受记录。固定 release worktree 可提供最新完整包和原签名组件的镜像。
- **BREAKING** 支持在线更新的 Linux npm 安装由 Launcher 在业务启动失败时接管原本机地址，提供独立维护页。试启动验证候选的维护页和更新能力，提交后再启动 Gateway 和工作区。配置及数据库由原 owner 备份、迁移和校验。
- Web 与桌面复用「软件更新」界面、操作状态和 Launcher 更新流程。用户可查看进度、重试后台、安装修复版。浏览器只操作提供页面的受管 Linux npm 安装，沿用 npm registry。Windows 桌面使用受信 IPC。
- 本机「软件更新」页可在数据兼容时回退到上一版。仅回退程序，保留用户新写入、迁移备份和渠道防降级记录。
- NSIS 负责 Windows 首装、离线维护和卸载。在线更新和回退由 Launcher 完成，跨平台共享组件准备、版本选择、切换与回收逻辑。
- Windows 完整 EXE 仅按当前用户安装，默认使用 `%LOCALAPPDATA%\Programs\Backyard`，系统盘只允许使用当前用户目录，也可选择其他可写的本机固定磁盘目录。高级设置可选独立 Home。安装和更新免 UAC，升级沿当前用户登记的原位置。旧系统级安装须先卸载旧程序，保留 Home 和工作区，再按用户安装。
- Windows 与 Linux npm 通过 registry 取得精确版本和摘要寻址组件。Linux npm 包提供渠道信任，Launcher 使用 npm registry 发现新版。常驻 Launcher 准备并在可安全停止时自动切换运行时代，验证就绪后记录当前启用版本供下次启动使用。显式版本和重启仍可用，npm 全局入口继续由 npm 管理。Windows npm 后台版通过 npm 更新、显式重启启用。
- 正式构建按目标平台原生执行，本地与 CI 共用打包入口。操作者从 `main` 手动触发 GitHub Actions，指定已验收提交。工作流冻结 `release/v<版本>`，Windows 和 Linux 原生构建并发布同一候选。
- 固定本地 release 可生成 Backyard Insiders，用独立 Windows 安装登记、Home、端口、测试信任和 npm 包名分发。Windows 在本机设置选择镜像或显式发布的 GitHub Pre-release，npm 版通过同一 registry 机制读取独立包。
- macOS arm64 / x64 的原生打包、npm 发布及验收延后，首批公开候选只声明 Windows x64 和 Linux x64 GNU。Linux 独立桌面安装器作为后续直接下载项，待建立实际安装和卸载入口后发布。现有桌面归档按其实际交付方式标注。

## Capabilities

### New Capabilities

- `windows-component-updates` 定义 Windows 桌面的试启动、故障时继续更新、回退交互和离线装配。

### Modified Capabilities

- `packaged-runtime-distribution` 定义原生构建、签名渠道、独立版本布局、随包 Web 维护资源、按目录复用、解包校验与回收。
- `runtime-launcher` 定义 Launcher 的版本选择、切换、中断恢复与 Web 维护入口，分别验证桌面和 Web 的更新能力，统一已安装发行的 Node 解析规则。

## Impact

涉及运行时发布流水线、npm 平台包和安装脚本、Launcher 生命周期、Gateway 安装维护接口、共享 Workbench、Windows 安装器及 Electron 本机更新入口。Windows 桌面组件走 GitHub Release 或内网镜像，npm 组件走 registry。本变更的固定候选先走隔离签名渠道验证，公开发布独立授权。
