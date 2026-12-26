# 目录用途

`scripts/release/` 存放面向开发者和 CI 的产品发布入口：

- `package-desktop.mjs`：桌面客户端；Windows 还生成包含后台的完整安装器。
- `package-runtime.mjs`：npm／命令行后台运行时及安装验收。
- `policy.mjs`：发布基线登记与检查，不构建产品。
- `agent-capabilities.mjs` 与 `inspect_agent_capabilities.py`：比较固定候选并核对实际发行的 Agent Skill、工具和随附插件。
- `publish-components.mjs`：签署已构建的组件清单和发布指定平台产物。
- `publish-insiders.mjs`：构建或复用本机目标，收齐同候选两平台产物后签发，再公布测试渠道。
- `source-policy.mjs`：来源与基线的公共规则。
- `internal/package-product.mjs`：两个产品入口共用的帮助、参数及阶段执行；不直接调用。

执行 `bun run package:desktop --help` 或 `bun run package:runtime --help` 查看各自支持的目标和输出规则。两者均在目标系统和架构上原生构建，Windows x64 的打包及安装验收在 Windows x64 完成。[运行时分发](../../docs/architecture/runtime-distribution.md#打包入口)

# 可修改内容

- 可以维护现行平台的后台运行时与 Electron 桌面发布入口。
- 可以编排 `packaging/runtime/` 中的构建与验证实现。

# 不可修改内容

- 不在这里实现运行时构建细节、平台模板或 Agent 业务逻辑。
- 不把 release asset、tarball、ZIP 或其他构建产物写入源码目录。

# 规范

- 正式发布只从主 worktree 的 `out/worktrees/release/` 中明确提交或标签构建；`source-policy.mjs` 核对受管记录、detached SHA、干净源码和子模块，不导入根/dev 的未提交补丁和开发 Home。首次通过 `bun run worktree create release <ref>` 创建，后续用 `bun run worktree sync release --ref <ref>` 快进候选，发布入口不自动切换 checkout。
- 发布支持基线取根 `AGENTS.md` 定义的两次用户完整验收发布提交，目录名、Agent 测试通过和 `HEAD~1` 不替代验收证据。候选发布从 `R_current` 评估升级；正式安装、发布与远端切换按任务授权执行。
- 根或实验 checkout 打包试装使用 `--development`。制品及摘要就绪后返回，Windows 桌面默认交付完整离线 EXE。正式安装只接受正式发布入口的制品。`policy.mjs` 登记用户已验收且已发布的提交与证据，列出最近两条并生成迁移差异审查清单，不自动迁移。细节见 [worktree 与发布迁移约定](../../docs/architecture/worktree-and-release-policy.md)。
- JavaScript 脚本使用 ESM，失败时保留底层命令的明确退出信息。
- 所有产物写入 `out/packaging/`，版本和下载资源遵守 `packaging/runtime/` 的固定清单。
- 本地与 CI 使用相同的 `package.json` 发布入口。
- 通过 `bun run release:policy agent-capabilities <候选 SHA> --target <发行目标>` 获取审核报告。运行时和 Windows 完整桌面包在打包前审核候选，打包及签发组件时核对装配内容。证据格式和涉及业务流程的审查见 [Agent 能力发布审查技能](../../.codex/skills/agent-capability-review/SKILL.md)。
- Electron 正式回归复用同一发布入口，通过 `--output-root` 将临时构建与归档写入正式测试镜像的 runtime，不复用开发应用 bundle。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

- Windows 桌面与后台共用同一 runtime 构建。需要同时产出独立后台包时，给桌面打包传 `--with-standalone-runtime-packages`，再用 `bun run verify:runtime:windows --output-root <桌面产物目录>/runtime` 验收后台产物。发布桌面安装器前应在隔离 Windows 环境检查成品安装及启动。
