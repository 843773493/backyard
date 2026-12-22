# 目录用途

后台与桌面产品共用的系统安装模板，当前为 Windows NSIS。

# 可修改内容

- 安装、升级、卸载、快捷方式、应用列表和品牌图标声明。
- 通过 Electron 请求桌面正常退出，通过原 Launcher 停止后台，通过 Windows Restart Manager 检查文件占用。

# 不可修改内容

- 不下载或构建后台，不实现第二套后台启停 owner，不保存图标副本或产品专有模板副本。

# 规范

- 唯一 Windows 模板为 windows.nsi；`windows-package.mjs` 编排已组装的程序和组件摘要，后台与桌面共用。桌面离线包将预压缩归档存入 NSIS，随包 Node 调用共用组件解包器。解包及校验完成后进入原生替换事务。
- 图标读取包内 resources/branding/icon.ico；程序路径按实际安装目录解析。
- 模板纳入 runtime 构建输入指纹，修改后必须验证实际 NSIS 编译。
- `windows.nsi` 是唯一替换事务。`windows-processes.nsh` 协调 OS 安装互斥、文件占用检查和退出入口；`windows-lifecycle.mjs` 向当前交互桌面发出退出请求，并检查同一 Home 的安装归属后调用原 Launcher 停止。禁止按名称或端口强杀。
- 升级拒绝降级，允许同版修复；新资产解包后再停旧、备份和替换。程序资产清单复用于替换、回滚和卸载；Home、工作区及未知根目录文件不参与清理。
- 在线执行器携带同一候选的更新 worker。停旧前只读预检，停旧后复核。受支持的迁移由候选试启动调用既有数据 owner；试启动失败且可能已迁移数据时保留两代程序和事务，等待沿原 owner 处理。
- 试启动回滚时，即使 Electron 已释放单实例锁，也等待原桌面进程句柄和文件占用释放。试启动失败沿用原生退出监护，最终回执保留首次失败原因。
- 交互安装结束可启动应用，必须通过桌面 Shell 使用交互用户身份；静默安装不自动启动。中断遗留目录明确报错，保留现场。
- 生命周期入口测试产物位于 `out/tests/packaging/installers/windows-lifecycle/`；NSIS 事务测试位于 `out/tests/packaging/installers/windows/`，使用独立 Wine prefix 和明确的 Restart Manager DLL 替身，不替代 Windows 原生验收。
