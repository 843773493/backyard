# 目录用途

本目录承载 Linux、macOS、Windows 自包含 runtime 的安装布局、relocation、启动及产品验收入口，并提供共享的 Gateway 就绪探针。

```text
verification/
├── verify-posix.mjs                     Linux／macOS 安装、启动及关闭流程
├── verify-windows-x64.mjs               Windows 安装、启动及关闭流程
├── verification-readiness.mjs          共用Gateway就绪观察
├── verification-readiness.test.mjs     就绪HTTP与进程状态场景
├── verification-shutdown.test.mjs      Windows Gateway停止观察
├── verification-process-cleanup.test.mjs Windows原Launcher停机命令与退出观察
├── verification-product-errors.test.mjs 安装验收与清理同时失败的错误保留
└── verification-shutdown-timers.test.mjs  Linux进程终态与关闭等待
```

先按安装流程、就绪观察、关闭观察区分职责，再进入相应场景。关闭清理以`exitCode`或`signalCode`判断Launcher是否已结束。Linux保留原信号、等待期限和超时强杀行为；Windows npm／便携版均由发行Node执行原Launcher的`stop`命令，传入本次隔离Home、PATH与安装目录，不另发信号或维护taskkill分支。原命令有180秒外部上限，完成后最多5秒观察所持有Launcher句柄退出，再确认Gateway停止；失败明确报告，由验证进程外保护负责最终回收所属进程。

关闭计时器测试的独立Node观察将可重放的`observer.mjs`、`input.json`保留在`out/tests/packaging/runtime/verification/verification-shutdown-timers/workspace/<run_id>/<scenario>/`，对应原始结果位于同根`artifacts/<run_id>/<scenario>/`。信号终态场景只终止自己创建的Node子进程，再调用真实Linux生产函数；后续发信号边界由替身拦截，不能触及已复用PID或用户进程。Windows命令边界测试不能代替原生发行验收。

# 可修改内容

- `verify-posix.mjs` 和 `verify-windows-x64.mjs` 各自覆盖的安装验收流程。
- `verification-readiness.mjs` 及其安装验证、Launcher 关闭测试。

# 不可修改内容

- 不在这里实现 runtime staging、归档下载、版本清单或构建输入指纹；这些职责留在父目录。
- 不保留旧位置的转发脚本、兼容入口或第二套安装验证实现。
- 不在测试中连接用户服务或写入构建产物目录。

# 规范

- 正式 `package:runtime` 按本机平台构建并调用对应的 verifier。开发试装制品可通过同一 verifier 独立验收。Windows 使用 `package:desktop --with-standalone-runtime-packages` 生成独立后台包后，通过 `bun run verify:runtime:windows --output-root <桌面产物目录>/runtime` 验收后台。桌面 `Setup.exe` 安装及启动检查使用成品，在隔离 Windows 环境执行。
- 各平台共用 Gateway 就绪探针，平台特有的安装、Launcher 关闭和产品验收归各自入口。
- Windows npm／便携版共用原安装验收步骤；业务和 Launcher 清理同时失败时按顺序保留两个原始错误，不能由清理异常覆盖业务失败。
- 测试运行文件写入 `out/tests/packaging/runtime/verification/<测试名>/workspace/` 镜像目录。
- 就绪和停止观察测试按 `workspace/<run_id>/<scenario>/` 保留每次独立运行的fixture，并在同镜像根 `artifacts/<run_id>/<scenario>/` 独占保存原始 `stdout.raw`、`stderr.raw` 和精简 `result.json`；不得清理或覆盖这些结果。观察函数仍须清理本次HTTP连接、socket和timer。
- JavaScript 使用 ESM。生产文件纳入 runtime 构建输入指纹；本目录的 `AGENTS.md` 与 `*.test.mjs` 按父目录规则排除。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
